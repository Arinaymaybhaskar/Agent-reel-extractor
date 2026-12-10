from contextlib import closing
import json
import re
import sqlite3
from threading import Event
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from . import batch, media, storage
from .cloud_content import note_for_reel
from .common import ReelError, failure, read_json, write_json, write_text
from .report import cell


ID = re.compile(r"[0-9a-f]{32}")
MAX_ITEMS = 50
MAX_EXPORT_BYTES = 512 * 1024
MAX_PENDING = 12


class ReportJobs:
    def __init__(self, root, analyzer, *, local_transcription=False):
        self.root = root
        self.analyzer = analyzer
        self.local_transcription = local_transcription
        self.wakeup = Event()
        for folder in ("uploads", "jobs", "reels"):
            (root / folder).mkdir(parents=True, exist_ok=True)
        with self.connect() as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS report_jobs (
                    id TEXT PRIMARY KEY, state TEXT NOT NULL, payload TEXT NOT NULL,
                    total INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0
                )
            """)

    def connect(self):
        db = sqlite3.connect(self.root / "jobs.sqlite3", timeout=15)
        db.row_factory = sqlite3.Row
        return closing(db)

    def inputs(self, urls, export_html, upload_ids):
        entries = []
        if export_html:
            if len(export_html.encode("utf-8")) > MAX_EXPORT_BYTES:
                raise ReelError("export_too_large", "The HTML export exceeds 512 KiB. Split it into smaller batches.")
            entries.extend(batch.export_entries(export_html))
        for url in urls or []:
            if not media.instagram_source(url):
                raise ReelError("unsupported_url", "Supply direct Instagram reel or video post URLs.")
            entries.append({"source": url, "caption": None})
        entries, _ = batch.deduplicate_entries(entries)
        items = [{"url": entry["source"], "caption": entry["caption"]} for entry in entries]
        for upload_id in dict.fromkeys(upload_ids or []):
            if not ID.fullmatch(upload_id) or not (self.root / "uploads" / f"{upload_id}.mp4").is_file():
                raise ReelError("unknown_upload", "An upload ID is invalid or missing.")
            items.append({"upload": upload_id})
        if not 1 <= len(items) <= MAX_ITEMS:
            raise ReelError("invalid_batch_size", f"Submit between 1 and {MAX_ITEMS} distinct video sources.")
        return items

    def enqueue(self, items, language):
        if not re.fullmatch(r"[\w -]{1,48}", language):
            raise ReelError("invalid_language", "Supply a report language such as English or Hindi.")
        job_id = uuid4().hex
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT count(*) FROM report_jobs WHERE state IN ('queued', 'running')").fetchone()[0]
            if pending >= MAX_PENDING:
                raise ReelError("queue_full", "The report queue is full. Retry after a job finishes.")
            db.execute(
                "INSERT INTO report_jobs (id, state, payload, total) VALUES (?, 'queued', ?, ?)",
                (job_id, json.dumps({"items": items, "language": language}), len(items)),
            )
        self.wakeup.set()
        return self.get(job_id)

    def get(self, job_id):
        if not ID.fullmatch(job_id):
            raise ReelError("unknown_job", "No report job has that ID.")
        with self.connect() as db:
            row = db.execute(
                "SELECT id AS job_id, state, total, done, failures FROM report_jobs WHERE id = ?", (job_id,),
            ).fetchone()
        if row is None:
            raise ReelError("unknown_job", "No report job has that ID.")
        return dict(row)

    def archive(self, job_id):
        if not ID.fullmatch(job_id):
            raise ReelError("unknown_job", "No report job has that ID.")
        return self.root / "jobs" / job_id / "reel-report.zip"

    def recover(self):
        with self.connect() as db, db:
            db.execute("UPDATE report_jobs SET state = 'queued' WHERE state = 'running'")

    def claim(self):
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id, payload FROM report_jobs WHERE state = 'queued' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE report_jobs SET state = 'running' WHERE id = ?", (row["id"],))
        return row

    def run(self, stop):
        while not stop.is_set():
            job = self.claim()
            if job is None:
                self.wakeup.wait(1)
                self.wakeup.clear()
                continue
            try:
                self.build(job, stop)
            except Exception:
                # Provider errors and raw inputs can contain credentials or private content.
                with self.connect() as db, db:
                    db.execute("UPDATE report_jobs SET state = 'failed' WHERE id = ?", (job["id"],))

    def build(self, job, stop):
        payload = json.loads(job["payload"])
        archive = self.archive(job["id"])
        destination = archive.parent
        destination.mkdir(exist_ok=True)
        notes = []
        for index, item in enumerate(payload["items"], 1):
            if stop.is_set():
                return
            checkpoint = destination / f"entry-{index:02}.json"
            if checkpoint.is_file():
                row = read_json(checkpoint)
            else:
                row = self.process_item(item, index, payload["language"], destination)
                write_json(checkpoint, row)
            notes.append(row)
            with self.connect() as db, db:
                db.execute(
                    "UPDATE report_jobs SET done = ?, failures = ? WHERE id = ?",
                    (len(notes), sum(row["incomplete"] for row in notes), job["id"]),
                )

        report = destination / "reel-content.md"
        write_text(report, "\n\n".join([
            "# What the reels taught",
            "These notes use the available transcripts, exported captions and inspected screen evidence. "
            "Claims are attributed to their sources.",
            *(row["markdown"] for row in notes),
        ]) + "\n")
        staged = destination / "reel-report.zip.part"
        with ZipFile(staged, "w", ZIP_DEFLATED) as bundle:
            bundle.write(report, report.name)
            for row in notes:
                for attachment in row["attachments"]:
                    bundle.write(destination / attachment, attachment)
        staged.replace(archive)
        with self.connect() as db, db:
            db.execute("UPDATE report_jobs SET state = 'completed' WHERE id = ?", (job["id"],))

    def process_item(self, item, index, language, destination):
        source = item.get("url") or str(self.root / "uploads" / f"{item.get('upload')}.mp4")
        error, result = None, None
        try:
            config = storage.settings(False, local_transcription=self.local_transcription)
            result = storage.ingest(self.root / "reels", source, config)
        except (ReelError, OSError, ValueError, sqlite3.Error) as exc:
            error = failure(exc)["error"]["message"]
        reference = f"[Instagram source]({item['url']})" if "url" in item else "Source · Uploaded video"
        if result is not None or item.get("caption"):
            try:
                markdown, attachments = note_for_reel(self.analyzer, item, result, language, destination, index)
                if error:
                    markdown += f"\n\n**Caption-only evidence.** {cell(error)}"
                return {"markdown": f"{markdown}\n\n{reference}", "attachments": attachments, "incomplete": error is not None}
            except (ReelError, OSError, ValueError) as exc:
                detail = failure(exc)["error"]["message"]
                error = f"{error} {detail}" if error else detail
        limitations = cell(error or "No usable source evidence was available.")
        caption = f"\n\nExported caption excerpt · {cell(item['caption'])}" if item.get("caption") else ""
        markdown = f"## {index:02} · Content report unavailable\n\n{limitations}{caption}\n\n{reference}"
        return {"markdown": markdown, "attachments": [], "incomplete": True}

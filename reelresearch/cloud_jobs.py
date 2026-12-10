from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
from threading import Event
from time import time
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
MAX_LINK_TEXT = 64 * 1024
LINK = re.compile(r"https?://[^\s<>\"']+")
KINDS = {"content", "audit"}


class ReportJobs:
    def __init__(self, root, analyzer, *, local_transcription=False, inbox_delay=None,
                 inbox_kind="content", inbox_language="English"):
        self.root = root
        self.analyzer = analyzer
        self.local_transcription = local_transcription
        # Seconds after the newest shared link before the inbox becomes a job. None disables it.
        self.inbox_delay = inbox_delay
        self.inbox_kind = inbox_kind
        self.inbox_language = inbox_language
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
            columns = {row[1] for row in db.execute("PRAGMA table_info(report_jobs)")}
            if "created_at" not in columns:
                db.execute("ALTER TABLE report_jobs ADD COLUMN created_at REAL")
            if "kind" not in columns:
                db.execute("ALTER TABLE report_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'content'")
            db.execute("""
                CREATE TABLE IF NOT EXISTS link_inbox (
                    remote_id TEXT PRIMARY KEY, url TEXT NOT NULL,
                    received_at REAL NOT NULL, job_id TEXT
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

    def enqueue(self, items, language, kind="content", *, inbox_ids=()):
        if not re.fullmatch(r"[\w -]{1,48}", language):
            raise ReelError("invalid_language", "Supply a report language such as English or Hindi.")
        if kind not in KINDS:
            raise ReelError("invalid_report_kind", "Use content or audit for the report kind.")
        job_id = uuid4().hex
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT count(*) FROM report_jobs WHERE state IN ('queued', 'running')").fetchone()[0]
            if pending >= MAX_PENDING:
                raise ReelError("queue_full", "The report queue is full. Retry after a job finishes.")
            db.execute(
                "INSERT INTO report_jobs (id, state, payload, total, created_at, kind) VALUES (?, 'queued', ?, ?, ?, ?)",
                (job_id, json.dumps({"items": items, "language": language, "kind": kind}), len(items), time(), kind),
            )
            # Mark inbox links in the same transaction, so a full queue leaves them pending.
            marked = sum(db.execute(
                "UPDATE link_inbox SET job_id = ? WHERE remote_id = ? AND job_id IS NULL", (job_id, remote_id),
            ).rowcount for remote_id in inbox_ids)
            if marked != len(inbox_ids):
                raise ReelError("inbox_changed", "Another submission took these links. Check the inbox again.")
        self.wakeup.set()
        return self.get(job_id)

    def get(self, job_id):
        if not ID.fullmatch(job_id):
            raise ReelError("unknown_job", "No report job has that ID.")
        with self.connect() as db:
            row = db.execute(
                "SELECT id AS job_id, state, kind, total, done, failures FROM report_jobs WHERE id = ?", (job_id,),
            ).fetchone()
        if row is None:
            raise ReelError("unknown_job", "No report job has that ID.")
        return dict(row)

    def recent(self, limit=10):
        with self.connect() as db:
            rows = db.execute(
                "SELECT id AS job_id, state, kind, total, done, failures, created_at "
                "FROM report_jobs ORDER BY rowid DESC LIMIT ?", (limit,),
            ).fetchall()
        return {"jobs": [dict(row) for row in rows]}

    def add_links(self, text):
        """Store Instagram links found in shared text, ignoring links that were received before."""
        if not isinstance(text, str) or not text.strip():
            raise ReelError("no_instagram_links", "Share a direct Instagram reel or video post link.")
        if len(text.encode("utf-8")) > MAX_LINK_TEXT:
            raise ReelError("links_too_large", "Send at most 64 KiB of shared text at a time.")
        found = {}
        for candidate in LINK.findall(text):
            remote = media.instagram_source(candidate.rstrip(".,;:!?)]}"))
            if remote:
                found.setdefault(*remote)
        if not found:
            raise ReelError("no_instagram_links", "Share a direct Instagram reel or video post link.")
        if len(found) > MAX_ITEMS:
            raise ReelError("invalid_batch_size", f"Send at most {MAX_ITEMS} links at a time.")
        now = time()
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            added = 0
            for remote_id, url in found.items():
                added += db.execute(
                    "INSERT OR IGNORE INTO link_inbox (remote_id, url, received_at) VALUES (?, ?, ?)",
                    (remote_id, url, now),
                ).rowcount
        self.wakeup.set()
        return {"added": added, "already_received": len(found) - added, **self.inbox_status()}

    def inbox_status(self):
        with self.connect() as db:
            pending, oldest, newest = db.execute(
                "SELECT count(*), min(received_at), max(received_at) FROM link_inbox WHERE job_id IS NULL",
            ).fetchone()
            jobs = [row[0] for row in db.execute(
                "SELECT job_id FROM link_inbox WHERE job_id IS NOT NULL "
                "GROUP BY job_id ORDER BY max(received_at) DESC LIMIT 5",
            )]
        return {
            "pending": pending, "oldest_received_at": oldest, "newest_received_at": newest,
            "auto_submit_after_s": self.inbox_delay, "recent_inbox_jobs": jobs,
        }

    def flush_inbox(self, language=None, kind=None):
        """Queue pending inbox links as one job, oldest first."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT remote_id, url FROM link_inbox WHERE job_id IS NULL ORDER BY received_at, rowid LIMIT ?",
                (MAX_ITEMS,),
            ).fetchall()
        if not rows:
            return {"submitted": False, **self.inbox_status()}
        items = [{"url": row["url"], "caption": None} for row in rows]
        job = self.enqueue(
            items, language or self.inbox_language, kind or self.inbox_kind,
            inbox_ids=[row["remote_id"] for row in rows],
        )
        return {"submitted": True, "job": job, **self.inbox_status()}

    def auto_flush(self, now=None):
        if self.inbox_delay is None:
            return None
        status = self.inbox_status()
        if not status["pending"]:
            return None
        quiet = (now if now is not None else time()) - status["newest_received_at"] >= self.inbox_delay
        if not quiet and status["pending"] < MAX_ITEMS:
            return None
        try:
            return self.flush_inbox()
        except ReelError:
            # A full queue keeps the links pending for the next check.
            return None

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
            try:
                self.auto_flush()
            except sqlite3.Error:
                pass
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
        audit = payload.get("kind", "content") == "audit"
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
                process = self.process_audit_item if audit else self.process_item
                row = process(item, index, payload["language"], destination)
                write_json(checkpoint, row)
            notes.append(row)
            with self.connect() as db, db:
                db.execute(
                    "UPDATE report_jobs SET done = ?, failures = ? WHERE id = ?",
                    (len(notes), sum(row["incomplete"] for row in notes), job["id"]),
                )

        if audit:
            report = destination / "reel-audits.md"
            heading = [
                "# Reel audits",
                "Each audit aligns the transcript with the inspected frames. Screen content between "
                "inspected instants is unknown, and retention techniques are hypotheses.",
            ]
        else:
            report = destination / "reel-content.md"
            heading = [
                "# What the reels taught",
                "These notes use the available transcripts, exported captions and inspected screen evidence. "
                "Claims are attributed to their sources.",
            ]
        write_text(report, "\n\n".join([*heading, *(row["markdown"] for row in notes)]) + "\n")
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

    def process_audit_item(self, item, index, language, destination):
        from . import audit

        source = item.get("url") or str(self.root / "uploads" / f"{item.get('upload')}.mp4")
        reference = f"[Instagram source]({item['url']})" if "url" in item else "Source · Uploaded video"
        try:
            config = storage.settings(False, local_transcription=self.local_transcription)
            result = storage.ingest(self.root / "reels", source, config)
            outcome = audit.audit_folder(
                Path(result["folder"]), self.analyzer, language=language, caption=item.get("caption"),
            )
            markdown = demote(Path(outcome["report_path"]).read_text(encoding="utf-8"))
            attachments = []
            for frame in outcome["observed_frames"]:
                name = f"evidence/{index:02}-{round(frame['actual_time_s'] * 1000):07}ms.jpg"
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(frame["path"], target)
                attachments.append(name)
            if attachments:
                markdown += "\n\nInspected frames · " + ", ".join(f"[{name}]({name})" for name in attachments)
            return {"markdown": f"{markdown}\n\n{reference}", "attachments": attachments, "incomplete": False}
        except (ReelError, OSError, ValueError, sqlite3.Error) as exc:
            detail = cell(failure(exc)["error"]["message"])
            markdown = f"## {index:02} · Audit unavailable\n\n{detail}\n\n{reference}"
            return {"markdown": markdown, "attachments": [], "incomplete": True}


def demote(markdown):
    """Nest a standalone report under the bundle's top-level heading."""
    return "\n".join("#" + line if line.startswith("#") else line for line in markdown.splitlines())

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Lock
from time import monotonic
from urllib.parse import quote
from uuid import uuid4

from . import media, storage
from .common import ReelError, failure, integer, read_json, write_json, write_text
from .report import cell, stamp


BATCH_SUFFIXES = {".html", ".htm", ".txt"}
BATCH_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")


@dataclass
class Div:
    in_message_body: bool
    text: list[str] = field(default_factory=list)
    children: list["Div"] = field(default_factory=list)


class InstagramExport(HTMLParser):
    def __init__(self):
        super().__init__()
        self.divs = []
        self.entries = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script"}:
            self.hidden = tag
        if self.hidden:
            return
        attrs = dict(attrs)
        if tag == "div":
            parent = self.divs[-1] if self.divs else None
            in_body = "_a6-p" in (attrs.get("class") or "").split() or bool(parent and parent.in_message_body)
            div = Div(in_body)
            if parent and parent.in_message_body:
                parent.children.append(div)
            self.divs.append(div)
        if tag == "a":
            source = media.instagram_source(attrs.get("href") or "")
            if source:
                self.entries.append({
                    "line": self.getpos()[0], "source": source[1], "caption": self.attachment_caption(),
                })
        if tag == "br":
            self.handle_data("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
            return
        if tag == "div" and self.divs:
            self.divs.pop()

    def handle_data(self, text):
        if not self.hidden and self.divs and self.divs[-1].in_message_body:
            self.divs[-1].text.append(text)

    def attachment_caption(self):
        if len(self.divs) < 2:
            return None
        parent, link = self.divs[-2:]
        # Exported shared attachments contain caption, creator handle, then link.
        if not parent.in_message_body or len(parent.children) != 3 or parent.children[2] is not link:
            return None
        caption, creator, _ = parent.children
        handle = "".join(creator.text).strip()
        if not re.fullmatch(r"@?[A-Za-z0-9_.]{1,30}", handle):
            return None
        return "".join(caption.text).strip() or None


def export_entries(contents):
    parser = InstagramExport()
    parser.feed(contents)
    parser.close()
    return parser.entries


def deduplicate_entries(entries):
    unique, remotes = [], {}
    for entry in entries:
        remote = media.instagram_source(entry["source"])
        if remote:
            remote_id, entry["source"] = remote
            if remote_id in remotes:
                previous = remotes[remote_id]
                if entry["caption"] and not previous["caption"]:
                    previous["caption"] = entry["caption"]
                if "/reel/" in entry["source"]:
                    previous["source"] = entry["source"]
                continue
            remotes[remote_id] = entry
        unique.append(entry)
    return unique, len(entries) - len(unique)


def read_batch(path):
    path = media.local_path(str(path))
    contents = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() in {".html", ".htm"}:
        return deduplicate_entries(export_entries(contents))
    return deduplicate_entries([
        {"line": line, "source": value.strip(), "caption": None}
        for line, value in enumerate(contents.splitlines(), 1)
        if value.strip() and not value.lstrip().startswith("#")
    ])


def run_batch(workspace, path, config, *, workers="1", limit=None, dry_run=False):
    workers = integer(workers, "workers", 1, 4)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    folder = workspace / "batches" / run_id
    folder.mkdir(parents=True)
    log_path = folder / "batch.log"
    started = monotonic()
    lock = Lock()

    def log(message):
        line = f"[{monotonic() - started:6.1f}s] {message}"
        with lock, log_path.open("a", encoding="utf-8") as logfile:
            print(line, file=sys.stderr, flush=True)
            print(line, file=logfile)

    log(f"Reading batch input. Progress log: {log_path}")
    entries, duplicates = read_batch(path)
    if not entries:
        raise ReelError("no_batch_sources", "The input contains no supported Instagram links or list entries.")
    count = len(entries) if limit is None else integer(limit, "limit", 1, 1_000_000)
    selected = entries[:count]
    captions = sum(entry["caption"] is not None for entry in entries)
    log(f"Found {len(entries)} entries and {captions} captions. Selected {len(selected)}.")

    def process(index, entry):
        remote = media.instagram_source(entry["source"])
        item = {"line": entry["line"], "caption": entry["caption"], "source": remote[1] if remote else None}
        if dry_run:
            return {**item, "status": "planned"}

        def update(message):
            log(f"[{index}/{len(selected)}] {message}")

        update("Checking input and cache")
        try:
            result = storage.ingest(workspace, entry["source"], config, progress=update)
            transcript = read_json(Path(result["paths"]["transcript"]))
            scenes = read_json(Path(result["paths"]["scenes"]))
            source = item["source"] or Path(entry["source"]).name
            opening = " ".join(word["word"].strip() for word in transcript["words"] if word["start_s"] < 3)
            update("Completed (cache hit)" if result["cache_hit"] else "Completed")
            return {
                **item, **result, "source": source, "status": "completed", "ok": True,
                "language": transcript["language"], "opening_words": opening,
                "first_cut_s": next(iter(scenes["cuts_s"]), None),
                "first_visual_signal_s": next((point["time_s"] for point in scenes["visual_change_candidates"]), None),
            }
        except (ReelError, OSError, ValueError, sqlite3.Error) as error:
            details = failure(error)
            update(f"Failed ({details['error']['code']}). {details['error']['message']}")
            return {**item, "status": "failed", "ok": False, **details}

    if dry_run:
        items = [process(index, entry) for index, entry in enumerate(selected, 1)]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = [pool.submit(process, index, entry) for index, entry in enumerate(selected, 1)]
            items = []
            try:
                for index, job in enumerate(jobs, 1):
                    while True:
                        try:
                            items.append(job.result(timeout=10))
                            break
                        except TimeoutError:
                            log(f"Still waiting for item {index}/{len(selected)}.")
            except KeyboardInterrupt:
                log("Cancellation requested. Waiting for active items to finish and skipping queued items.")
                pool.shutdown(wait=True, cancel_futures=True)
                raise ReelError("cancelled", "Batch cancelled. Completed ingests can be reused from the cache.") from None
    failed = sum(item["status"] == "failed" for item in items)
    succeeded = sum(item["status"] == "completed" for item in items)
    payload = {
        "batch_id": run_id, "input_file": path.name, "dry_run": dry_run, "discovered": len(entries),
        "duplicate_links": duplicates, "with_captions": captions,
        "selected": len(selected), "succeeded": succeeded, "failed": failed,
        "planned": len(selected) if dry_run else 0, "items": items,
        "report_path": str(folder / "batch-report.md"), "manifest_path": str(folder / "batch.json"),
        "log_path": str(log_path),
    }
    write_text(folder / "batch-report.md", batch_markdown(payload, folder))
    write_json(folder / "batch.json", payload)
    log(f"Report saved: {payload['report_path']}")
    return payload, int(failed > 0)


def batch_details(folder, include_items=False):
    manifest = folder / "batch.json"
    if manifest.is_file():
        data = read_json(manifest)
        if not include_items:
            data.pop("items", None)
        status = "preview" if data["dry_run"] else "finished"
    else:
        data, status = {}, "unfinished"
    data.update(batch_id=folder.name, status=status)
    for field, name in (("manifest_path", "batch.json"), ("report_path", "batch-report.md"), ("log_path", "batch.log")):
        artifact = folder / name
        data[field] = str(artifact) if artifact.is_file() else None
    return data


def find_batches(workspace, batch_id, limit, offset, include_items):
    root = workspace / "batches"
    if batch_id:
        if not BATCH_ID.fullmatch(batch_id) or not (root / batch_id).is_dir():
            raise ReelError("unknown_batch", "No batch with this ID exists in the workspace.")
        return batch_details(root / batch_id, include_items)
    folders = sorted((path for path in root.glob("*") if path.is_dir() and BATCH_ID.fullmatch(path.name)), reverse=True)
    return {
        "total": len(folders), "limit": limit, "offset": offset,
        "batches": [batch_details(folder) for folder in folders[offset:offset + limit]],
    }


def batch_markdown(batch, folder):
    title = "Batch preview" if batch["dry_run"] else "Batch report"
    lines = [
        f"# {title}", "",
        f"Input · {cell(batch['input_file'])}",
        f"Unique entries · {batch['discovered']} · Repeated Instagram links · {batch['duplicate_links']}",
        f"Entries with exported captions · {batch['with_captions']}",
        f"Selected · {batch['selected']} · Completed · {batch['succeeded']} · Failed · {batch['failed']}",
        "",
    ]
    if not batch["dry_run"]:
        completed = [item for item in batch["items"] if item["status"] == "completed"]
        lines.extend([
            f"Cache hits · {sum(item['cache_hit'] for item in completed)}",
            f"Video duration processed · {stamp(sum(item['duration_s'] for item in completed))}",
            "",
            "Opening words use STT words starting before 3 seconds with spacing normalised. "
            "Cut and visual change times are detector signals. Visual content is uninspected.",
            "",
        ])
    lines.extend([
        "Full exported captions are available in [batch.json](batch.json).",
        "",
        "| Source | Status | Duration | Provider | Caption excerpt | Spoken opening | First cut | First visual signal | Evidence |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for item in batch["items"]:
        source = cell(item["source"] or f"Line {item['line']}")
        status = item["status"].capitalize()
        caption = item["caption"]
        excerpt = " ".join(caption.split()) if caption else ""
        excerpt = excerpt[:237] + "…" if len(excerpt) > 240 else excerpt
        duration = provider = opening = cut = signal = evidence = "—"
        if item["status"] == "completed":
            paths = item["paths"]
            evidence = " · ".join(
                f"[{name}]({quote(Path(os.path.relpath(paths[name], folder)).as_posix())})"
                for name in ("transcript", "scenes")
            )
            duration, provider = stamp(item["duration_s"]), cell(item["provider"])
            status += " (cached)" if item["cache_hit"] else ""
            opening = cell(item["opening_words"]) or "No timed words"
            cut = stamp(item["first_cut_s"]) if item["first_cut_s"] is not None else "None detected"
            signal = stamp(item["first_visual_signal_s"]) if item["first_visual_signal_s"] is not None else "None detected"
        elif item["status"] == "failed":
            status += " · " + cell(item["error"]["message"])
        lines.append(
            f"| {source} | {status} | {duration} | {provider} | {cell(excerpt) or '—'} | "
            f"{opening} | {cut} | {signal} | {evidence} |"
        )
    return "\n".join(lines) + "\n"

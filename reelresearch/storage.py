from contextlib import closing
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import media, stt
from .common import ReelError, file_hash, read_json, write_json


CACHE_VERSION = 2
ARTIFACTS = ("video.mp4", "media.json", "transcript.json", "scenes.json", "frame_index.json")


def settings(offline, *, local_transcription=False):
    offline = offline or os.environ.get("REEL_OFFLINE", "").lower() in {"1", "true", "yes"}
    provider = "local" if offline or local_transcription else os.environ.get("REEL_STT_PROVIDER", "auto")
    device = os.environ.get("REEL_LOCAL_DEVICE", "cpu")
    if provider not in {"auto", "local", "groq", "xai"} or device not in {"cpu", "cuda"}:
        raise ReelError("invalid_setting", "Use auto, local, groq or xai for STT and cpu or cuda for the device.")
    model = os.environ.get("REEL_LOCAL_MODEL", "small")
    if Path(model).is_dir():
        model = str(Path(model).resolve())
    config = {
        "offline": offline, "provider": provider,
        "groq_enabled": provider in {"auto", "groq"} and bool(os.environ.get("GROQ_API_KEY", "").strip()),
        "groq_model": os.environ.get("REEL_GROQ_MODEL", "whisper-large-v3-turbo"),
        "groq_prompt": os.environ.get("REEL_GROQ_PROMPT", ""),
        "local_model": model, "local_device": device,
        "local_compute": os.environ.get("REEL_LOCAL_COMPUTE", "int8_float16" if device == "cuda" else "int8"),
    }
    if provider == "xai":
        config.update(xai_enabled=bool(os.environ.get("XAI_API_KEY", "").strip()),
                      xai_model=os.environ.get("REEL_XAI_MODEL", stt.XAI_MODEL))
    return config


def cache_key(digest, config):
    versions = {}
    for package in ("groq", "faster-whisper"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = None
    payload = json.dumps([CACHE_VERSION, digest, config, versions], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def connect(workspace):
    workspace.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(workspace / "cache.sqlite3", timeout=15)
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                reel_id TEXT NOT NULL, settings_key TEXT NOT NULL, generation TEXT NOT NULL,
                active INTEGER NOT NULL, hits INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (reel_id, settings_key)
            )
        """)
    return closing(db)


def lookup(workspace, reel_id, key=None):
    with connect(workspace) as db:
        if key is None:
            row = db.execute(
                "SELECT generation FROM runs WHERE reel_id = ? AND active = 1", (reel_id,),
            ).fetchone()
        else:
            row = db.execute(
                "SELECT generation FROM runs WHERE reel_id = ? AND settings_key = ?", (reel_id, key),
            ).fetchone()
    if row:
        folder = workspace / reel_id / row[0]
        try:
            if all((folder / name).is_file() for name in ARTIFACTS):
                return folder
        except PermissionError:
            raise ReelError("reel_access_denied", "This process lacks permission to read the reel's cached files.") from None
    return None


def activate(workspace, reel_id, key, folder, *, hit=False):
    with connect(workspace) as db, db:
        db.execute("UPDATE runs SET active = 0 WHERE reel_id = ? AND active = 1", (reel_id,))
        db.execute(
            """
            INSERT INTO runs VALUES (?, ?, ?, 1, 0)
            ON CONFLICT (reel_id, settings_key) DO UPDATE SET
                generation = excluded.generation, active = 1,
                hits = CASE WHEN ? AND generation = excluded.generation THEN hits + 1 ELSE 0 END
            """, (reel_id, key, folder.name, hit),
        )


def recorded_hits(workspace, reel_id, folder):
    with connect(workspace) as db:
        row = db.execute(
            "SELECT hits FROM runs WHERE reel_id = ? AND generation = ?", (reel_id, folder.name),
        ).fetchone()
    return row[0] if row else None


def reel_folder(workspace, reel_id):
    # Resolve IDs through the index. Never turn arbitrary input into a path.
    folder = lookup(workspace, reel_id)
    if folder is None:
        raise ReelError("unknown_reel", "No completed ingest for this reel ID in the workspace.")
    return folder


def reel_details(reel_id, folder):
    data = ingest_result(reel_id, folder, False)
    del data["cache_hit"]
    return {**data, "media": read_json(folder / "media.json")}


def list_reels(workspace, limit, offset):
    if not (workspace / "cache.sqlite3").is_file():
        return {"total": 0, "limit": limit, "offset": offset, "reels": []}
    with connect(workspace) as db:
        total = db.execute("SELECT count(*) FROM runs WHERE active = 1").fetchone()[0]
        rows = db.execute(
            "SELECT reel_id, generation, hits FROM runs WHERE active = 1 ORDER BY reel_id LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    reels = []
    for reel_id, generation, hits in rows:
        folder = workspace / reel_id / generation
        item = {"reel_id": reel_id, "folder": str(folder), "cache_hits": hits}
        try:
            if not all((folder / name).is_file() for name in ARTIFACTS):
                reels.append({**item, "status": "files_missing"})
                continue
            meta = read_json(folder / "media.json")
            transcript = read_json(folder / "transcript.json")
            reels.append({
                **item, "status": "available", "source": meta["source"], "duration_s": meta["duration_s"],
                "provider": transcript["provider"], "language": transcript["language"],
            })
        except PermissionError:
            reels.append({**item, "status": "access_denied"})
        except (ValueError, KeyError, OSError):
            reels.append({**item, "status": "files_unreadable"})
    return {"total": total, "limit": limit, "offset": offset, "reels": reels}


def ingest(workspace, value, config, refresh=False, *, progress=None):
    if progress is None:
        progress = lambda _message: None
    remote_id, origin = media.source(value)
    if remote_id:
        # Shortcodes are case-sensitive even on a case-insensitive filesystem.
        suffix = hashlib.sha256(remote_id.encode()).hexdigest()[:12]
        reel_id = f"{remote_id}-{suffix}"
        previous = lookup(workspace, reel_id)
        if config["offline"] and (refresh or previous is None):
            raise ReelError("offline_download", "Offline mode requires a local file or a previously ingested reel.")
        original = previous / "video.mp4" if previous and not refresh else None
    else:
        original = origin
        digest = file_hash(original)
        reel_id = f"local-{digest}"

    if original:
        digest = file_hash(original) if remote_id else digest
        key = cache_key(digest, config)
        cached = None if refresh else lookup(workspace, reel_id, key)
        if cached:
            activate(workspace, reel_id, key, cached, hit=True)
            return ingest_result(reel_id, cached, True)

    root = workspace / reel_id
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="stage-", dir=root) as tmp:
        stage = Path(tmp)
        video = stage / "video.mp4"
        if original:
            progress("Importing video")
            shutil.copyfile(original, video)
            if file_hash(video) != digest:
                raise ReelError("source_changed", "The input changed during import. Retry after it stabilises.")
        else:
            progress("Downloading from Instagram")
            media.download(origin, video, os.environ.get("REEL_COOKIES_FROM_BROWSER"))
            digest = file_hash(video)
            key = cache_key(digest, config)
        progress("Probing video")
        metadata = media.probe(video)
        progress("Detecting visual changes")
        scenes, frame_times = media.detect_scenes(video, metadata)
        audio = stage / "audio.wav"
        progress("Preparing audio")
        audio_duration, silence = media.extract_audio(video, metadata, audio)
        metadata.update(
            reel_id=reel_id, content_sha256=digest,
            source=origin if remote_id else origin.name, audio_duration_s=audio_duration,
        )
        if not silence:
            progress("Transcribing audio")
        transcript = stt.transcribe(
            reel_id, audio, metadata["duration_s"], audio_duration, silence, config,
        )
        write_json(stage / "media.json", metadata)
        write_json(stage / "scenes.json", scenes)
        write_json(stage / "frame_index.json", frame_times)
        write_json(stage / "transcript.json", transcript)
        folder = root / uuid4().hex
        stage.rename(folder)
        activate(workspace, reel_id, key, folder)
    return ingest_result(reel_id, folder, False)


def ingest_result(reel_id, folder, cache_hit):
    media_data = read_json(folder / "media.json")
    transcript = read_json(folder / "transcript.json")
    return {
        "reel_id": reel_id, "cache_hit": cache_hit, "folder": str(folder),
        "duration_s": media_data["duration_s"], "audio_duration_s": media_data["audio_duration_s"],
        "provider": transcript["provider"], "model": transcript["model"],
        "paths": {
            Path(name).stem: str(folder / name)
            for name in (*ARTIFACTS, "audio.wav") if (folder / name).is_file()
        },
        "warnings": transcript["warnings"],
    }

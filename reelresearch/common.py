import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile


class ReelError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def run(args, *, tool, timeout=180, cwd=None):
    try:
        result = subprocess.run(
            args, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
            encoding="utf-8", errors="replace", cwd=cwd,
            env={
                key: value for key, value in os.environ.items()
                if key.upper() not in {"GROQ_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY", "REEL_MCP_TOKEN"}
            },
        )
    except FileNotFoundError:
        raise ReelError(f"{tool}_missing", f"{tool} is unavailable. Check the README setup.") from None
    except subprocess.TimeoutExpired:
        raise ReelError(f"{tool}_timeout", f"{tool} exceeded its {timeout}s time limit.") from None
    if result.returncode:
        messages = {
            "yt_dlp": "Download failed. Check yt-dlp, whether the link has a video, and authorised access.",
            "ffprobe": "Media probe failed. Supply a readable MP4 or MOV video.",
            "ffmpeg": "Media processing failed. Check the input for corruption and use a current FFmpeg build.",
            "local_stt": "Local transcription failed. Check the faster-whisper installation, model and device.",
        }
        # Tool output can contain URLs, browser profiles or user content.
        raise ReelError(f"{tool}_failed", messages[tool])
    return result


def failure(error):
    if isinstance(error, ReelError):
        return {"error": {"code": error.code, "message": str(error)}}
    if isinstance(error, ValueError):
        return {"error": {"code": "invalid_data", "message": "Input or workspace data could not be decoded."}}
    return {"error": {"code": "workspace_io", "message": "Could not read or write the input or workspace."}}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_text(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
        try:
            temp.write(content.encode("utf-8"))
            temp.close()
            os.replace(name, path)
        finally:
            temp.close()
            name.unlink(missing_ok=True)


def write_json(path, data):
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def file_hash(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def integer(value, name, minimum, maximum):
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        parsed = None
    if parsed is None or not minimum <= parsed <= maximum:
        raise ReelError("invalid_setting", f"{name} must be an integer from {minimum} to {maximum}.")
    return parsed

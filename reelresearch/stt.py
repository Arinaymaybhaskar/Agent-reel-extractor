from http.client import HTTPSConnection, HTTPException
from itertools import chain
import json
import logging
import os
import re
import sys
from uuid import uuid4
import wave

from .common import ReelError, number, run


XAI_MODEL = "grok-voice-transcribe-2.0"


def xai_transcription(audio, settings):
    model = settings["xai_model"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
        raise ReelError("invalid_xai_model", "Set REEL_XAI_MODEL to an xAI speech-to-text model name.")
    boundary = uuid4().hex
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="filler_words"\r\n\r\ntrue\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
        'Content-Type: audio/wav\r\n\r\n'
    ).encode("ascii")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    client = HTTPSConnection("api.x.ai", timeout=90)
    try:
        with audio.open("rb") as file:
            size = os.fstat(file.fileno()).st_size
            if size > 500_000_000:
                raise ReelError("xai_audio_too_large", "The audio exceeds xAI's 500 MB upload limit.")
            body = chain((prefix,), iter(lambda: file.read(65536), b""), (suffix,))
            client.request("POST", "/v1/stt", body, {
                "Authorization": f"Bearer {os.environ.get('XAI_API_KEY', '').strip()}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(prefix) + size + len(suffix)),
            })
            with client.getresponse() as response:
                if response.status != 200:
                    raise ReelError("xai_failed", f"xAI transcription returned HTTP {response.status}.")
                return json.loads(response.read(16 * 1024 * 1024))
    except (HTTPException, OSError):
        raise ReelError("xai_failed", "The xAI transcription request failed.") from None
    except ValueError:
        raise ReelError("invalid_timestamps", "xAI returned an unreadable transcription response.") from None
    finally:
        client.close()


def groq_transcription(audio, settings):
    try:
        from groq import Groq, GroqError
    except ImportError:
        raise ReelError("groq_missing", "Groq SDK unavailable. Install the groq extra.") from None
    logging.getLogger("groq").setLevel(logging.CRITICAL)
    fields = {
        "model": settings["groq_model"],
        "response_format": "verbose_json",
        "timestamp_granularities": ["word", "segment"],
        "temperature": 0,
    }
    if settings["groq_prompt"]:
        fields["prompt"] = settings["groq_prompt"]
    try:
        with Groq(
            api_key=os.environ["GROQ_API_KEY"], base_url="https://api.groq.com",
            timeout=45, max_retries=2,
        ) as client, audio.open("rb") as file:
            response = client.audio.transcriptions.create(file=file, **fields)
            return response.model_dump() if hasattr(response, "model_dump") else response
    except GroqError as error:
        status = getattr(error, "status_code", None)
        message = f"Groq transcription returned HTTP {status}." if status else "Groq transcription request failed."
        raise ReelError("groq_failed", message) from None
    except ValueError:
        raise ReelError("invalid_timestamps", "Groq returned an unreadable transcription response.") from None


def local_transcription(audio, settings):
    result = run([
        sys.executable, "-m", "reelresearch.stt", str(audio), settings["local_model"],
        settings["local_device"], settings["local_compute"], str(int(settings["offline"])),
    ], tool="local_stt", timeout=900)
    return json.loads(result.stdout)


def local_worker(audio, model, device, compute, offline):
    from faster_whisper import WhisperModel
    import numpy as np

    # FFmpeg already produced mono, 16 kHz PCM. Pass samples directly to Whisper.
    with wave.open(audio, "rb") as pcm:
        wave_bytes = pcm.readframes(pcm.getnframes())
    samples = np.frombuffer(wave_bytes, dtype="<i2").astype(np.float32) / 32768

    engine = WhisperModel(model, device=device, compute_type=compute, local_files_only=bool(int(offline)))
    segments, info = engine.transcribe(
        samples, task="transcribe", word_timestamps=True, multilingual=True,
        vad_filter=True, beam_size=5, condition_on_previous_text=False,
    )
    lines, words = [], []
    for segment in segments:
        lines.append({"start": segment.start, "end": segment.end, "text": segment.text})
        words.extend(
            {"start": word.start, "end": word.end, "word": word.word}
            for word in segment.words or []
        )
    # ASCII JSON keeps the worker output independent of the Windows console encoding.
    print(json.dumps({"language": info.language, "segments": lines, "words": words,
                      "text": "".join(line["text"] for line in lines)}))


def timed_rows(rows, field, duration):
    if not isinstance(rows, list):
        return [], bool(rows)
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        start, end = number(row.get("start")), number(row.get("end"))
        text = row.get(field)
        if (
            start is None or end is None or end < start or end < 0 or start > duration
            or not isinstance(text, str) or not text.strip()
        ):
            continue
        normalized.append({"start_s": round(max(0, start), 6),
                           "end_s": round(min(duration, end), 6), field: text})
    normalized.sort(key=lambda row: (row["start_s"], row["end_s"]))
    return normalized, len(normalized) != len(rows)


def normalize(raw, duration):
    if not isinstance(raw, dict):
        raise ReelError("invalid_timestamps", "Provider returned an invalid transcription response.")
    segments, bad_segments = timed_rows(raw.get("segments"), "text", duration)
    words, bad_words = timed_rows(raw.get("words"), "word", duration)
    text = raw.get("text")
    speech = bool(segments or words or (isinstance(text, str) and text.strip()))
    untimed_segment = any(
        not any(word["end_s"] > line["start_s"] and word["start_s"] < line["end_s"] for word in words)
        for line in segments
    )
    if bad_segments or bad_words or (speech and (not segments or not words or untimed_segment)):
        raise ReelError("missing_timestamps", "Speech was returned without usable segment and word timestamps.")
    if not speech and not isinstance(text, str):
        raise ReelError("invalid_timestamps", "Provider returned no usable transcription response.")
    language = raw.get("language") if speech else None
    return {"segments": segments, "words": words, "language": language if isinstance(language, str) else None}


def normalize_xai(raw, duration):
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str):
        raise ReelError("invalid_timestamps", "xAI returned no usable transcription response.")
    rows = raw.get("words", [])
    if isinstance(rows, list):
        rows = [{**row, "word": row.get("text")} if isinstance(row, dict) else row for row in rows]
    words, invalid = timed_rows(rows, "word", duration)
    text = raw["text"]
    if invalid or bool(text.strip()) != bool(words):
        raise ReelError("missing_timestamps", "xAI returned text without matching word timestamps.")
    if not words:
        return {"segments": [], "words": [], "language": None}

    # xAI supplies word timings. Group its original text using pauses and word counts.
    segments = []
    cursor = segment_start = first_word = 0
    for index, word in enumerate(words):
        token = word["word"].strip()
        start = text.find(token, cursor)
        if start < 0 or any(character.isalnum() for character in text[cursor:start]):
            raise ReelError("missing_timestamps", "xAI returned text without matching word timestamps.")
        if index > first_word and (index - first_word == 24 or word["start_s"] - words[index - 1]["end_s"] >= 0.8):
            segments.append({"start_s": words[first_word]["start_s"], "end_s": words[index - 1]["end_s"],
                             "text": text[segment_start:start].strip()})
            segment_start, first_word = start, index
        cursor = start + len(token)
    if any(character.isalnum() for character in text[cursor:]):
        raise ReelError("missing_timestamps", "xAI returned text without matching word timestamps.")
    segments.append({"start_s": words[first_word]["start_s"], "end_s": words[-1]["end_s"],
                     "text": text[segment_start:].strip()})
    if any(segment["end_s"] <= segment["start_s"] for segment in segments):
        raise ReelError("missing_timestamps", "xAI returned speech without usable timing.")
    language = raw.get("language")
    return {"segments": segments, "words": words, "language": language if isinstance(language, str) else None}


def transcribe(reel_id, audio, duration, audio_duration, silence, settings):
    transcript = {
        "reel_id": reel_id, "duration_s": duration, "audio_duration_s": audio_duration,
        "language": None, "provider": "none", "model": None, "segments": [], "words": [], "warnings": [],
    }
    if silence:
        transcript["warnings"].append(silence)
        return transcript
    warnings = transcript["warnings"]
    provider = settings["provider"]
    timeline = min(duration, audio_duration)
    try:
        if provider == "xai":
            if not settings["xai_enabled"]:
                raise ReelError("missing_xai_key", "XAI_API_KEY is unset.")
            data = normalize_xai(xai_transcription(audio, settings), timeline)
            transcript.update(data, provider="xai", model=settings["xai_model"])
        elif provider in {"auto", "groq"} and settings["groq_enabled"]:
            data = normalize(groq_transcription(audio, settings), timeline)
            transcript.update(data, provider="groq", model=settings["groq_model"])
        elif provider == "groq":
            raise ReelError("missing_groq_key", "GROQ_API_KEY is unset.")
    except ReelError as error:
        warnings.append(f"{error} Falling back to faster-whisper.")
    if transcript["provider"] == "none":
        try:
            data = normalize(local_transcription(audio, settings), timeline)
        except ReelError as error:
            context = " ".join([*warnings, str(error)])
            raise ReelError(error.code, context) from None
        transcript.update(data, provider="faster-whisper", model=settings["local_model"])
    if not transcript["segments"]:
        warnings.append("The transcription provider detected no speech.")
    return transcript


if __name__ == "__main__":
    local_worker(*sys.argv[1:])

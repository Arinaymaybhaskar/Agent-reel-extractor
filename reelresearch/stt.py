import json
import logging
import os
import sys
import wave

from .common import ReelError, number, run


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


def transcribe(reel_id, audio, duration, audio_duration, silence, settings):
    transcript = {
        "reel_id": reel_id, "duration_s": duration, "audio_duration_s": audio_duration,
        "language": None, "provider": "none", "model": None, "segments": [], "words": [], "warnings": [],
    }
    if silence:
        transcript["warnings"].append(silence)
        return transcript
    warnings = transcript["warnings"]
    if settings["provider"] != "local" and settings["groq_enabled"]:
        try:
            data = normalize(groq_transcription(audio, settings), min(duration, audio_duration))
            transcript.update(data, provider="groq", model=settings["groq_model"])
        except ReelError as error:
            warnings.append(f"{error} Falling back to faster-whisper.")
    elif settings["provider"] == "groq":
        warnings.append("GROQ_API_KEY is unset. Falling back to faster-whisper.")
    if transcript["provider"] == "none":
        try:
            data = normalize(local_transcription(audio, settings), min(duration, audio_duration))
        except ReelError as error:
            context = " ".join([*warnings, str(error)])
            raise ReelError(error.code, context) from None
        transcript.update(data, provider="faster-whisper", model=settings["local_model"])
    if not transcript["segments"]:
        warnings.append("The transcription provider detected no speech.")
    return transcript


if __name__ == "__main__":
    local_worker(*sys.argv[1:])

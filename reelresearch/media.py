from collections import defaultdict
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
import wave

from .common import ReelError, number, run


MEDIA_INPUT = ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0"]
CUT_THRESHOLD = 10.0
CHANGE_THRESHOLD = 0.6
CHANGE_BIN_S = 0.2


def instagram_source(value):
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    path = re.fullmatch(r"/(reels?|p)/([A-Za-z0-9_-]{1,64})/?", url.path)
    if url.scheme in {"http", "https"} and url.netloc.lower() in {"instagram.com", "www.instagram.com"} and path:
        kind, shortcode = path.groups()
        canonical = "p" if kind == "p" else "reel"
        return f"ig-{shortcode}", f"https://www.instagram.com/{canonical}/{shortcode}/"
    return None


def source(value):
    # Recognise Windows drive paths before parsing URL schemes.
    if not re.match(r"^[A-Za-z]:[\\/]", value) and re.match(r"^[\w+.-]+:", value):
        remote = instagram_source(value)
        if remote:
            return remote
        raise ReelError("unsupported_url", "Only direct Instagram reel or video post HTTP(S) URLs are supported.")
    path = local_path(value)
    if path.suffix.lower() not in {".mp4", ".m4v", ".mov"} or not path.is_file():
        raise ReelError("invalid_video", "Supply an existing local MP4, M4V or MOV file.")
    return None, path


def local_path(value):
    if value.startswith(("//", "\\\\")):
        raise ReelError("network_path", "Network input paths are unsupported.")
    path = Path(value).resolve()
    if os.name == "nt":
        from ctypes import windll

        if path.drive.startswith("\\\\") or windll.kernel32.GetDriveTypeW(path.anchor) == 4:
            raise ReelError("network_path", "Network input paths are unsupported.")
    return path


def download(url, destination, cookies):
    args = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
        "--no-cache-dir", "--no-playlist", "--playlist-items", "1", "--no-progress", "--socket-timeout", "15",
        "--retries", "2", "--extractor-retries", "2",
        "--retry-sleep", "http:exp=1:4", "--retry-sleep", "extractor:exp=1:4",
        "--use-extractors", "^Instagram$",
        "--format", "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=mp4]",
        "--merge-output-format", "mp4", "--output", str(destination).replace("%", "%%"),
    ]
    if cookies:
        args += ["--cookies-from-browser", cookies]
    run([*args, "--", url], tool="yt_dlp", timeout=120)
    if not destination.is_file():
        raise ReelError("download_missing", "yt-dlp did not produce a video file.")


def probe(video):
    result = run(
        ["ffprobe", "-v", "error", *MEDIA_INPUT, "-show_streams", "-show_format", "-of", "json", str(video)],
        tool="ffprobe", timeout=30,
    )
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    visual = next((
        stream for stream in streams
        if stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic")
    ), None)
    audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
    start = number(data["format"].get("start_time")) or 0.0
    duration = number(data["format"].get("duration"))
    if not visual or not duration or duration < 0:
        raise ReelError("unusable_media", "The input needs a real video stream and a positive duration.")
    return {
        "duration_s": duration, "container_start_s": start,
        "video_stream": visual["index"], "video_time_base": visual["time_base"],
        "width": visual.get("width"), "height": visual.get("height"),
        "audio_stream": audio["index"] if audio else None,
        "audio_start_s": number(audio.get("start_time")) if audio else None,
    }


def ffmpeg_input(video):
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-xerror", "-filter_threads", "1",
        "-copyts", "-start_at_zero", *MEDIA_INPUT, "-i", str(video),
    ]


def extract_audio(video, meta, destination):
    if meta["audio_stream"] is None:
        return 0.0, "No audio stream."
    # Keep silence before a delayed audio stream so STT time zero matches video time zero.
    result = run([
        *ffmpeg_input(video), "-map", f"0:{meta['audio_stream']}", "-vn", "-ac", "1",
        "-af", "aresample=16000:async=1:first_pts=0,astats=measure_perchannel=none:measure_overall=Peak_level",
        "-c:a", "pcm_s16le", str(destination),
    ], tool="ffmpeg")
    with wave.open(str(destination), "rb") as pcm:
        duration = pcm.getnframes() / pcm.getframerate()
    if duration <= 0:
        raise ReelError("unusable_audio", "The audio stream did not produce timed samples.")
    silent = "Peak level dB: -inf" in result.stderr
    return duration, "The audio stream contains digital silence." if silent else None


def detect_scenes(video, meta):
    result = run([
        *ffmpeg_input(video), "-map", f"0:{meta['video_stream']}",
        "-vf", "scale=160:160:flags=area,format=gray,scdet,"
        "metadata=mode=print:key=lavfi.scd.mafd,metadata=mode=print:key=lavfi.scd.score",
        "-an", "-fps_mode", "passthrough", "-f", "null", "-",
    ], tool="ffmpeg")
    time_base = Fraction(meta["video_time_base"])
    frame_times, cuts = [], []
    changes = defaultdict(list)
    current = {}
    for line in result.stderr.splitlines():
        header = re.search(r"frame:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:", line)
        if header:
            index, pts = map(int, header.groups())
            if index == len(frame_times):
                frame_times.append(round(max(0, float(pts * time_base)), 9))
            current = {"index": index}
            continue
        metric = re.search(r"lavfi\.scd\.(mafd|score)=([\d.]+)", line)
        if not metric or not current:
            continue
        index = current["index"]
        if index == 0:
            continue
        time_s = frame_times[index]
        key, value = metric[1], float(metric[2])
        if key == "score" and value >= CUT_THRESHOLD:
            cuts.append(time_s)
        if key == "mafd":
            changes[int(round(time_s / CHANGE_BIN_S, 8))].append((time_s, value))
    if not frame_times or frame_times != sorted(frame_times):
        raise ReelError("invalid_video_timeline", "FFmpeg did not return an ordered decoded frame timeline.")
    candidates = []
    for bucket in changes.values():
        total = sum(value for _, value in bucket)
        if total >= CHANGE_THRESHOLD:
            # Record when the threshold was crossed, keeping the actual decoded time.
            cumulative = 0.0
            for time_s, value in bucket:
                cumulative += value
                if cumulative >= CHANGE_THRESHOLD:
                    break
            candidates.append({
                "time_s": time_s, "score": round(total, 3), "method": "summed_luma_difference",
            })
    return {
        "duration_s": meta["duration_s"], "cuts_s": cuts, "visual_change_candidates": candidates,
        "detector": {
            "method": "ffmpeg scdet", "cut_threshold": CUT_THRESHOLD, "analysis_size": [160, 160],
            "change_bin_s": CHANGE_BIN_S, "change_threshold": CHANGE_THRESHOLD,
        },
        "warnings": ["Cut and visual-change signals are heuristic. Inspect nearby frames to identify meaningful changes."],
    }, frame_times

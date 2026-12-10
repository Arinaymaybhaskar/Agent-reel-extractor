from bisect import bisect_left, bisect_right
from collections import defaultdict
from fractions import Fraction
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from .common import ReelError, file_hash, integer, number, read_json, run, write_json
from .media import ffmpeg_input


def frame_limit():
    return integer(os.environ.get("REEL_FRAME_LIMIT", "300"), "REEL_FRAME_LIMIT", 1, 1000)


def request(time_s, reason, priority=50):
    return {"time_s": time_s, "reason": reason, "priority": priority}


def make_plan(goal, reason, requests, budget, *, near_dedupe=False, visual=True):
    return {
        "analysis_goal": goal, "visual_analysis_required": visual, "reason": reason,
        "requests": requests, "budget": budget, "near_dedupe": near_dedupe,
    }


def range_requests(start, end, fps, maximum, reason, *, include_end=True):
    start, end, fps = map(number, (start, end, fps))
    if start is None or end is None or fps is None or not (0 <= start <= end and 0 < fps <= 30):
        raise ReelError("invalid_range", "Use a finite nonnegative start:end range and an FPS above 0 up to 30.")
    steps = (end - start) * fps
    if not math.isfinite(steps):
        raise ReelError("frame_limit", "This range exceeds the frame limit. Narrow the range or reduce FPS.")
    steps = round(steps, 8)
    count = math.floor(steps) + 1 if include_end else math.ceil(steps)
    if count > maximum:
        raise ReelError("frame_limit", "This range exceeds the frame limit. Narrow the range or reduce FPS.")
    return [request(round(start + index / fps, 9), reason) for index in range(count)]


def plan_frames(folder, mode, goal):
    if mode == "script":
        return make_plan(goal, "The analysis only needs the spoken script.", [], 0, visual=False)
    scenes = read_json(folder / "scenes.json")
    times = read_json(folder / "frame_index.json")
    limit = frame_limit()
    if mode == "audit":
        budget = integer(os.environ.get("REEL_FRAME_BUDGET", "12"), "REEL_FRAME_BUDGET", 1, 1000)
    else:
        budget = integer(os.environ.get("REEL_COMPLEX_FRAME_BUDGET", "30"), "REEL_COMPLEX_FRAME_BUDGET", 1, 1000)
    requests = [request(0, "Opening frame", 100)]
    if mode == "audit":
        requests.extend(request(time, "Sparse opening sample") for time in (0.5, 1.5, 2.9))
    else:
        hook_end = min(3, scenes["duration_s"])
        requests.extend(range_requests(0, hook_end, 5, max(16, limit), "Hook at 5 fps", include_end=False))
    changes = [point["time_s"] for point in scenes["visual_change_candidates"]]
    cuts = scenes["cuts_s"]
    windows = [(min([*cuts, *changes]), "First detected visual signal")] if cuts or changes else []
    if mode in {"precise", "exhaustive"}:
        windows.extend((cut, "Detected cut") for cut in cuts if cut <= 3 or mode == "exhaustive")
    for time_s, reason in windows:
        index = bisect_left(times, time_s)
        requests.extend(
            request(times[min(max(index + offset, 0), len(times) - 1)], f"{reason} ({label})", 90)
            for offset, label in [(-1, "before"), (0, "at"), (1, "after")]
        )
    if mode == "exhaustive":
        if scenes["duration_s"] > 3:
            requests.extend(range_requests(
                3, scenes["duration_s"], 1, limit, "Remainder at 1 fps", include_end=False,
            ))
        budget = limit
    return make_plan(
        goal, "Inspect the opening and bracket the first detected visual signal.", requests,
        min(budget, limit), near_dedupe=mode == "exhaustive",
    )


def validate_plan(plan):
    if not isinstance(plan, dict) or any(
        not isinstance(plan.get(key), str) or not plan[key].strip()
        for key in ("analysis_goal", "reason")
    ):
        raise ReelError("invalid_plan", "A frame plan needs an analysis goal and reason.")
    visual, rows = plan.get("visual_analysis_required"), plan.get("requests")
    if not isinstance(visual, bool) or not isinstance(rows, list) or bool(rows) != visual:
        raise ReelError("invalid_plan", "Supply requests only when visual analysis is required.")
    limit = frame_limit()
    if len(rows) > limit * 5:
        raise ReelError("frame_limit", "Too many frame requests. Split the plan into smaller windows.")
    budget = plan.get("budget", limit)
    if type(budget) is not int or not int(visual) <= budget <= limit:
        raise ReelError("invalid_plan", f"The plan budget must be an integer up to {limit}.")
    requests = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ReelError("invalid_plan", "Each frame request must be an object.")
        time_s, reason, priority = number(row.get("time_s")), row.get("reason"), row.get("priority", 50)
        if time_s is None or time_s < 0:
            raise ReelError("invalid_timestamp", "Frame timestamps must be finite and nonnegative.")
        if not isinstance(reason, str) or not reason.strip() or type(priority) is not int or not 0 <= priority <= 100:
            raise ReelError("invalid_plan", "Each request needs a reason and an integer priority from 0 to 100.")
        key = time_s, reason, priority
        if key not in seen:
            requests.append(request(time_s, reason, priority))
            seen.add(key)
    near = plan.get("near_dedupe", False)
    if not isinstance(near, bool):
        raise ReelError("invalid_plan", "near_dedupe must be a boolean.")
    return make_plan(plan["analysis_goal"], plan["reason"], requests, budget, near_dedupe=near, visual=visual)


def select_frames(plan, times):
    grouped = defaultdict(list)
    for row in plan["requests"]:
        target = round(row["time_s"], 9)
        index = max(0, bisect_right(times, target) - 1)
        grouped[index].append(row)
    ranked = sorted(grouped, key=lambda index: (-max(row["priority"] for row in grouped[index]), index))
    return {index: grouped[index] for index in ranked[:plan["budget"]]}, len(ranked)


def decode_frames(video, stream, indices, size, stage, near):
    expression = "+".join(f"eq(n\\,{index})" for index in indices)
    graph = f"[0:{stream}]select={expression},showinfo=checksum=0"
    if near:
        graph += ",split[main][small];[small]scale=32:32:flags=area,format=rgb24[signatures];[main]"
    else:
        graph += ","
    # Calculate square-pixel dimensions using the display aspect ratio. This
    # works with FFmpeg 7.1, whose scale filter lacks the reset_sar option.
    height = f"min(ih,min({size},{size}/dar))"
    graph += f"scale='max(1,round({height}*dar))':'max(1,round({height}))',setsar=1[pictures]"
    output = [
        "-map", "[pictures]", "-fps_mode", "passthrough", "-q:v", "3", "-frames:v",
        str(len(indices)), "frame-%04d.jpg",
    ]
    if near:
        output += ["-map", "[signatures]", "-fps_mode", "passthrough", "-threads:v", "1",
                   "-frames:v", str(len(indices)), "-f", "rawvideo", "signatures.rgb"]
    result = run([
        *ffmpeg_input(video), "-filter_complex_threads", "1", "-filter_complex", graph, *output,
    ], tool="ffmpeg", cwd=stage)
    unit = re.search(r"config in time_base: (\d+/\d+)", result.stderr)
    pts = re.findall(r"n:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:", result.stderr)
    if unit is None or len(pts) != len(indices):
        raise ReelError("frame_decode_failed", "FFmpeg did not provide timestamps for all selected frames.")
    actual = [round(max(0, float(int(value) * Fraction(unit[1]))), 9) for value in pts]
    chunk = 32 * 32 * 3
    signs = (stage / "signatures.rgb").read_bytes() if near else b""
    (stage / "signatures.rgb").unlink(missing_ok=True)
    if near and len(signs) != len(indices) * chunk:
        raise ReelError("frame_decode_failed", "FFmpeg did not provide all selected image signatures.")
    return actual, [signs[offset:offset + chunk] for offset in range(0, len(signs), chunk)]


def extract(folder, plan, size):
    plan = validate_plan(plan)
    meta = read_json(folder / "media.json")
    times = read_json(folder / "frame_index.json")
    picked, count = select_frames(plan, times)
    warnings = []
    if count > len(picked):
        warnings.append(f"Frame budget kept {len(picked)} of {count} distinct decoded frames.")
    root = folder / "frames"
    root.mkdir(exist_ok=True)
    destination = root / uuid4().hex
    with TemporaryDirectory(prefix="stage-", dir=root) as tmp:
        stage = Path(tmp)
        rows, digests = [], {}
        previous = None
        indices = sorted(picked)
        if indices:
            actual, signs = decode_frames(
                folder / "video.mp4", meta["video_stream"], indices, size, stage, plan["near_dedupe"],
            )
        for offset, index in enumerate(indices):
            path = stage / f"frame-{offset + 1:04}.jpg"
            time_s = actual[offset]
            if time_s != times[index] or not path.is_file():
                raise ReelError("frame_decode_failed", "The decoded frame does not match the indexed timeline.")
            digest = file_hash(path)
            duplicate = digests.get(digest)
            protected = max(row["priority"] for row in picked[index]) >= 90
            if protected and duplicate and duplicate[2] == "near":
                duplicate = None
            if signs and previous and not protected and not duplicate:
                distance = sum(abs(a - b) for a, b in zip(signs[offset], previous[0])) / len(signs[offset])
                if distance <= 1.5:
                    duplicate = (*previous[1], "near")
            if duplicate:
                path.unlink()
                name, image_time, kind = duplicate
            else:
                name, image_time = path.name, time_s
                kind = None
                if signs:
                    previous = (signs[offset], (name, image_time))
            digests[digest] = (name, image_time, "near" if kind == "near" else "exact")
            for row in picked[index]:
                rows.append({
                    "requested_time_s": row["time_s"], "actual_time_s": time_s,
                    "path": str(destination / name), "reason": row["reason"],
                    "image_time_s": image_time, "deduplication": kind,
                })
        payload = {
            "reel_id": meta["reel_id"], "frames": rows, "unique_images": len({row["path"] for row in rows}),
            "warnings": warnings, "request_path": str(destination / "frame_requests.json"),
            "manifest_path": str(destination / "frames.json"),
        }
        write_json(stage / "frame_requests.json", plan)
        write_json(stage / "frames.json", payload)
        stage.rename(destination)
    return payload

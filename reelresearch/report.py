from html import escape

from .common import ReelError, number, read_json, write_text
from .storage import reel_folder, recorded_hits


def cell(text):
    text = escape(" ".join(text.strip().splitlines()), quote=False)
    for character in ("\\", "|", "[", "]", "*", "_", "`", "~"):
        text = text.replace(character, "\\" + character)
    return text


def stamp(time_s):
    return f"{time_s:.9f}".rstrip("0").rstrip(".") + " s"


def reel_report(workspace, reel_id, evidence):
    folder = reel_folder(workspace, reel_id)
    transcript = read_json(folder / "transcript.json")
    scenes = read_json(folder / "scenes.json")
    meta = read_json(folder / "media.json")
    manifests = sorted((folder / "frames").glob("*/frames.json"))
    extractions = [read_json(manifest) for manifest in manifests]
    frames = [row for extraction in extractions for row in extraction["frames"]]
    available = {
        row["actual_time_s"] if row.get("deduplication") == "exact" else row["image_time_s"]
        for row in frames
    }
    if not isinstance(evidence, dict) or not isinstance(evidence.get("observations", []), list):
        raise ReelError("invalid_evidence", "Evidence must be an object with an optional observations list.")
    observations = {}
    for row in evidence.get("observations", []):
        if not isinstance(row, dict):
            raise ReelError("invalid_evidence", "Each observation must be an object.")
        time_s, content, alignment = number(row.get("actual_time_s")), row.get("content"), row.get("alignment", "")
        if time_s not in available or not isinstance(content, str) or not content.strip() or not isinstance(alignment, str):
            raise ReelError("invalid_evidence", "Each observation needs an extracted image timestamp and content.")
        observations[time_s] = (cell(content), cell(alignment))

    duration = meta["duration_s"]
    lines = [
        f"# Reel audit · {reel_id}", "",
        f"Source {cell(meta['source'])} · Duration {stamp(duration)} · Language {cell(transcript['language'] or 'unknown')}",
        "", "## Summary", "", evidence.get("summary", "Pending analysis of the transcript and available images."),
        "", "## Spoken and visual timeline", "",
        "| Start | End | Spoken line | Observed on screen | Evidence | Alignment and notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    intervals = []
    cursor = 0.0
    for segment in transcript["segments"]:
        if cursor < segment["start_s"]:
            intervals.append((cursor, segment["start_s"], "No transcribed line"))
        intervals.append((segment["start_s"], segment["end_s"], cell(segment["text"])))
        cursor = max(cursor, segment["end_s"])
    if cursor < duration:
        intervals.append((cursor, duration, "No transcribed line"))
    for start, end, spoken in intervals:
        observed = [
            (stamp(time_s), content, alignment) for time_s, (content, alignment) in sorted(observations.items())
            if start <= time_s < end or (start <= time_s == end == duration)
        ]
        images = "<br>".join(f"{time_s} · {content}" for time_s, content, _ in observed)
        timestamps = ", ".join(time_s for time_s, _, _ in observed)
        alignment = "<br>".join(note for _, _, note in observed if note)
        lines.append(
            f"| {stamp(start)} | {stamp(end)} | {spoken} | {images or 'Uninspected'} | "
            f"{timestamps or '—'} | {alignment or 'Unknown'} |"
        )
    zero = observations.get(0)
    cut = stamp(scenes["cuts_s"][0]) if scenes["cuts_s"] else "None detected"
    lines.extend([
        "", "Only the listed image instants were inspected. Screen content between evidence instants is unknown.",
        "", "## First three seconds", "",
        f"- Opening frame at 0 s · {zero[0] if zero else 'Uninspected or unavailable at video time zero'}",
        f"- First detected cut · {cut}",
    ])
    for key, label in [
        ("first_meaningful_change", "First observed meaningful visual change or bounded interval"),
        ("verbal_hook", "Verbal hook"), ("visual_hook", "Visual hook"), ("hook_alignment", "Hook match and timing"),
        ("on_screen_text", "On-screen text"),
    ]:
        lines.append(f"- {label} · {evidence.get(key, 'Unknown')}")
    for key, title in [
        ("narrative", "Narrative and demonstrations"), ("editing", "Editing and pacing"),
        ("cta", "Call to action"), ("recommendations", "Recommendations"), ("unknowns", "Unknowns"),
    ]:
        lines.extend(["", f"## {title}", "", evidence.get(key, "Pending analysis.")])
    hits = recorded_hits(workspace, reel_id, folder)
    warnings = list(dict.fromkeys([
        *transcript["warnings"], *scenes["warnings"],
        *(warning for extraction in extractions for warning in extraction["warnings"]),
    ]))
    lines.extend([
        "", "## Efficiency and limitations", "",
        f"- STT · {transcript['provider']} {transcript['model'] or ''}".rstrip(),
        f"- Audio duration · {stamp(transcript['audio_duration_s'])}",
        f"- Image files extracted · {len({row['path'] for row in frames})}",
        f"- Distinct timestamps inspected · {len(observations)}",
        f"- Completed ingest cache hits · {hits if hits is not None else 'Unknown'}",
        *[f"- {warning}" for warning in warnings],
    ])
    if any(not isinstance(line, str) for line in lines):
        raise ReelError("invalid_evidence", "Report sections must contain text.")
    return folder, "\n".join(lines)


def create_report(workspace, reel_id, evidence, compare=None, compare_evidence=None):
    folder, primary = reel_report(workspace, reel_id, evidence)
    path = folder / "report.md"
    if compare:
        _, reference = reel_report(workspace, compare, {} if compare_evidence is None else compare_evidence)
        comparison = evidence.get("comparison", "Pending comparison of the hook, structure, edits, CTA and concrete improvements.")
        if not isinstance(comparison, str):
            raise ReelError("invalid_evidence", "The comparison must contain text.")
        primary = f"# Comparison\n\n{comparison}\n\n---\n\n{primary}\n\n---\n\n{reference}"
        path = folder / f"comparison-{compare}.md"
    write_text(path, primary + "\n")
    return {"reel_id": reel_id, "compare_reel_id": compare, "report_path": str(path)}

import argparse
from getpass import GetPassWarning, getpass
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import warnings

from . import batch, config, frames, report, storage
from .common import ReelError, failure, integer, read_json, write_json


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ReelError("invalid_arguments", message)


def parser():
    cli = Parser(prog="reelresearch", description="Transcribe reels and extract visual evidence on demand.")
    cli.add_argument("--workspace", help="Override REEL_WORKSPACE for this invocation.")
    cli.add_argument("--config", type=Path, help="Settings profile JSON. Defaults to .reelresearch-config.json.")
    cli.add_argument("--offline", action="store_true", help="Use only local media/cache and locally available STT weights.")
    cli.add_argument("--version", action="version", version=f"%(prog)s {installed_version('reelresearch') or 'source checkout'}")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("commands", help="List CLI usage and supported settings as JSON.")
    commands.add_parser("doctor", help="Check local tools and settings without contacting providers.")
    for name, help_text in (
        ("reels", "List cached reels and their IDs."),
        ("batches", "Find batch reports, manifests and logs."),
    ):
        listing = commands.add_parser(name, help=help_text)
        listing.add_argument("--limit", default="50")
        listing.add_argument("--offset", default="0")
        if name == "batches":
            listing.add_argument("batch_id", nargs="?")
            listing.add_argument("--items", action="store_true", help="Include item metadata for a batch ID.")
    show = commands.add_parser("show", help="Show a reel's metadata and output paths.")
    show.add_argument("reel_id")
    settings = commands.add_parser("config", help="Read or change CLI settings and API credentials.")
    actions = settings.add_subparsers(dest="config_command", required=True)
    actions.add_parser("list", help="Show supported settings with their effective values.")
    for action in ("get", "set", "unset"):
        setting = actions.add_parser(action)
        setting.add_argument("name")
        if action == "set":
            setting.add_argument("value", nargs="?")
            setting.add_argument("--stdin", action="store_true", help="Read an API key from a pipe.")
    ingest = commands.add_parser("ingest", help="Import or download a reel and process it.")
    ingest.add_argument("source", nargs="?")
    ingest.add_argument("--prompt", action="store_true", help="Prompt for a reel, local video or Instagram export.")
    ingest.add_argument("--refresh", action="store_true", help="Reprocess and redownload remote input.")
    batch_parser = commands.add_parser("batch", help="Process an Instagram HTML export or UTF-8 list and write a report.")
    batch_parser.add_argument("list", type=Path)
    batch_parser.add_argument("--workers", default="1", help="Concurrent ingests, from 1 to 4.")
    batch_parser.add_argument("--limit", help="Process only the first N entries.")
    batch_parser.add_argument("--dry-run", action="store_true", help="Write a preview without downloading or transcribing.")
    for name in ("transcript", "scenes"):
        commands.add_parser(name).add_argument("reel_id")
    plan = commands.add_parser("plan", help="Prepare a small or dense visual sampling plan.")
    plan.add_argument("reel_id")
    plan.add_argument("--mode", choices=("script", "audit", "precise", "exhaustive"), default="audit")
    plan.add_argument("--goal", default="Full reel audit")
    plan.add_argument("--output", type=Path)
    extract = commands.add_parser("frames", help="Extract only requested screenshots.")
    extract.add_argument("reel_id")
    selection = extract.add_mutually_exclusive_group(required=True)
    selection.add_argument("--times")
    selection.add_argument("--range", metavar="START:END")
    selection.add_argument("--plan", type=Path)
    extract.add_argument("--fps", default="5", help="Sampling frequency for --range.")
    extract.add_argument("--size", default="720", help="Longest image edge in pixels, from 128 to 2160.")
    extract.add_argument("--reason", default="User-selected visual evidence")
    extract.add_argument("--dedupe", action="store_true", help="Also merge visually similar adjacent samples.")
    automatic = commands.add_parser(
        "audit", help="Ingest if needed, let the configured vision model inspect planned frames, and write report.md.",
    )
    automatic.add_argument("source", help="Reel ID from this workspace, Instagram URL or local video.")
    automatic.add_argument("--mode", choices=("script", "audit", "precise"), default="audit")
    automatic.add_argument("--language", default="English", help="Report language.")
    automatic.add_argument("--caption", help="Optional caption text to use as written context.")
    automatic.add_argument("--max-images", help="Unique images the model may inspect, from 1 to 30.")
    automatic.add_argument("--refresh", action="store_true", help="Reprocess and redownload remote input first.")
    audit = commands.add_parser("report", help="Write an evidence-aligned Markdown audit or comparison.")
    audit.add_argument("reel_id")
    audit.add_argument("--evidence", type=Path)
    audit.add_argument("--compare")
    audit.add_argument("--compare-evidence", type=Path)
    return cli


def installed_version(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def command_specs(cli):
    subparsers = next((action for action in cli._actions if isinstance(action, argparse._SubParsersAction)), None)
    if subparsers is None:
        return {}
    return {
        name: {
            "usage": " ".join(child.format_usage().removeprefix("usage: ").split()),
            **({"subcommands": command_specs(child)} if name == "config" else {}),
        }
        for name, child in subparsers.choices.items()
    }


def diagnose(workspace, profile_path, profile, offline):
    tools = {tool: shutil.which(tool) for tool in ("ffmpeg", "ffprobe")}
    packages = {
        package: installed_version(package)
        for package in ("yt-dlp", "groq", "faster-whisper", "keyring", "pydantic", "openai")
    }
    ffmpeg_ready = all(tools.values())
    return {
        "workspace": str(workspace), "profile": str(profile_path), "python_version": sys.version.split()[0],
        "tools": tools, "packages": packages, "ffmpeg_ready": ffmpeg_ready,
        "instagram_tools_available": ffmpeg_ready and packages["yt-dlp"] is not None,
        "offline": offline or os.environ.get("REEL_OFFLINE", "").lower() in config.TRUE_VALUES,
        "groq_key": config.describe("GROQ_API_KEY", profile),
        "xai_key": config.describe("XAI_API_KEY", profile),
        "analysis": {
            "provider": os.environ.get("REEL_ANALYSIS_PROVIDER", "ollama"),
            "audit_available": packages["pydantic"] is not None,
            "openai_key": bool(os.environ.get("OPENAI_API_KEY", "").strip()),
        },
    }, int(not ffmpeg_ready)


def prompt_ingest(settings):
    xai = settings["provider"] == "xai"
    name = "XAI_API_KEY" if xai else "GROQ_API_KEY"
    enabled = settings["xai_enabled"] if xai else settings["groq_enabled"]
    try:
        print("Paste an authorised Instagram URL, local video path or Instagram HTML export path: ",
              end="", file=sys.stderr, flush=True)
        source = input().strip()
        if source.startswith('"') and source.endswith('"'):
            source = source[1:-1]
        if not source:
            raise ReelError("invalid_arguments", "Enter a URL, local video path or batch file path.")
        if settings["provider"] != "local" and not enabled and sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                key = getpass(f"{config.SECRETS[name]} API key (hidden, or Enter for local transcription): ").strip()
            if key:
                os.environ[name] = key
    except (EOFError, KeyboardInterrupt):
        raise ReelError("cancelled", "Ingest was cancelled.") from None
    except GetPassWarning:
        raise ReelError("terminal_required", f"Use a terminal that can hide key entry or set {name} in the process environment.") from None
    return source


def dispatch(args, profile_path, profile):
    workspace = Path(args.workspace or os.environ.get("REEL_WORKSPACE", ".reelresearch")).expanduser().resolve()
    if args.command == "doctor":
        return diagnose(workspace, profile_path, profile, args.offline)
    if args.command in {"reels", "batches"}:
        limit = integer(args.limit, "limit", 1, 1000)
        offset = integer(args.offset, "offset", 0, 1_000_000_000)
        if args.command == "reels":
            return storage.list_reels(workspace, limit, offset), 0
        if args.items and not args.batch_id:
            raise ReelError("invalid_arguments", "--items requires a batch ID.")
        return batch.find_batches(workspace, args.batch_id, limit, offset, args.items), 0
    if args.command == "batch":
        settings = {} if args.dry_run else storage.settings(args.offline)
        return batch.run_batch(
            workspace, args.list, settings, workers=args.workers, limit=args.limit, dry_run=args.dry_run,
        )
    if args.command == "ingest":
        settings = storage.settings(args.offline)
        if args.prompt == (args.source is not None):
            raise ReelError("invalid_arguments", "Supply a source or use --prompt.")
        source = prompt_ingest(settings) if args.prompt else args.source
        if args.prompt:
            settings = storage.settings(args.offline)
            path = Path(source)
            if path.suffix.lower() in batch.BATCH_SUFFIXES and "://" not in source:
                payload, status = batch.run_batch(workspace, path, settings)
                return {key: value for key, value in payload.items() if key != "items"}, status
        return storage.ingest(workspace, source, settings, args.refresh), 0
    if args.command == "audit":
        from . import audit

        if not re.fullmatch(r"[\w -]{1,48}", args.language):
            raise ReelError("invalid_language", "Supply a report language such as English or Hindi.")
        analyzer, details = audit.analyzer_from_environment()
        return audit.run(
            workspace, args.source, storage.settings(args.offline), analyzer, details, mode=args.mode,
            language=args.language, caption=args.caption, max_images=args.max_images, refresh=args.refresh,
        ), 0
    if args.command == "report":
        if args.compare_evidence and not args.compare:
            raise ReelError("invalid_arguments", "--compare-evidence requires --compare.")
        return report.create_report(
            workspace, args.reel_id, read_json(args.evidence) if args.evidence else {},
            args.compare, read_json(args.compare_evidence) if args.compare_evidence else None,
        ), 0
    folder = storage.reel_folder(workspace, args.reel_id)
    if args.command == "show":
        return storage.reel_details(args.reel_id, folder), 0
    if args.command in {"transcript", "scenes"}:
        return read_json(folder / f"{args.command}.json"), 0
    if args.command == "plan":
        plan = frames.validate_plan(frames.plan_frames(folder, args.mode, args.goal))
        if args.output:
            write_json(args.output, plan)
        return plan, 0
    if args.plan:
        plan = frames.validate_plan(read_json(args.plan))
    else:
        limit = frames.frame_limit()
        if args.times is not None:
            requests = [frames.request(time, args.reason) for time in args.times.split(",")]
        else:
            parts = args.range.split(":")
            if len(parts) != 2:
                raise ReelError("invalid_range", "Use --range START:END.")
            requests = frames.range_requests(*parts, args.fps, limit, args.reason)
        plan = frames.make_plan("Requested visual evidence", args.reason, requests, limit)
    if args.dedupe:
        plan["near_dedupe"] = True
    size = integer(args.size, "size", 128, 2160)
    return frames.extract(folder, plan, size), 0


def main(argv=None):
    try:
        cli = parser()
        args = cli.parse_args(argv)
        if args.command == "commands":
            payload, status = {
                "schema_version": 1, "usage": " ".join(cli.format_usage().removeprefix("usage: ").split()),
                "commands": command_specs(cli), "settings": sorted((*config.DEFAULTS, *config.SECRETS)),
                "stdout": "JSON results. Help and version output are text.",
                "stderr": "Progress and interactive prompts.",
                "exit_codes": {"0": "success", "1": "error, partial batch failure, or failed diagnostic"},
            }, 0
        else:
            profile_path = config.location(args.config)
            profile = config.load(profile_path)
            if args.command == "config":
                payload, status = config.run(profile_path, profile, args), 0
            else:
                load_secret = args.command in {"ingest", "audit"} or (args.command == "batch" and not args.dry_run)
                with config.applied(profile_path, profile, load_secret=load_secret, offline=args.offline):
                    payload, status = dispatch(args, profile_path, profile)
    except (ReelError, OSError, ValueError, sqlite3.Error) as error:
        payload, status = failure(error), 1
    # Escapes make the JSON round-trip even when stdout uses a legacy Windows code page.
    print(json.dumps(payload, indent=2, allow_nan=False))
    return status


if __name__ == "__main__":
    sys.exit(main())

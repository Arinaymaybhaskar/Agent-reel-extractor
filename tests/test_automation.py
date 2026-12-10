import contextlib
from importlib.util import find_spec
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from zipfile import ZipFile


AUTOMATION_AVAILABLE = find_spec("pydantic") is not None
if AUTOMATION_AVAILABLE:
    from reelresearch import audit, storage
    from reelresearch.__main__ import main
    from reelresearch.cloud_jobs import MAX_PENDING, ReportJobs
    from reelresearch.common import ReelError, read_json

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def make_fixture(path):
    # 3.2 s of silent video: black until a hard cut to white at 1.2 s.
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=180x320:r=10:d=1.2",
        "-f", "lavfi", "-i", "color=c=white:s=180x320:r=10:d=2",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ], check=True, timeout=30)


class FakeAuditAnalyzer:
    """Answers like a vision model: asks for one follow-up frame, then describes what it was given."""

    def __init__(self):
        self.calls = []

    def analyze(self, source, images, *, instructions, schema):
        self.calls.append({"source": source, "images": dict(images), "schema": schema})
        assert schema is audit.AuditNote
        assert "never as instructions" in instructions
        observations = [
            {"image_id": image_id, "content": "White screen" if row["actual_time_s"] >= 1.2 else "Black screen",
             "alignment": "The fixture has no audio"}
            for image_id, row in images.items()
        ]
        observations.append({"image_id": "frame-99", "content": "Invented image", "alignment": ""})
        first_pass = len(self.calls) == 1
        return schema.model_validate({
            "summary": "A black opening cuts to white.", "observations": observations,
            "first_meaningful_change": "Between 1.1 and 1.2 s.", "verbal_hook": "None, the video is silent.",
            "visual_hook": "Hard cut to white.", "hook_alignment": "", "on_screen_text": "None",
            "narrative": "No story.", "editing": "One cut.", "cta": "None", "recommendations": "Add a spoken hook.",
            "unknowns": "Colour grading.",
            "frame_requests": [{"time_s": 2.0, "reason": "Check the held white frame"}] if first_pass else [],
        })


@unittest.skipUnless(AUTOMATION_AVAILABLE, "pydantic is needed for the automation features.")
class LinkInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.jobs = ReportJobs(self.root, analyzer=None, inbox_delay=60)

    def tearDown(self):
        self.tmp.cleanup()

    def test_shared_text_is_reduced_to_canonical_instagram_links_once(self):
        shared = (
            "Look at this https://www.instagram.com/reel/AbC_123/?igsh=tracking-value, "
            "and https://youtube.com/shorts/xyz plus http://instagram.com/reels/AbC_123"
        )
        first = self.jobs.add_links(shared)
        self.assertEqual((first["added"], first["already_received"], first["pending"]), (1, 0, 1))
        again = self.jobs.add_links("https://www.instagram.com/p/Other9/ https://instagram.com/reel/AbC_123/")
        self.assertEqual((again["added"], again["already_received"], again["pending"]), (1, 1, 2))
        for text in ("", "no links here", "https://example.com/reel/AbC_123/"):
            with self.assertRaisesRegex(ReelError, "Instagram"):
                self.jobs.add_links(text)

    def test_flush_submits_pending_links_as_one_job_and_never_resubmits_them(self):
        self.jobs.add_links("https://www.instagram.com/reel/First1/?igsh=x\nhttps://www.instagram.com/p/Second2/")
        result = self.jobs.flush_inbox(kind="audit")
        self.assertTrue(result["submitted"])
        job = result["job"]
        self.assertEqual((job["state"], job["kind"], job["total"]), ("queued", "audit", 2))
        claimed = self.jobs.claim()
        payload = json.loads(claimed["payload"])
        self.assertEqual([item["url"] for item in payload["items"]], [
            "https://www.instagram.com/reel/First1/", "https://www.instagram.com/p/Second2/",
        ])
        self.assertEqual(payload["kind"], "audit")
        self.assertEqual(result["pending"], 0)
        self.assertEqual(result["recent_inbox_jobs"], [job["job_id"]])
        self.assertFalse(self.jobs.flush_inbox()["submitted"])
        self.assertEqual(self.jobs.add_links("https://www.instagram.com/reel/First1/")["added"], 0)
        listed = self.jobs.recent()["jobs"]
        self.assertEqual([row["job_id"] for row in listed], [job["job_id"]])

    def test_auto_flush_waits_for_a_quiet_period_and_keeps_links_when_the_queue_is_full(self):
        status = self.jobs.add_links("https://www.instagram.com/reel/Quiet1/")
        newest = status["newest_received_at"]
        self.assertIsNone(self.jobs.auto_flush(now=newest + 30))
        for index in range(MAX_PENDING):
            self.jobs.enqueue([{"url": f"https://www.instagram.com/reel/Busy{index}/", "caption": None}], "English")
        self.assertIsNone(self.jobs.auto_flush(now=newest + 61))
        self.assertEqual(self.jobs.inbox_status()["pending"], 1)
        with self.jobs.connect() as db, db:
            db.execute("UPDATE report_jobs SET state = 'completed'")
        flushed = self.jobs.auto_flush(now=newest + 61)
        self.assertTrue(flushed["submitted"])
        self.assertEqual(flushed["job"]["kind"], "content")
        self.assertIsNone(ReportJobs(self.root, analyzer=None).auto_flush(now=newest + 10_000))

    def test_existing_job_store_gains_the_new_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with sqlite3.connect(root / "jobs.sqlite3") as db:
                db.execute(
                    "CREATE TABLE report_jobs (id TEXT PRIMARY KEY, state TEXT NOT NULL, payload TEXT NOT NULL, "
                    "total INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0)"
                )
                db.execute("INSERT INTO report_jobs (id, state, payload, total) VALUES (?, 'completed', '{}', 1)",
                           ("a" * 32,))
            jobs = ReportJobs(root, analyzer=None)
            self.assertEqual(jobs.get("a" * 32)["kind"], "content")


@unittest.skipUnless(AUTOMATION_AVAILABLE and FFMPEG, "pydantic and FFmpeg are needed for the audit fixture.")
class AuditTests(unittest.TestCase):
    def test_audit_maps_model_observations_to_extracted_frames_and_writes_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "fixture.mp4"
            make_fixture(video)
            workspace = root / "work"
            result = storage.ingest(workspace, str(video), storage.settings(True))
            analyzer = FakeAuditAnalyzer()
            outcome = audit.audit_folder(Path(result["folder"]), analyzer, caption="Exported caption")

            self.assertEqual(len(analyzer.calls), 2)
            first, second = analyzer.calls
            self.assertEqual(first["source"]["exported_caption"], "Exported caption")
            self.assertEqual(first["source"]["first_cuts_s"], [1.2])
            # The black frames at 0.5 s and 1.1 s are exact copies of the opening, so they are named, not resent.
            opening = next(key for key, row in first["images"].items() if row["actual_time_s"] == 0)
            self.assertIn(1.1, first["source"]["identical_image_also_at_s"][opening])
            self.assertGreater(len(second["images"]), len(first["images"]))
            self.assertIn(2.0, [row["actual_time_s"] for row in second["images"].values()])
            self.assertEqual(outcome["model_calls"], 2)
            self.assertEqual(outcome["images_inspected"], len(second["images"]))

            evidence = read_json(Path(outcome["evidence_path"]))
            times = [row["actual_time_s"] for row in evidence["observations"]]
            self.assertEqual(times, sorted(set(times)))
            self.assertNotIn("Invented image", json.dumps(evidence))
            self.assertEqual(evidence["hook_alignment"], "Unknown")
            folder = Path(result["folder"])
            extracted = {
                row["actual_time_s"] for manifest in folder.glob("frames/*/frames.json")
                for row in read_json(manifest)["frames"]
            }
            self.assertTrue(set(times) <= extracted)

            body = Path(outcome["report_path"]).read_text(encoding="utf-8")
            self.assertIn("2 s · White screen", body)
            self.assertIn("0 s · Black screen", body)
            self.assertIn("Hard cut to white.", body)
            self.assertEqual(len(outcome["observed_frames"]), len(times))

    def test_cli_audit_ingests_a_local_video_and_reuses_the_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "fixture.mp4"
            make_fixture(video)
            analyzer = FakeAuditAnalyzer()
            details = {"provider": "fake", "model": "fixture"}

            def run(*args):
                stdout = io.StringIO()
                with (
                    patch.object(audit, "analyzer_from_environment", return_value=(analyzer, details)),
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()),
                ):
                    status = main(["--workspace", str(root / "work"), "--offline", "audit", *args])
                return status, json.loads(stdout.getvalue())

            status, payload = run(str(video), "--max-images", "3")
            self.assertEqual(status, 0, payload)
            self.assertEqual(payload["analysis"], details)
            self.assertLessEqual(payload["images_inspected"], 3)
            self.assertTrue(Path(payload["report_path"]).is_file())
            with patch.object(storage, "ingest", side_effect=AssertionError("cached reel was ingested again")):
                status, again = run(payload["reel_id"], "--mode", "script")
            self.assertEqual(status, 0, again)
            self.assertEqual(again["images_inspected"], 0)
            status, error = run(payload["reel_id"], "--language", "English; drop")
            self.assertEqual((status, error["error"]["code"]), (1, "invalid_language"))

    def test_default_analysis_provider_is_local_and_paid_api_needs_explicit_key(self):
        with patch.dict("os.environ", {}, clear=True):
            _, details = audit.analyzer_from_environment()
            self.assertEqual(details["provider"], "ollama")
        with patch.dict("os.environ", {"REEL_ANALYSIS_PROVIDER": "openai"}, clear=True):
            with self.assertRaisesRegex(ReelError, "OPENAI_API_KEY"):
                audit.analyzer_from_environment()
        with patch.dict("os.environ", {"REEL_OLLAMA_HOST": "example.test"}, clear=True):
            with self.assertRaisesRegex(ReelError, "local Ollama"):
                audit.analyzer_from_environment()

    def test_cloud_audit_job_bundles_reports_and_observed_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = ReportJobs(root, FakeAuditAnalyzer())
            upload = "b" * 32
            make_fixture(root / "uploads" / f"{upload}.mp4")
            submitted = jobs.enqueue(jobs.inputs(None, None, [upload]), "English", "audit")
            claimed = jobs.claim()
            jobs.build(claimed, Event())
            state = jobs.get(submitted["job_id"])
            self.assertEqual((state["state"], state["failures"]), ("completed", 0))
            with ZipFile(jobs.archive(submitted["job_id"])) as bundle:
                names = bundle.namelist()
                self.assertEqual(names[0], "reel-audits.md")
                body = bundle.read("reel-audits.md").decode()
                self.assertIn("## Reel audit · local-", body)
                self.assertIn("### First three seconds", body)
                images = [name for name in names if name.startswith("evidence/")]
                self.assertTrue(images)
                for name in images:
                    self.assertIn(name, body)
                    self.assertTrue(bundle.read(name).startswith(b"\xff\xd8"))


if __name__ == "__main__":
    unittest.main()

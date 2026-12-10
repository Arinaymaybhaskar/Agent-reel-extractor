import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from reelresearch import batch, frames, media, report, storage, stt
from reelresearch.__main__ import main
from reelresearch.common import ReelError, read_json


MOCK_STT = {
    "text": "देखो, the result.", "language": "hi",
    "segments": [{"start": 0.6, "end": 1.8, "text": "देखो, the result."}],
    "words": [
        {"start": 0.6, "end": 0.95, "word": "देखो,"},
        {"start": 1.0, "end": 1.2, "word": " the"},
        {"start": 1.2, "end": 1.8, "word": " result."},
    ],
}

EXPORT_HTML = """<html><body>
<h2>Private sender</h2>
<div class="_3-95 _a6-p">
  <div>Private chat message</div>
  <div>
    <div>Try this &amp; keep going.<br>Save it for later.</div>
    <div>exported_creator</div>
    <div><a href="https://www.instagram.com/reel/ExampleReel/?igsh=drop-this">URL</a></div>
  </div>
</div>
<a href="http://instagram.com/reels/ExampleReel">Repeated link</a>
<a href="https://www.instagram.com/p/ExamplePost/">Post</a>
<a href="https://example.com/reel/Other">Unrelated link</a>
</body></html>"""


class UnitTests(unittest.TestCase):
    def test_rejects_unsupported_remote_and_network_inputs(self):
        for value in (
            "https://instagram.com.example/reel/AbC", "file:///C:/video.mp4",
            "https://instagram.com@localhost/reel/AbC", "ftp://instagram.com/reel/AbC",
            "https://instagram.com/reel/AbC/extra", "//server/share/video.mp4",
        ):
            with self.subTest(value=value), self.assertRaises(ReelError):
                media.source(value)
        self.assertEqual(media.source("http://instagram.com/reel/AbC/?igsh=sensitive"),
                         ("ig-AbC", "https://www.instagram.com/reel/AbC/"))
        self.assertEqual(media.source("https://www.instagram.com/p/AbC/?img_index=1"),
                         ("ig-AbC", "https://www.instagram.com/p/AbC/"))

    def test_html_preview_keeps_caption_and_skips_private_message_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            export = root / "message_1.html"
            export.write_text(EXPORT_HTML, encoding="utf-8-sig")
            with patch.object(storage, "ingest") as ingest:
                result, status = batch.run_batch(root / "work", export, {}, dry_run=True, limit="1")
            ingest.assert_not_called()
            self.assertEqual(status, 0)
            self.assertEqual((result["discovered"], result["duplicate_links"], result["planned"]), (2, 1, 1))
            self.assertEqual(result["items"][0]["caption"], "Try this & keep going.\nSave it for later.")
            self.assertEqual(result["items"][0]["source"], "https://www.instagram.com/reel/ExampleReel/")
            saved = Path(result["manifest_path"]).read_text(encoding="utf-8")
            for excluded in ("Private sender", "Private chat message", "exported_creator", "drop-this", "example.com"):
                self.assertNotIn(excluded, saved)

    def test_timestamp_validation(self):
        for value in (float("nan"), "inf", -0.1, True, None, "bad"):
            with self.subTest(value=value), self.assertRaisesRegex(ReelError, "timestamps"):
                frames.validate_plan(frames.make_plan("audit", "test", [frames.request(value, "test")], 2))
        with self.assertRaises(ReelError):
            frames.range_requests(0, 1e300, 30, 300, "excessive")
        requests = frames.range_requests(0, 3, 5, 300, "dense", include_end=False)
        self.assertEqual([requests[0]["time_s"], requests[-1]["time_s"], len(requests)], [0, 2.8, 15])

    def test_frame_selection_uses_displayed_frame_and_respects_priority(self):
        requests = [
            frames.request(0.1, "same"), frames.request(0.1, "same"),
            frames.request(0.3, "ordinary"), frames.request(0.6, "cut", 90),
            frames.request(999, "out of range"), frames.request(0, "opening", 100),
        ]
        plan = frames.validate_plan(frames.make_plan("audit", "test", requests, 2))
        picked, count = frames.select_frames(plan, [0, 0.2, 0.5, 0.8])
        self.assertEqual(count, 4)
        self.assertEqual(list(picked), [0, 2])
        self.assertEqual(len(picked[0]), 2)

    def test_groq_errors_and_missing_timestamps_fall_back(self):
        cases = [
            {"text": "a line", "segments": [{"text": "a line", "start": 0, "end": 1}]},
            ReelError("groq_failed", "Groq transcription returned HTTP 429."),
            ReelError("groq_failed", "Groq transcription returned HTTP 404."),
        ]
        with patch.dict(os.environ, {"GROQ_API_KEY": "placeholder", "REEL_STT_PROVIDER": "groq", "REEL_OFFLINE": "0"}):
            config = storage.settings(False)
        for case in cases:
            options = {"side_effect": case} if isinstance(case, Exception) else {"return_value": case}
            with self.subTest(case=case), patch.object(stt, "groq_transcription", **options):
                with patch.object(stt, "local_transcription", return_value=MOCK_STT) as local:
                    transcript = stt.transcribe("reel", Path("sample.wav"), 3, 2, None, config)
                local.assert_called_once()
                self.assertEqual(transcript["provider"], "faster-whisper")
                self.assertEqual(transcript["segments"][0]["text"], MOCK_STT["text"])
                self.assertIn("Falling back", transcript["warnings"][0])

    def test_offline_disables_remote_transcription_even_with_key(self):
        for provider in ("groq", "xai"):
            with patch.dict(os.environ, {"GROQ_API_KEY": "placeholder", "XAI_API_KEY": "fixture-key", "REEL_STT_PROVIDER": provider}):
                config = storage.settings(True)
            with (patch.object(stt, "groq_transcription") as groq, patch.object(stt, "xai_transcription") as xai,
                  patch.object(stt, "local_transcription", return_value=MOCK_STT)):
                stt.transcribe("reel", Path("sample.wav"), 3, 2, None, config)
                groq.assert_not_called()
                xai.assert_not_called()
            self.assertTrue(config["offline"])

    def test_xai_upload_preserves_words_and_groups_timed_segments(self):
        reply = {"text": "देखो, the result! फिर save.", "language": "hi", "words": [
            {"text": "देखो", "start": 0.4, "end": 0.6}, {"text": "the", "start": 0.65, "end": 0.8},
            {"text": "result", "start": 0.8, "end": 1.1},
            {"text": "फिर", "start": 2.0, "end": 2.2}, {"text": "save", "start": 2.3, "end": 2.7},
        ]}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, {"XAI_API_KEY": "fixture-key", "REEL_STT_PROVIDER": "xai", "REEL_OFFLINE": "0"}),
              patch.object(stt, "HTTPSConnection") as https,
              patch.object(stt, "local_transcription") as local):
            audio = Path(tmp) / "private-filename.wav"
            audio.write_bytes(b"audio-fixture")
            client = https.return_value
            response = client.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(reply).encode()

            def request(method, endpoint, body, headers):
                self.assertEqual((method, endpoint), ("POST", "/v1/stt"))
                self.assertEqual(headers["Authorization"], "Bearer fixture-key")
                data = b"".join(body)
                self.assertEqual(len(data), int(headers["Content-Length"]))
                self.assertIn(b'filename="audio.wav"', data)
                self.assertIn(b"audio-fixture", data)
                self.assertNotIn(b"private-filename", data)
                self.assertLess(data.index(b'name="model"'), data.index(b'name="file"'))
                self.assertNotIn(b'name="language"', data)

            client.request.side_effect = request
            transcript = stt.transcribe("reel", audio, 3, 3, None, storage.settings(False))
            https.assert_called_once_with("api.x.ai", timeout=90)
            self.assertEqual(transcript["provider"], "xai")
            self.assertEqual(transcript["language"], "hi")
            self.assertEqual(transcript["segments"], [
                {"text": "देखो, the result!", "start_s": 0.4, "end_s": 1.1},
                {"text": "फिर save.", "start_s": 2.0, "end_s": 2.7},
            ])
            self.assertEqual(transcript["words"][-1], {"word": "save", "start_s": 2.3, "end_s": 2.7})
            local.assert_not_called()

    def test_xai_falls_back_with_http_error_missing_key_or_incomplete_timing(self):
        for key, status, payload in (
            ("fixture-key", 429, {}), ("", 200, {}),
            ("fixture-key", 200, {"text": "a missing word", "words": [{"text": "word", "start": 0.2, "end": 0.8}]}),
        ):
            with (self.subTest(status=status, payload=payload), tempfile.TemporaryDirectory() as tmp,
                  patch.dict(os.environ, {"XAI_API_KEY": key, "GROQ_API_KEY": "fixture-key", "REEL_STT_PROVIDER": "xai", "REEL_OFFLINE": "0"}),
                  patch.object(stt, "HTTPSConnection") as https, patch.object(stt, "groq_transcription") as groq,
                  patch.object(stt, "local_transcription", return_value=MOCK_STT) as local):
                audio = Path(tmp) / "sample.wav"
                audio.touch()
                response = https.return_value.getresponse.return_value.__enter__.return_value
                response.status = status
                response.read.return_value = json.dumps(payload).encode()
                transcript = stt.transcribe("reel", audio, 3, 2, None, storage.settings(False))
                self.assertEqual(transcript["provider"], "faster-whisper")
                self.assertIn("Falling back", transcript["warnings"][0])
                self.assertEqual(https.call_count, int(bool(key)))
                groq.assert_not_called()
                local.assert_called_once()

    def test_missing_ffmpeg_returns_structured_reason(self):
        with patch("reelresearch.common.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(ReelError) as context:
                media.probe(Path("sample.mp4"))
        self.assertEqual(context.exception.code, "ffprobe_missing")

    def test_download_failure_does_not_echo_downloader_output(self):
        failure = subprocess.CompletedProcess([], 1, stdout="", stderr="private browser profile and cookies")
        with patch("reelresearch.common.subprocess.run", return_value=failure):
            with self.assertRaises(ReelError) as context:
                media.download("https://www.instagram.com/reel/example/", Path("video.mp4"), "firefox:private")
        self.assertEqual(context.exception.code, "yt_dlp_failed")
        self.assertNotIn("private", str(context.exception))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are needed")
class MediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "work"
        self.video = self.root / "fixture.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=90x160:r=10:d=1.2",
            "-f", "lavfi", "-i", "color=white:s=90x160:r=10:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v];[2:a]asetpts=PTS+0.5/TB[a]",
            "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac", str(self.video),
        ], check=True, timeout=20)
        self.config = storage.settings(True)

    def test_probe_cache_and_delayed_audio_alignment(self):
        with patch.object(stt, "local_transcription", return_value=MOCK_STT) as mocked:
            first = storage.ingest(self.workspace, str(self.video), self.config)
            second = storage.ingest(self.workspace, str(self.video), self.config)
            changed = storage.ingest(self.workspace, str(self.video), {**self.config, "local_model": "medium"})
        self.assertEqual(mocked.call_count, 2)
        self.assertFalse(first["cache_hit"])
        self.assertTrue(second["cache_hit"])
        self.assertEqual(first["folder"], second["folder"])
        self.assertEqual(first["reel_id"], changed["reel_id"])
        self.assertNotEqual(first["folder"], changed["folder"])
        inventory = storage.list_reels(self.workspace, 10, 0)
        self.assertEqual(inventory["reels"][0]["status"], "available")
        self.assertEqual(inventory["reels"][0]["reel_id"], first["reel_id"])
        active = Path(changed["folder"])
        is_file = Path.is_file

        def restricted(path):
            if path.parent == active:
                raise PermissionError
            return is_file(path)

        with patch.object(Path, "is_file", restricted):
            self.assertEqual(storage.list_reels(self.workspace, 10, 0)["reels"][0]["status"], "access_denied")
            with self.assertRaisesRegex(ReelError, "permission"):
                storage.reel_folder(self.workspace, first["reel_id"])
        folder = Path(first["folder"])
        self.assertAlmostEqual(read_json(folder / "media.json")["audio_start_s"], 0.5, delta=0.04)
        with wave.open(str(folder / "audio.wav"), "rb") as audio:
            self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()), (16000, 1, 2))
            pcm = audio.readframes(12800)
        self.assertEqual(set(pcm[:12000]), {0})
        self.assertTrue(any(pcm[17600:]))
        self.assertEqual(read_json(folder / "transcript.json")["words"][0]["start_s"], 0.6)

    def test_scenes_precise_frames_dedup_and_evidence_report(self):
        with patch.object(stt, "local_transcription", return_value=MOCK_STT):
            reel = storage.ingest(self.workspace, str(self.video), self.config)
        folder = Path(reel["folder"])
        self.assertEqual(read_json(folder / "scenes.json")["cuts_s"], [1.2])
        self.assertEqual(read_json(folder / "scenes.json")["visual_change_candidates"][0]["time_s"], 1.2)
        plan = frames.plan_frames(folder, "precise", "Audit")
        plan["requests"].extend([frames.request(1.19, "Just before cut"), frames.request(99, "Clamp")])
        plan["near_dedupe"] = True
        result = frames.extract(folder, plan, 320)
        before = next(row for row in result["frames"] if row["requested_time_s"] == 1.19)
        self.assertEqual(before["actual_time_s"], 1.1)
        self.assertEqual(before["deduplication"], "exact")
        self.assertEqual(next(row for row in result["frames"] if row["requested_time_s"] == 99)["actual_time_s"], 3.1)
        self.assertEqual(result["unique_images"], 2)
        self.assertTrue(Path(before["path"]).is_file())
        self.assertEqual(read_json(Path(result["request_path"]))["analysis_goal"], "Audit")
        evidence = {"observations": [{"actual_time_s": 1.2, "content": "White screen", "alignment": "Cut during line"}]}
        path = Path(report.create_report(self.workspace, reel["reel_id"], evidence)["report_path"])
        markdown = path.read_text(encoding="utf-8")
        self.assertIn("देखो, the result. | 1.2 s · White screen", markdown)
        self.assertIn("Uninspected", markdown)
        with self.assertRaises(ReelError):
            report.create_report(self.workspace, reel["reel_id"], {"observations": [{"actual_time_s": 3.05, "content": "?"}]})

    def test_failed_transcription_is_not_cached_and_batch_continues(self):
        with patch.object(stt, "local_transcription", side_effect=ReelError("local_stt_failed", "Unavailable")):
            with self.assertRaises(ReelError):
                storage.ingest(self.workspace, str(self.video), self.config)
        self.assertFalse(list(self.workspace.glob("local-*/**/transcript.json")))
        broken = self.root / "broken.mp4"
        broken.write_bytes(b"broken")
        listing = self.root / "batch.txt"
        listing.write_text(f"{broken}\n{self.video}\n", encoding="utf-8")
        with patch.object(stt, "local_transcription", return_value=MOCK_STT), contextlib.redirect_stdout(io.StringIO()) as out:
            status = main(["--workspace", str(self.workspace), "--offline", "batch", str(listing), "--workers", "2"])
        self.assertEqual(status, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["failed"], 1)
        self.assertEqual(payload["items"][0]["error"]["code"], "ffprobe_failed")
        self.assertTrue(payload["items"][1]["ok"])
        self.assertFalse(payload["items"][1]["cache_hit"])

    def test_html_batch_report_combines_caption_and_processed_media(self):
        export = self.root / "message_1.html"
        export.write_text(EXPORT_HTML, encoding="utf-8")
        config = {**self.config, "offline": False}

        def mock_download(url, destination, _cookies):
            if "/p/" in url:
                raise ReelError("yt_dlp_failed", "No downloadable video.")
            shutil.copyfile(self.video, destination)

        with (
            patch.object(media, "download", side_effect=mock_download),
            patch.object(stt, "local_transcription", return_value=MOCK_STT),
            contextlib.redirect_stderr(io.StringIO()) as progress_output,
        ):
            result, status = batch.run_batch(self.workspace, export, config, workers="2")
        self.assertEqual(status, 1)
        self.assertEqual((result["succeeded"], result["failed"], result["with_captions"]), (1, 1, 1))
        self.assertEqual([entry["status"] for entry in result["items"]], ["completed", "failed"])
        self.assertEqual(result["items"][0]["first_cut_s"], 1.2)
        markdown = Path(result["report_path"]).read_text(encoding="utf-8")
        self.assertIn("Try this &amp; keep going. Save it for later.", markdown)
        self.assertIn("देखो, the result.", markdown)
        self.assertIn("[transcript]", markdown)
        self.assertIn("No downloadable video.", markdown)
        self.assertNotIn("Private chat message", markdown)
        progress = progress_output.getvalue()
        self.assertIn("[1/2] Downloading from Instagram", progress)
        self.assertIn("[1/2] Transcribing audio", progress)
        self.assertIn("[2/2] Failed (yt_dlp_failed)", progress)
        self.assertIn("Report saved:", progress)
        self.assertNotIn("Try this", progress)
        self.assertNotIn("instagram.com/", progress)
        self.assertEqual(Path(result["log_path"]).read_text(encoding="utf-8"), progress)

    def test_silent_audio_skips_providers(self):
        silent = self.root / "silent.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(self.video), "-f", "lavfi", "-i", "anullsrc",
            "-map", "0:v:0", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-shortest", str(silent),
        ], check=True, timeout=15)
        with patch.object(stt, "local_transcription") as local:
            result = storage.ingest(self.workspace, str(silent), self.config)
        local.assert_not_called()
        self.assertIn("digital silence", result["warnings"][0])

    def test_variable_frame_rate_uses_the_decoded_timeline(self):
        vfr = self.root / "vfr.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=90x160:r=10:d=0.6",
            "-vf", "setpts='if(lt(N,3),N,N*2)*0.1/TB'", "-fps_mode", "vfr", "-c:v", "libx264", str(vfr),
        ], check=True, timeout=15)
        reel = storage.ingest(self.workspace, str(vfr), self.config)
        plan = frames.make_plan("VFR audit", "Check timestamps", [frames.request(0.45, "Between frames")], 1)
        result = frames.extract(Path(reel["folder"]), plan, 320)
        self.assertEqual(result["frames"][0]["actual_time_s"], 0.2)

    def test_frame_export_preserves_anamorphic_display_aspect_ratio(self):
        anamorphic = self.root / "anamorphic.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=90x160:r=10:d=0.4",
            "-vf", "setsar=2/1", "-c:v", "libx264", str(anamorphic),
        ], check=True, timeout=15)
        reel = storage.ingest(self.workspace, str(anamorphic), self.config)
        plan = frames.make_plan("Aspect ratio audit", "Check the displayed proportions", [frames.request(0, "Opening")], 1)
        exported = frames.extract(Path(reel["folder"]), plan, 320)
        dimensions = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "json",
            exported["frames"][0]["path"],
        ], capture_output=True, check=True, timeout=10)
        self.assertEqual(json.loads(dimensions.stdout)["streams"], [{"width": 180, "height": 160}])


if __name__ == "__main__":
    unittest.main()

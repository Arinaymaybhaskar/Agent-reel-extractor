from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile


CLOUD_AVAILABLE = all(find_spec(package) is not None for package in ("mcp", "openai", "starlette"))
if CLOUD_AVAILABLE:
    import httpx2
    from openai import OpenAI
    from starlette.testclient import TestClient

    from reelresearch import cloud_mcp, storage
    from reelresearch.cloud_content import Attachment, ContentAnalyzer, ContentNote, FrameRequest, OllamaAnalyzer
    from reelresearch.cloud_jobs import ReportJobs
    from reelresearch.common import ReelError


@unittest.skipUnless(CLOUD_AVAILABLE, "Install the cloud extra to test the MCP service.")
class CloudMCPTests(unittest.TestCase):
    def test_free_settings_require_no_provider_credentials(self):
        with patch.dict(os.environ, {
            "REEL_MCP_TOKEN": "test-token-for-the-private-mcp-endpoint",
            "REEL_MCP_ANALYSIS_PROVIDER": "ollama",
        }, clear=True):
            settings = cloud_mcp.CloudSettings.from_environment()
            self.assertEqual(settings.analysis_key, "")
            self.assertEqual(settings.model, "qwen3.5:4b")
            self.assertEqual(settings.ollama_host, "127.0.0.1")
            with patch.dict(os.environ, {"REEL_MCP_ANALYSIS_MODEL": "model:cloud"}):
                with self.assertRaisesRegex(ReelError, "downloaded Ollama model"):
                    cloud_mcp.CloudSettings.from_environment()
            with patch.dict(os.environ, {"REEL_MCP_OLLAMA_HOST": "example.test"}):
                with self.assertRaisesRegex(ReelError, "local Ollama server"):
                    cloud_mcp.CloudSettings.from_environment()

    def test_ollama_worker_can_opt_into_xai_transcription(self):
        with patch.dict(os.environ, {
            "REEL_MCP_TOKEN": "test-token-for-the-private-mcp-endpoint",
            "REEL_MCP_ANALYSIS_PROVIDER": "ollama",
            "REEL_STT_PROVIDER": "xai",
            "XAI_API_KEY": "fixture-key",
        }, clear=True), patch.object(cloud_mcp, "ReportJobs") as jobs:
            settings = cloud_mcp.CloudSettings.from_environment()
            cloud_mcp.create_app(settings)
            self.assertIsInstance(jobs.call_args.args[1], OllamaAnalyzer)
            self.assertFalse(jobs.call_args.kwargs["local_transcription"])

    def test_ollama_receives_optional_images_and_validates_the_response(self):
        note = ContentNote(
            title="Reference", summary="Sample content.", details=[], snippets=[], limitations=[],
            frame_requests=[], attachments=[],
        )
        with tempfile.TemporaryDirectory() as tmp, patch("reelresearch.cloud_content.HTTPConnection") as connect:
            still = Path(tmp) / "reference.jpg"
            still.write_bytes(b"image fixture")
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"message": {"content": note.model_dump_json()}}).encode()
            analyzer = OllamaAnalyzer("ollama")
            source = {"exported_caption": "Example"}
            self.assertEqual(analyzer.analyze(source, {}), note)
            request = connect.return_value.request
            method, path, data, _ = request.call_args.args
            self.assertEqual((method, path), ("POST", "/api/chat"))
            self.assertNotIn("images", json.loads(data)["messages"][1])
            self.assertEqual(analyzer.analyze(source, {"frame-1": {"actual_time_s": 1.2, "path": still}}), note)
            body = json.loads(request.call_args.args[2])
            self.assertEqual(body["model"], "qwen3.5:4b")
            self.assertEqual(body["format"], ContentNote.model_json_schema())
            self.assertFalse(body["stream"])
            self.assertEqual(body["messages"][1]["images"], ["aW1hZ2UgZml4dHVyZQ=="])
            self.assertIn("frame-1 at 1.2 s", body["messages"][1]["content"])
            response.read.return_value = b'{"message":{"content":"incomplete result"}}'
            with self.assertRaisesRegex(ReelError, "no usable report content"):
                analyzer.analyze(source, {})
            self.assertEqual(request.call_count, 3)
            self.assertEqual(connect.return_value.close.call_count, 3)

    def test_report_model_sends_only_provided_evidence_and_parses_structured_response(self):
        note = ContentNote(
            title="Reference", summary="Sample content.", details=[], snippets=[], limitations=[],
            frame_requests=[], attachments=[],
        )

        def reply(request):
            self.assertEqual(request.url.path, "/v1/responses")
            body = json.loads(request.read())
            self.assertFalse(body["store"])
            inputs = body["input"][0]["content"]
            self.assertEqual([item["type"] for item in inputs], ["input_text", "input_text", "input_image"])
            self.assertIn("frame-1 at 1.2 s", inputs[1]["text"])
            self.assertTrue(inputs[2]["image_url"].startswith("data:image/jpeg;base64,"))
            self.assertEqual(body["text"]["format"]["type"], "json_schema")
            return httpx2.Response(200, json={
                "id": "resp_fixture", "object": "response", "created_at": 0, "model": "gpt-6.1-terra",
                "status": "completed", "output": [{
                    "id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "annotations": [], "text": note.model_dump_json()}],
                }],
            })

        with tempfile.TemporaryDirectory() as tmp, OpenAI(
            api_key="mock-api-key", http_client=httpx2.Client(transport=httpx2.MockTransport(reply)),
        ) as client:
            still = Path(tmp) / "reference.jpg"
            still.write_bytes(b"image fixture")
            with patch("reelresearch.cloud_content.OpenAI", return_value=client):
                result = ContentAnalyzer("mock-api-key").analyze(
                    {"exported_caption": "Example"}, {"frame-1": {"actual_time_s": 1.2, "path": str(still)}},
                )
        self.assertEqual(result, note)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is required for a real media fixture.")
    def test_uploaded_mp4_uses_real_decoder_and_inspects_silent_opening(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = "test-token-for-uploaded-mp4-endpoint"
            fixture = root / "source.mp4"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=90x160:r=10:d=1",
                "-an", "-c:v", "libx264", str(fixture),
            ], check=True, timeout=15)

            class FakeAnalyzer:
                def analyze(self, source, images):
                    assert source["speech"] == []
                    return ContentNote(
                        title="Silent example", summary="A red opening frame.", details=[], snippets=[],
                        limitations=[], frame_requests=[], attachments=[
                            Attachment(image_id="frame-1", caption="Solid red opening."),
                        ] if images else [],
                    )

            settings = cloud_mcp.CloudSettings(root / "cloud", "https://reels.example.test", token, "unused")
            analyzer = FakeAnalyzer()
            # Upload through the HTTP route, then exercise the durable store independently.
            app = cloud_mcp.create_app(settings, analyzer=analyzer)
            with TestClient(app, base_url=settings.public_url) as client:
                response = client.post("/uploads", content=fixture.read_bytes(), headers={
                    "Authorization": f"Bearer {token}", "Content-Type": "video/mp4",
                })
                self.assertEqual(response.status_code, 201)
            jobs = ReportJobs(settings.root, analyzer)
            submission = jobs.enqueue(jobs.inputs(None, None, [response.json()["upload_id"]]), "English")
            interrupted = jobs.claim()
            self.assertEqual(jobs.get(submission["job_id"])["state"], "running")
            jobs.recover()
            resumed = jobs.claim()
            self.assertEqual(resumed["id"], interrupted["id"])
            jobs.build(resumed, Event())
            self.assertEqual(jobs.get(resumed["id"])["state"], "completed")
            with ZipFile(jobs.archive(resumed["id"])) as archive:
                image = archive.read("evidence/01-0000000ms-frame-1.jpg")
                self.assertTrue(image.startswith(b"\xff\xd8"))
                self.assertIn(b"Solid red opening.", archive.read("reel-content.md"))

    def test_authenticated_job_returns_report_and_only_selected_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = "test-token-for-the-private-mcp-endpoint"
            settings = cloud_mcp.CloudSettings(root, "https://reels.example.test", token, "", analysis_provider="ollama")
            transcript = root / "fixture-transcript.json"
            scenes = root / "fixture-scenes.json"
            frame = root / "fixture.jpg"
            frame.write_bytes(b"image-fixture")
            transcript.write_text(json.dumps({
                "duration_s": 4, "segments": [{"start_s": 0, "end_s": 3, "text": "Set the gap to sixteen pixels."}],
            }), encoding="utf-8")
            scenes.write_text('{"cuts_s":[1.1],"visual_change_candidates":[]}', encoding="utf-8")

            class FakeAnalyzer:
                def analyze(self, source, images):
                    assert source["exported_caption"] == "A spacing example."
                    assert "unrelated message" not in json.dumps(source)
                    return ContentNote(
                        title="Spacing rule", summary="Set the gap to 16 px.", details=["Check the labelled row."],
                        snippets=[], limitations=[], frame_requests=[] if images else [
                            FrameRequest(time_s=1.15, reason="Read the spacing value on screen"),
                        ], attachments=[
                            Attachment(image_id="frame-1", caption="The labelled gap is 16 px."),
                            Attachment(image_id="imaginary", caption="Never attach an unseen image."),
                        ] if images else [],
                    )

            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
            }
            app = cloud_mcp.create_app(settings, analyzer=FakeAnalyzer())
            result = {"folder": str(root), "paths": {"transcript": str(transcript), "scenes": str(scenes)}}
            extraction = {"frames": [{"path": str(frame), "actual_time_s": 1.12, "requested_time_s": 1.15}]}
            with (
                patch.dict(os.environ, {"GROQ_API_KEY": "fixture-key", "REEL_STT_PROVIDER": "groq"}),
                patch.object(storage, "ingest", return_value=result) as ingest,
                patch("reelresearch.cloud_content.frames.extract", return_value=extraction),
                TestClient(app, base_url=settings.public_url) as client,
            ):
                self.assertEqual(client.post("/mcp", json={}).status_code, 401)
                self.assertEqual(client.post("/uploads", content=b"data").status_code, 401)
                self.assertEqual(client.get("/reports/unknown").status_code, 403)

                def rpc(method, params):
                    response = client.post("/mcp", headers=headers, json={
                        "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    return response.json()["result"]

                def call(name, **arguments):
                    response = rpc("tools/call", {"name": name, "arguments": arguments})
                    if "structuredContent" in response:
                        return response["structuredContent"]
                    return json.loads(response["content"][0]["text"])

                listing = rpc("tools/list", {})
                self.assertEqual({tool["name"] for tool in listing["tools"]}, {
                    "submit_report", "submit_audit", "get_report", "list_reports", "inbox_status", "flush_inbox",
                })
                denied = call("submit_report", urls=["file:///private.mp4"])
                self.assertEqual(denied["error"]["code"], "unsupported_url")
                submission = call("submit_report", export_html=(
                    "<div class='_a6-p'><div>unrelated message</div><div><div>A spacing example.</div>"
                    "<div>creator</div><div><a href='https://instagram.com/reel/Example/?tracking=discard'>"
                    "Shared</a></div></div></div>"
                ))
                end = monotonic() + 5
                while True:
                    status = call("get_report", job_id=submission["job_id"])
                    if status["state"] in {"completed", "failed"} or monotonic() >= end:
                        break
                    sleep(0.05)
                self.assertEqual(status["state"], "completed", status)
                self.assertEqual(status["failures"], 0)
                link = urlsplit(status["download_url"])
                self.assertEqual(link.hostname, "reels.example.test")
                signed = f"{link.path}?{link.query}"
                self.assertEqual(client.get(signed + "a").status_code, 403)
                package = client.get(signed)
                self.assertEqual(package.status_code, 200)
                self.assertEqual(package.headers["cache-control"], "private, no-store")

            self.assertEqual(ingest.call_args.args[1], "https://www.instagram.com/reel/Example/")
            config = ingest.call_args.args[2]
            self.assertEqual(config["provider"], "local")
            self.assertFalse(config["groq_enabled"])
            self.assertFalse(config["offline"])
            with ZipFile(io.BytesIO(package.content)) as archive:
                self.assertEqual(archive.namelist(), ["reel-content.md", "evidence/01-0001120ms-frame-1.jpg"])
                body = archive.read("reel-content.md").decode()
                self.assertIn("1.12 s", body)
                self.assertIn("Set the gap to 16 px.", body)
                self.assertNotIn("unrelated message", body)


@unittest.skipUnless(CLOUD_AVAILABLE, "Install the cloud extra to test the MCP service.")
class LinkInboxRouteTests(unittest.TestCase):
    def test_share_sheet_text_and_json_reach_the_inbox_only_with_the_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = "test-token-for-the-private-link-inbox"
            settings = cloud_mcp.CloudSettings(
                Path(tmp), "https://reels.example.test", token, "", analysis_provider="ollama",
            )
            auth = {"Authorization": f"Bearer {token}"}
            with patch.dict(os.environ, {"REEL_MCP_INBOX_DELAY": "0"}):
                app = cloud_mcp.create_app(settings, analyzer=object())
            with TestClient(app, base_url=settings.public_url) as client:
                shared = "Watch https://www.instagram.com/reel/Shared1/?igsh=abc"
                self.assertEqual(client.post("/links", content=shared).status_code, 401)
                response = client.post("/links", content=shared, headers={**auth, "Content-Type": "text/plain"})
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual((response.json()["added"], response.json()["pending"]), (1, 1))
                response = client.post("/links", headers=auth, json={
                    "text": "", "urls": ["https://instagram.com/reel/Shared1/", "https://www.instagram.com/p/Post2/"],
                })
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual((response.json()["added"], response.json()["already_received"]), (1, 1))
                rejected = client.post("/links", headers=auth, json={"urls": ["https://example.com/reel/x/"]})
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(rejected.json()["error"]["code"], "no_instagram_links")
                self.assertEqual(client.post("/links", headers={**auth, "Content-Type": "image/png"},
                                             content=b"x").status_code, 415)

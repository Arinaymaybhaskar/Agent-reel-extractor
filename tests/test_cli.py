import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from reelresearch import config, storage
from reelresearch.__main__ import main
from reelresearch.common import read_json


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile = self.root / "profile.json"

    def call(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
            status = main(["--config", str(self.profile), *args])
        return status, json.loads(stdout.getvalue())

    def test_agent_catalog_includes_config_and_batch_commands(self):
        status, result = self.call("commands")
        self.assertEqual(status, 0)
        self.assertIn("set", result["commands"]["config"]["subcommands"])
        self.assertIn("--items", result["commands"]["batches"]["usage"])
        self.assertIn("GROQ_API_KEY", result["settings"])
        self.assertIn("XAI_API_KEY", result["settings"])

    def test_config_updates_and_process_environment_precedence(self):
        workspace = self.root / "custom-workspace"
        with patch.dict(os.environ):
            os.environ.pop("REEL_WORKSPACE", None)
            os.environ.pop("REEL_FRAME_BUDGET", None)
            self.assertEqual(self.call("config", "set", "REEL_WORKSPACE", str(workspace))[0], 0)
            self.assertEqual(self.call("config", "set", "REEL_FRAME_BUDGET", "18")[0], 0)
            self.assertEqual(self.call("config", "set", "REEL_FRAME_BUDGET", "24")[0], 0)
            setting = self.call("config", "get", "REEL_FRAME_BUDGET")[1]
            self.assertEqual((setting["source"], setting["value"]), ("profile", "24"))
            with patch("reelresearch.__main__.shutil.which", return_value="ffmpeg"):
                self.assertEqual(self.call("doctor")[1]["workspace"], str(workspace))
                self.assertEqual(self.call("--workspace", str(self.root), "doctor")[1]["workspace"], str(self.root))
            os.environ["REEL_FRAME_BUDGET"] = "30"
            setting = self.call("config", "get", "REEL_FRAME_BUDGET")[1]
            self.assertEqual((setting["source"], setting["value"]), ("environment", "30"))
            self.assertEqual(self.call("config", "unset", "REEL_FRAME_BUDGET")[0], 0)
            self.assertNotIn("REEL_FRAME_BUDGET", read_json(self.profile))

    def test_key_store_configuration_keeps_secret_out_of_profile_and_output(self):
        key = "test-key-for-mocked-vault"
        vault = Mock()
        vault.get_password.return_value = key
        with patch.dict(os.environ), patch.object(config, "secure_backend", return_value=vault):
            os.environ.pop("GROQ_API_KEY", None)
            os.environ.pop("REEL_OFFLINE", None)
            os.environ.pop("REEL_STT_PROVIDER", None)
            with patch("sys.stdin", io.StringIO(key + "\n")):
                status, result = self.call("config", "set", "GROQ_API_KEY", "--stdin")
            self.assertEqual(status, 0)
            self.assertEqual(result["source"], "credential_store")
            self.assertNotIn(key, json.dumps(result))
            self.assertEqual(read_json(self.profile), {"GROQ_API_KEY": True})
            self.assertEqual(vault.set_password.call_args.args[2], key)
            self.assertTrue(self.call("config", "get", "GROQ_API_KEY")[1]["configured"])
            vault.get_password.assert_not_called()

            def capture_ingest(*args):
                self.assertEqual(os.environ.get("GROQ_API_KEY"), key)
                return {"provider": "groq"}

            with patch.object(storage, "ingest", side_effect=capture_ingest):
                self.assertEqual(self.call("ingest", "fixture.mp4")[0], 0)
            self.assertNotIn("GROQ_API_KEY", os.environ)
            self.assertEqual(self.call("config", "unset", "GROQ_API_KEY")[0], 0)
            self.assertEqual(read_json(self.profile), {})
            vault.delete_password.assert_called_once()

    def test_invalid_settings_and_secret_argv_leave_profile_unchanged(self):
        for args in (
            ("config", "set", "REEL_FRAME_BUDGET", "0"),
            ("config", "set", "GROQ_API_KEY", "secret-must-not-echo"),
        ):
            status, result = self.call(*args)
            self.assertEqual(status, 1)
            self.assertNotIn("secret-must-not-echo", json.dumps(result))
            self.assertFalse(self.profile.exists())

    def test_xai_key_uses_vault_only_when_provider_is_selected(self):
        vault = Mock()
        vault.get_password.return_value = "fixture-xai-key"
        with patch.dict(os.environ, clear=True), patch.object(config, "secure_backend", return_value=vault):
            with patch("sys.stdin", io.StringIO("fixture-xai-key\n")):
                status, result = self.call("config", "set", "XAI_API_KEY", "--stdin")
            self.assertEqual(status, 0)
            self.assertNotIn("fixture-xai-key", json.dumps(result))
            profile = read_json(self.profile)
            self.assertEqual(profile, {"XAI_API_KEY": True})
            with config.applied(self.profile, profile, load_secret=True):
                self.assertNotIn("XAI_API_KEY", os.environ)
            vault.get_password.assert_not_called()
            self.assertEqual(self.call("config", "set", "REEL_STT_PROVIDER", "xai")[0], 0)
            with config.applied(self.profile, read_json(self.profile), load_secret=True):
                self.assertTrue(storage.settings(False)["xai_enabled"])
            self.assertEqual(vault.get_password.call_args.args[1], "XAI_API_KEY")
            self.assertNotIn("XAI_API_KEY", os.environ)

    def test_batch_discovery_links_to_saved_reports_without_dumping_captions(self):
        workspace = self.root / "work"
        export = self.root / "message.html"
        export.write_text('<a href="https://instagram.com/reel/Example/">Export</a>', encoding="utf-8")
        status, preview = self.call("--workspace", str(workspace), "batch", str(export), "--dry-run")
        self.assertEqual(status, 0)
        status, listing = self.call("--workspace", str(workspace), "batches")
        self.assertEqual(status, 0)
        self.assertEqual(listing["batches"][0]["report_path"], preview["report_path"])
        self.assertNotIn("items", listing["batches"][0])
        status, batch = self.call("--workspace", str(workspace), "batches", preview["batch_id"], "--items")
        self.assertEqual(status, 0)
        self.assertEqual(len(batch["items"]), 1)

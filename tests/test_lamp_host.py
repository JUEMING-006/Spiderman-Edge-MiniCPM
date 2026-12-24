"""Host command tests with synthetic frames, a local clock and no network."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from spiderman.__main__ import main
from spiderman.agent.minicpm import MiniCPM
from spiderman.app.lamp_host import run_check
from spiderman.app.lamp_report import summarize
from spiderman.mocks.lamp_replay import rehearse


TEMPLATE = Path("examples/pineacam/host.json")


class LampHostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("spiderman.app.lamp_host.LOCAL", self.root))
        self.env = self.enterContext(patch.dict("os.environ", {"MODELBEST_API_KEY": ""}))
        self.which = self.enterContext(patch("spiderman.app.lamp_host.shutil.which", return_value="ssh"))
        self.ssh = self.enterContext(patch("spiderman.app.lamp_host.SSHCapture"))
        self.https = self.enterContext(patch("spiderman.agent.minicpm.HTTPSConnection"))
        self.source = "fixture-board"
        self.config = self.root / "lamp.local.json"
        self.params = json.loads(TEMPLATE.read_text("utf-8")) | {
            "source_id": self.source, "deployment_id": "fixture-place", "ssh_host": "fixture-host",
        }
        self.config.write_text(json.dumps(self.params), encoding="utf-8")
        self.frame = json.loads(Path("examples/pineacam/frame-v1.json").read_text("utf-8"))
        self.ssh.return_value.side_effect = lambda task: json.dumps(
            dict(self.frame, task_id=task, source_id=self.source)).encode()
        self.enterContext(patch("spiderman.app.lamp_host.now_ms", return_value=1000))
        self.enterContext(patch("spiderman.app.controller.time_ns", return_value=1_000_000_000))

    def tearDown(self):
        self.https.assert_not_called()

    def test_default_is_a_redacted_local_check_even_with_key(self):
        self.env["MODELBEST_API_KEY"] = "private-test-value"
        with patch("sys.argv", ["spiderman", "lamp-check", "--config", str(self.config)]):
            with redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(main(), 0)
        flags = json.loads(stream.getvalue())
        self.assertTrue(flags["map_key_present"])
        self.assertFalse(flags["capture_requested"] or flags["upload_requested"])
        self.assertNotIn("private-test-value", stream.getvalue())
        self.assertNotIn("fixture", stream.getvalue())
        self.ssh.assert_not_called()

    def test_invalid_config_or_partial_permissions_do_not_capture(self):
        for change in ({"max_age_ms": True}, {"max_age_ms": 0}, {"ssh_host": "-bad"},
                       {"api_key": "private-test-value"}, {"version": "2"}, {"source_id": "simulated-pineacam"}):
            self.config.write_text(json.dumps(self.params | change), encoding="utf-8")
            with self.subTest(change=change), self.assertRaises(ValueError) as error:
                run_check(self.config, allow_capture=True)
            self.assertNotIn("private-test-value", str(error.exception))
        with self.assertRaises(ValueError):
            run_check(TEMPLATE, allow_capture=True)
        with self.assertRaises(ValueError):
            run_check(TEMPLATE, allow_map=True)
        self.ssh.assert_not_called()

    def test_no_key_or_invalid_round_stops_before_shot(self):
        with self.assertRaises(PermissionError):
            run_check(self.config, allow_capture=True, allow_map=True)
        for phase, group in (("sample", "a"), ("after", None), ("before", "../")):
            with self.assertRaises(ValueError):
                run_check(self.config, allow_capture=True, allow_map=True, phase=phase, round_id=group)
        self.ssh.return_value.assert_not_called()

    def test_photo_only_neither_uploads_nor_replaces_an_existing_file(self):
        result = run_check(self.config, allow_capture=True)
        self.assertFalse(result["upload_requested"])
        self.assertTrue(Path(result["file"]).is_file())
        self.assertFalse((self.root / "lamp").exists())
        with self.assertRaises(FileExistsError):
            run_check(self.config, allow_capture=True)
        self.frame["observed_at_ms"] -= 1
        with self.assertRaises(ValueError):
            run_check(self.config, allow_capture=True)

    def test_inspection_records_only_metadata_and_failure_counts(self):
        self.env["MODELBEST_API_KEY"] = "private-test-value"
        model = MiniCPM(model_id=self.params["model_id"], transport=lambda request: {
            "model": request["model"], "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"target": "desk-lamp", "state": "on"}),
            }}],
        })
        with patch.object(MiniCPM, "from_map", return_value=model):
            first = run_check(self.config, allow_capture=True, allow_map=True, label="off")
            self.ssh.return_value.side_effect = TimeoutError()
            second = run_check(self.config, allow_capture=True, allow_map=True, label="on")
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.assertEqual(first["result"]["status"], "needs_attention")
        self.assertEqual(second["result"]["status"], "needs_review")
        folder = self.root / "lamp"
        stats = summarize(folder)["live"]["samples"]
        self.assertEqual(stats["attempts"], 2)
        self.assertEqual(stats["false_alerts"], 1)
        self.assertEqual(stats["outcomes"]["capture_failed"], 1)
        self.assertFalse((self.root / "captures").exists())
        for path in folder.glob("*.json"):
            text = path.read_text("utf-8")
            for private in ("private-test-value", "fixture-host", self.frame["jpeg_base64"]):
                self.assertNotIn(private, text)

    def test_rehearsal_does_not_add_field_measurements(self):
        result = rehearse()
        self.assertEqual((result["files"], result["invalid"], result["duplicates"]), (15, 0, 0))
        self.assertEqual(result["live"]["samples"]["attempts"], 0)
        self.assertEqual(result["synthetic"]["comparisons"]["matched"], 3)
        for group in result["synthetic"]["samples"]["by_label"].values():
            self.assertEqual(group["correct"], 3)
        self.ssh.assert_not_called()

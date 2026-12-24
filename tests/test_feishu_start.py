"""Desktop launch and camera transport without credentials or hardware."""
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from spiderman.app import feishu_start as app
from spiderman.device_adapter import camera_ssh
from spiderman.device_adapter.pineacam import PineaCAM


class CameraSessionTests(unittest.TestCase):
    def setUp(self):
        self.popen = self.enterContext(patch.object(subprocess, "Popen"))
        self.proc = self.popen.return_value
        self.proc.stdin = BytesIO()
        self.camera = camera_ssh.CameraSession(["ssh", "board"], {})

    def test_one_login_no_startup_capture_and_distinct_frames(self):
        sample = json.loads(Path("examples/pineacam/frame-v1.json").read_text("utf8"))
        packets = [dict(sample, task_id=t, evidence_id=t * 32) for t in ("a", "b")]
        self.proc.stdout = BytesIO(b"ready\n" + b"".join(json.dumps(p).encode() + b"\n" for p in packets))
        with self.camera as run:
            camera = PineaCAM(sample["source_id"], run)
            self.assertEqual(self.proc.stdin.getvalue(), b"")
            with self.assertRaises(ValueError):
                run("invalid\ncommand")
            for t in ("a", "b"):
                self.assertEqual(camera.capture(t).evidence_id, t * 32)
            self.assertEqual(self.proc.stdin.getvalue(), b"a\nb\n")
        self.popen.assert_called_once()
        self.assertTrue(self.proc.stdin.closed and self.proc.stdout.closed)

    def test_partial_frame_or_timeout_closes_without_replaying(self):
        for failure in (b"truncated", TimeoutError()):
            self.proc.stdout = Mock()
            self.proc.stdout.readline.side_effect = [b"ready\n", failure]
            self.proc.stdin = BytesIO()
            with self.camera as run:
                for task in ("first", "second"):
                    with self.assertRaises(OSError):
                        run(task)
            self.assertEqual(self.proc.stdout.readline.call_count, 2)

    def test_failed_login_never_sends_a_task(self):
        self.proc.stdout = BytesIO(b"")
        self.proc.wait.side_effect = [subprocess.TimeoutExpired([], 2), 1]
        with self.assertRaises(OSError), self.camera:
            self.fail("must not be ready")
        self.proc.kill.assert_called_once()


class DesktopTests(unittest.TestCase):
    def setUp(self):
        local = Path(self.enterContext(TemporaryDirectory()))
        (local / "camera.local.json").write_text(json.dumps({"source_id": "desk", "ssh_host": "board"}))
        self.enterContext(patch.multiple(app, LOCAL=local, BOT=local / "bot.json", DATABASE=local / "db"))
        self.enterContext(patch.object(camera_ssh, "LOCAL", local))
        self.enterContext(patch.object(app, "version", return_value="1.9.0"))
        self.enterContext(patch.dict(os.environ, {"FEISHU_APP_SECRET": "test", "MODELBEST_API_KEY": "test"}))
        self.dialog = self.enterContext(patch.object(app, "dialog"))
        self.service = self.enterContext(patch.object(app, "start_service"))
        self.popen = self.enterContext(patch.object(subprocess, "Popen"))

    def test_cancel_and_status_only_do_not_login_to_camera_or_enable_map(self):
        self.dialog.return_value = {}
        self.assertEqual(app.main(), 0)
        self.service.assert_not_called()
        self.dialog.return_value = dict(app_id="cli_test", secret="test", map_key="", photo=False, new=False)
        self.assertEqual(app.main(), 0)
        self.popen.assert_not_called()
        self.assertIsNone(self.service.call_args.kwargs["capture"])
        self.assertFalse(self.service.call_args.kwargs["allow_map"])
        self.assertFalse(self.service.call_args.kwargs["allow_photo"])
        self.assertIsNotNone(self.service.call_args.kwargs["pairing"])

    def test_voice_uses_verified_connection_not_deployment_hash(self):
        bot = app.LOCAL / "team" / app.BOT.name
        bot.parent.mkdir()
        bot.write_text(json.dumps(dict(version="1", tenant_key="tenant", open_id="ou_demo",
            chat_id="oc_demo", case_id="demo", max_event_age_ms=30000)))
        self.dialog.return_value = dict(app_id="cli_team", secret="test", map_key="", photo=False,
                                        voice=True, new=False)
        self.assertEqual(app.main(team=True), 0)
        player = self.service.call_args.kwargs["voice_player"]
        self.assertEqual(player.command[-1], "board")
        self.assertEqual(player.source, "desk")
        self.assertNotIn("FEISHU_APP_SECRET", player.env)
        options = self.service.call_args.kwargs
        self.assertEqual(options["login"].app_id, "cli_team")
        self.assertIsNone(options["watch"])
        options["on_status"](True, "")
        self.popen.assert_not_called()
        for conflict in ({"watch": "live"}, {"watch": "replay"}, {"photo": True},
                         {"map_key": "synthetic"}, {"cards": True}, {"photos": True}, {"new": True}):
            with self.subTest(conflict=conflict), patch.dict(self.dialog.return_value, conflict):
                self.service.reset_mock()
                self.assertEqual(app.main(team=True), 1)
                self.service.assert_not_called()
                self.popen.assert_not_called()

    def test_photo_login_never_inherits_model_or_application_secrets(self):
        self.dialog.return_value = dict(app_id="cli_test", secret="test", map_key="test", photo=True, new=False)
        proc = self.popen.return_value
        proc.stdout = BytesIO(b"ready\n")
        self.assertEqual(app.main(), 0)
        self.assertFalse(any(k.startswith(("FEISHU_", "MODELBEST_"))
                             for k in self.popen.call_args.kwargs["env"]))
        self.assertTrue(self.service.call_args.kwargs["allow_map"])
        self.assertTrue(self.service.call_args.kwargs["allow_photo"])
        proc.stdin.write.assert_not_called()
        proc.stdin.close.assert_called_once()

    def test_new_round_replaces_only_terminal_binding_after_success(self):
        prior = dict(version="1", tenant_key="tenant", open_id="ou_demo", chat_id="oc_demo",
                     max_event_age_ms=30_000, case_id="prior")
        app.BOT.write_text(json.dumps(prior))
        db = sqlite3.connect(app.DATABASE)
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE workflows (case_id TEXT PRIMARY KEY, payload TEXT)")
            db.execute("INSERT INTO workflows VALUES (?,?)", ("prior", '{"state":"handling"}'))
        self.dialog.return_value = dict(app_id="cli_test", secret="test", map_key="", photo=False, new=True)
        self.assertEqual(app.main(), 0)
        self.assertIsNone(self.service.call_args.kwargs["on_bound"])
        with db:
            db.execute("UPDATE workflows SET payload=?", ('{"state":"resolved"}',))
        self.assertEqual(app.main(), 0)
        self.assertEqual(app.load_bot(app.BOT), prior)
        self.service.call_args.kwargs["on_bound"]()
        current = app.load_bot(app.BOT)
        self.assertNotEqual(current["case_id"], "prior")
        self.assertEqual(current | {"case_id": "prior"}, prior)
        self.assertTrue(app.finished_case("prior"))

    def test_team_startup_uses_separate_files_without_adopting_a_personal_binding(self):
        app.BOT.write_bytes(b"untouched")
        app.DATABASE.write_bytes(b"untouched")
        self.dialog.return_value = dict(app_id="cli_team", secret="test", map_key="", photo=False, new=False)
        self.assertEqual(app.main(team=True), 0)
        self.assertIsNone(self.service.call_args.args[1])
        self.assertEqual(self.service.call_args.args[2], app.LOCAL / "team" / app.DATABASE.name)
        self.assertEqual(self.service.call_args.kwargs["pairing"].path, app.LOCAL / "team" / app.BOT.name)
        self.assertEqual(app.BOT.read_bytes(), b"untouched")
        self.assertEqual(app.DATABASE.read_bytes(), b"untouched")
        self.popen.assert_not_called()

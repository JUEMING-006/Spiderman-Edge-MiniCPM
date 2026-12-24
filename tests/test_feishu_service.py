"""Run the complete serial service worker against synthetic SDK callbacks."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from spiderman.agent.minicpm import MiniCPM
from spiderman.app.feishu_service import Pairing, load_bot, run_service, start_service
from spiderman.app.lamp_host import load_config
from spiderman.app.workflow import SqliteWorkflowStore
from spiderman.notifications.feishu_output import FeishuOutput


def example(name):
    return json.loads((Path("examples") / name).read_text("utf-8"))


class FeishuServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bot = self.root / "bot.json"
        self.host = self.root / "lamp.json"
        self.db = self.root / "service.sqlite"
        self.settings = dict(version="1", tenant_key="tenant_test", open_id="ou_test",
                             chat_id="oc_test", case_id="test-case", max_event_age_ms=1000)
        self.bot.write_text(json.dumps(self.settings), encoding="utf-8")
        host = dict(example("pineacam/host.json"), ssh_host="test-host", source_id="test-source",
                    deployment_id="test-desk")
        self.host.write_text(json.dumps(host), encoding="utf-8")
        self.env = self.enterContext(patch.dict("os.environ", {
            "FEISHU_APP_ID": "cli_test", "FEISHU_APP_SECRET": "private-value", "MODELBEST_API_KEY": "",
            "LOCALAPPDATA": str(self.root),
        }))
        self.sdk = self.enterContext(patch("spiderman.app.feishu_service.version", return_value="1.9.0"))
        self.enterContext(patch("spiderman.app.lamp_host.shutil.which", return_value="ssh"))
        self.listen = self.enterContext(patch("spiderman.notifications.feishu_sdk.run_bot"))
        self.ssh = self.enterContext(patch("spiderman.app.feishu_service.SSHCapture"))
        self.now = 1000
        self.enterContext(patch("spiderman.app.controller.time_ns", side_effect=lambda: self.now * 1000000))
        self.ssh.return_value.side_effect = self.capture
        self.post = Mock(side_effect=self.respond)
        self.log = io.StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.enterContext(redirect_stderr(self.log))

    def test_connected_watch_and_pairing_status_do_not_send_or_capture(self):
        for watch in (False, True):
            with self.subTest(watch=watch):
                seen = Event()
                statuses = []

                def report(connected, phase):
                    statuses.append((connected, phase))
                    seen.set()

                def run(app_id, secret, accept, ready):
                    output = FeishuOutput(self.post)
                    output.is_connected = lambda: True
                    ready(output)
                    self.assertTrue(seen.wait(3))

                self.listen.side_effect = run
                start_service(load_config(self.host), self.settings if watch else None, self.db,
                              serve=True, allow_map=False, allow_photo=False, on_status=report,
                              watch=(self.root / "watch.db", False) if watch else None,
                              pairing=None if watch else Pairing(self.root / "new.json"))
                self.assertTrue(statuses[0][0])
                self.assertEqual(bool(statuses[0][1]), watch)
                self.post.assert_not_called()
                self.ssh.return_value.assert_not_called()

    def tearDown(self):
        for value in ("private-value", "ou_test", "oc_test", "tenant_test", "test-host"):
            self.assertNotIn(value, self.log.getvalue())

    def capture(self, task_id):
        return json.dumps(dict(example("pineacam/frame-v1.json"), task_id=task_id,
                               source_id="test-source", observed_at_ms=self.now)).encode()

    def respond(self, path, payload):
        if path.endswith("/images"):
            return {"code": 0, "data": {"image_key": "img_test"}}
        return {"code": 0, "data": {"message_id": f"om_test_{self.post.call_count}"}}

    def event(self, command, key="om_test"):
        payload = example("feishu/private-text.json")
        payload["header"].update(app_id="cli_test", tenant_key="tenant_test", create_time=str(self.now))
        payload["event"]["sender"].update(tenant_key="tenant_test", sender_id={"open_id": "ou_test"})
        payload["event"]["message"].update(
            chat_id="oc_test", message_id=key, create_time=str(self.now),
            content=json.dumps({"text": command}))
        return payload

    def start(self, *events, **kwargs):
        def sdk(app, secret, on_event, on_ready):
            on_ready(FeishuOutput(self.post))
            for event in events:
                on_event(event)
        self.listen.side_effect = sdk
        return run_service(self.host, self.bot, self.db, serve=True, **kwargs)

    def test_preflight_offline_and_no_secrets(self):
        report = run_service(self.host, self.bot, self.db)
        self.assertFalse(report["connection_requested"])
        self.assertTrue(report["app_secret_present"])
        self.assertEqual(report["commands"], ["状态"])
        self.assertNotIn("private-value", str(report))
        self.assertFalse(self.db.exists())
        self.listen.assert_not_called()
        self.ssh.assert_not_called()
        for options in ({"allow_capture": True}, {"allow_photo": True}, {"allow_map": True}):
            with self.assertRaises(ValueError):
                self.start(**options)
        self.listen.assert_not_called()

    def test_team_login_and_voice_share_one_receiver_without_starting_watch(self):
        from spiderman.app.desktop_start import AlreadyRunning, receiver_lock
        from spiderman.notifications.team_credentials import TeamLogin

        login = TeamLogin("cli_team", "synthetic-login")
        connected = Event()
        player = Mock()

        def sdk(app_id, secret, accept, ready):
            self.assertEqual(TeamLogin(app_id, secret), login)
            with self.assertRaises(AlreadyRunning), receiver_lock(app_id):
                self.fail("voice mode started a duplicate receiver")
            output = FeishuOutput(self.post)
            output.is_connected = lambda: True
            ready(output)
            self.assertTrue(connected.wait(3))

        self.listen.side_effect = sdk
        options = dict(serve=True, allow_map=False, allow_photo=False, login=login,
                       on_status=lambda online, phase: connected.set() if online and not phase else None,
                       voice_player=player)
        with patch.dict("sys.modules", {"av": Mock()}):
            with self.assertRaises(ValueError):
                start_service(load_config(self.host), self.settings, self.db,
                              watch=(self.root / "watch.db", False), **options)
            start_service(load_config(self.host), self.settings, self.db, **options)
        self.listen.assert_called_once()
        self.assertFalse((self.root / "watch.db").exists())
        self.ssh.return_value.assert_not_called()
        self.post.assert_not_called()
        player.assert_not_called()

    def test_voice_serial_worker_is_opt_in_and_deduplicated(self):
        from spiderman.mocks.voice import tone
        event = self.event("")
        event["event"]["message"].update(message_type="audio",
            content=json.dumps({"file_key": "file_test", "duration": 500}))
        output = FeishuOutput(self.post)
        output.download_audio = Mock(return_value=tone())
        def sdk(app, secret, accept, ready):
            ready(output)
            accept(event)
            accept(event)
        self.listen.side_effect = sdk
        with patch.dict("sys.modules", {"av": Mock()}):
            player = Mock(return_value="simulated")
            for enabled in (False, True):
                start_service(load_config(self.host), self.settings, self.db, serve=True, allow_photo=False,
                              allow_map=False, voice_player=player if enabled else None)
                self.assertEqual(output.download_audio.call_count, int(enabled))
            player.assert_called_once()
        self.ssh.return_value.assert_not_called()
        self.post.assert_not_called()

    def test_watch_mode_uses_paired_scope_and_no_ssh(self):
        responded = Event()
        def sdk(app, secret, accept, ready):
            ready(FeishuOutput(self.post))
            accept(self.event("状态"))
            self.assertTrue(responded.wait(3))

        def reply(path, payload):
            result = self.respond(path, payload)
            responded.set()
            return result
        self.post.side_effect = reply
        self.listen.side_effect = sdk
        start_service(load_config(self.host), self.settings, self.db, serve=True, allow_photo=False,
                      allow_map=False, watch=(self.root/"watch-replay.db", True))
        self.assertIn("模拟回放", self.post.call_args.args[1]["content"])
        self.ssh.return_value.assert_not_called()

    def test_bad_bindings_and_missing_dependencies_fail_before_connecting(self):
        with self.assertRaises(ValueError):
            run_service(self.host, Path("examples/feishu/bot.json"), self.db, serve=True)
        with self.assertRaises(ValueError):
            run_service(Path("examples/pineacam/host.json"), self.bot, self.db, serve=True)
        with self.assertRaises(PermissionError):
            self.start(allow_capture=True, allow_map=True)
        self.env["FEISHU_APP_SECRET"] = ""
        with self.assertRaises(ValueError):
            self.start()
        self.sdk.return_value = "unsupported"
        with self.assertRaisesRegex(ValueError, "requirements-feishu"):
            self.start()
        self.bot.write_text(json.dumps(self.settings | {"secret": "private-value"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "additional fields"):
            self.start()
        self.listen.assert_not_called()

    def test_status_only_never_captures_and_does_not_rebind_private_case(self):
        wrong = self.event("状态")
        wrong["event"]["message"]["chat_id"] = "somewhere_else"
        self.start(self.event("拍照"), self.event("检查"), wrong, self.event("状态"))
        self.ssh.return_value.assert_not_called()
        self.post.assert_called_once()
        self.bot.write_text(json.dumps(self.settings | {"open_id": "ou_another"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.start()

    def test_photo_only_runs_without_map_and_respects_restarts(self):
        options = dict(allow_capture=True, allow_photo=True)
        self.start(self.event("检查"), self.event("拍照"), **options)
        self.start(self.event("拍照"), **options)
        self.ssh.return_value.assert_called_once()
        self.assertEqual([call.args[1].get("msg_type") for call in self.post.call_args_list],
                         [None, "image", "text"])

    def test_database_owner_does_not_change_when_starting_a_new_case(self):
        self.start()
        self.bot.write_text(json.dumps(self.settings | {
            "tenant_key": "another", "case_id": "another-case",
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "separate database"):
            self.start()

    def test_interrupt_discards_queued_shots_while_finishing_the_current_one(self):
        busy, stopping = Event(), Event()
        def upload(path, payload):
            if path.endswith("/images"):
                busy.set()
                stopping.wait(5)
            return self.respond(path, payload)
        def sdk(app, secret, on_event, on_ready):
            on_ready(FeishuOutput(self.post))
            on_event(self.event("拍照"))
            self.assertTrue(busy.wait(5))
            on_event(self.event("拍照", "om_pending"))
            raise KeyboardInterrupt
        self.post.side_effect = upload
        self.listen.side_effect = sdk
        with patch("spiderman.app.feishu_service.Event", return_value=stopping):
            result = run_service(self.host, self.bot, self.db, serve=True, allow_capture=True, allow_photo=True)
        self.assertEqual(result, {"mode": "stopped"})
        self.ssh.return_value.assert_called_once()

    def test_map_only_does_not_enable_private_photos(self):
        response = {"model": "test", "choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"target": "desk-lamp", "state": "on"})}}]}
        model = MiniCPM(model_id="test", transport=lambda _: response)
        with patch.object(MiniCPM, "from_map", return_value=model):
            self.start(self.event("拍照"), self.event("检查"), allow_capture=True, allow_map=True)
        self.ssh.return_value.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1]["msg_type"], "text")
        with SqliteWorkflowStore(self.db, readonly=True) as store:
            self.assertEqual(store.get("test-case")["state"], "awaiting_confirmation")

    def test_slow_upload_does_not_block_callback_or_execute_an_expired_request(self):
        busy, release = Event(), Event()
        def upload(path, data):
            if path.endswith("/images"):
                busy.set()
                release.wait(5)
            return self.respond(path, data)
        def sdk(app, secret, on_event, on_ready):
            on_ready(FeishuOutput(self.post))
            on_event(self.event("拍照"))
            self.assertTrue(busy.wait(5))
            on_event(self.event("拍照", "om_late"))
            self.now += 1000
            release.set()
        self.post.side_effect = upload
        self.listen.side_effect = sdk
        run_service(self.host, self.bot, self.db, serve=True, allow_capture=True, allow_photo=True)
        self.ssh.return_value.assert_called_once()
        self.assertIn("expired", self.log.getvalue())

    def test_pairing_requires_recent_private_text_then_reuses_only_this_chat(self):
        path = self.root / "binding.json"
        pair = Pairing(path)
        challenge = pair.code
        group = self.event(challenge)
        group["event"]["message"]["chat_type"] = "group"
        wrong = self.event(challenge)
        wrong["header"]["app_id"] = "cli_other"
        other = self.event("状态", "om_other")
        other["event"]["sender"]["sender_id"]["open_id"] = "ou_wrong"
        old = self.event(challenge)
        old["event"]["message"]["create_time"] = str(self.now - 1)

        def sdk(app, secret, on_event, on_ready):
            on_ready(FeishuOutput(self.post))
            for payload in [group, wrong, old, self.event("拍照"), self.event(challenge + "x")]:
                on_event(payload)
            self.assertFalse(path.exists())
            self.assertFalse(self.db.exists())
            on_event(self.event(challenge))
            self.assertIsNone(pair.code)
            on_event(other)
            earlier = self.event("状态", "om_before")
            earlier["event"]["message"]["create_time"] = str(self.now - 1)
            on_event(earlier)
            on_event(self.event("拍照", "om_disabled"))
            on_event(self.event("状态", "om_read"))
        self.listen.side_effect = sdk
        start_service(load_config(self.host), None, self.db, serve=True, pairing=pair,
                      allow_photo=False, allow_map=False)
        self.post.assert_called_once()
        self.ssh.return_value.assert_not_called()
        self.assertEqual(load_bot(path)["open_id"], "ou_test")
        self.assertNotIn(challenge, path.read_text())
        self.assertNotIn("private-value", path.read_text())
        self.bot = path
        self.start(other, self.event("状态", "om_again"))
        self.assertEqual(self.post.call_count, 2)

    def test_expired_challenge_cannot_bind_and_existing_file_is_never_overwritten(self):
        pair = Pairing(self.bot)
        self.now += 900_000
        self.assertIsNone(pair.match(self.event(pair.code), "cli_test", Mock()))
        before = self.bot.read_bytes()
        pair = Pairing(self.bot)

        def sdk(app, secret, on_event, on_ready):
            on_ready(FeishuOutput(self.post))
            on_event(self.event(pair.code))
            on_event(self.event("拍照", "om_photo"))
        self.listen.side_effect = sdk
        start_service(load_config(self.host), None, self.db, serve=True, pairing=pair,
                      allow_photo=True, allow_map=False)
        self.assertEqual(self.bot.read_bytes(), before)
        self.post.assert_not_called()
        self.ssh.return_value.assert_not_called()

    def test_paired_capture_and_full_review_with_new_evidence(self):
        pair = Pairing(self.root / "binding.json")
        frames, responses = [], iter(["on", "occluded", "off"])
        sent = Event()

        def capture(task):
            frames.append(task)
            return json.dumps(dict(json.loads(self.capture(task)),
                                   evidence_id=f"{len(frames):032x}")).encode()

        def response(_):
            return {"model": "test", "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"target": "desk-lamp", "state": next(responses)})}}]}

        def post(path, data):
            if data.get("msg_type") == "text":
                sent.set()
            return self.respond(path, data)

        def sdk(app, secret, on_event, on_ready):
            on_ready(FeishuOutput(self.post))
            on_event(self.event(pair.code))
            for cmd in ["状态", "拍照", "检查", "接手", "处理完成", "复查", "复查"]:
                self.now += 10
                sent.clear()
                on_event(self.event(cmd, f"om_{self.now}"))
                self.assertTrue(sent.wait(5), cmd)
        self.post.side_effect = post
        self.listen.side_effect = sdk
        model = MiniCPM(model_id="test", transport=response)
        with patch.object(MiniCPM, "from_map", return_value=model):
            start_service(load_config(self.host), None, self.db, serve=True, pairing=pair,
                          allow_photo=True, allow_map=True, capture=capture)
        self.assertEqual(len(set(frames)), 4)
        self.assertEqual(self.post.call_count, 9)
        with SqliteWorkflowStore(self.db, readonly=True) as store:
            case = store.get(load_bot(pair.path)["case_id"])
            self.assertEqual(case["state"], "resolved")
            self.assertEqual([e["evidence_id"] for e in case["evidence"]], [f"{i:032x}" for i in (2, 3, 4)])
            self.assertFalse(store.db.connection.execute(
                "SELECT 1 FROM lamp_replies WHERE phone_received_at_ms IS NOT NULL").fetchall())

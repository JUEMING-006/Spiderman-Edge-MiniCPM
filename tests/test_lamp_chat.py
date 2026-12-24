"""Private message integration through injected transports, without a Feishu account."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from spiderman.app.lamp_chat import LampChat
from spiderman.app.workflow import SqliteWorkflowStore, Workflow
from spiderman.mocks.feishu_replay import replay_message
from spiderman.mocks.lamp_replay import _fixture, _read
from spiderman.notifications.feishu import COMMANDS, Scope
from spiderman.notifications.feishu_output import FeishuOutput


class LampChatTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "messages.sqlite"
        self.now = 1000
        self.inspector = _fixture(["on", "occluded", "off"], lambda: self.now)
        self.store = self.enterContext(SqliteWorkflowStore(self.db))
        self.flow = Workflow(self.store, clock=lambda: self.now)
        self.scope = Scope("ou_fixture", "oc_fixture", "p2p", "desk-lamp", "lamp")
        self.flow.create("lamp", self.inspector.config)
        self.post = Mock(side_effect=self.respond)
        self.chat = self.bind(COMMANDS)

    def bind(self, commands):
        return LampChat(self.flow, self.inspector, FeishuOutput(self.post),
                        app_id="cli_fixture", tenant_key="fixture-tenant", scope=self.scope,
                        commands=commands, max_age_ms=500)

    def respond(self, path, payload):
        if path.endswith("/images"):
            return {"code": 0, "data": {"image_key": "img_example"}}
        return {"code": 0, "data": {"message_id": "om_reply"}}

    def incoming(self, command):
        event = _read("feishu/private-text.json")
        event["header"]["create_time"] = str(self.now)
        event["event"]["message"].update(message_id=f"om_{self.now}", create_time=str(self.now),
                                          content=json.dumps({"text": command}))
        return event

    def test_private_photo_with_time_no_inference_and_no_redelivery_after_restart(self):
        payload = self.incoming("拍照")
        with patch.object(self.inspector.model, "observe") as observe:
            reply = self.chat.handle_verified(payload)
            observe.assert_not_called()
        self.assertIn("08:00:01.000", reply["text"])
        self.assertEqual([r["kind"] for r in reply["replies"]], ["image", "text"])
        self.assertEqual([c.args[1].get("msg_type") for c in self.post.call_args_list], [None, "image", "text"])
        self.assertFalse(self.flow.get("lamp")["evidence"])
        payload["header"]["event_id"] = "different_event"
        self.assertIsNone(self.bind(COMMANDS).handle_verified(payload))
        self.assertEqual(self.post.call_count, 3)
        rows = self.store.db.connection.execute(
            "SELECT platform_status,phone_received_at_ms FROM lamp_replies").fetchall()
        self.assertEqual(rows, [("accepted", None)] * 2)

    def test_ungranted_photo_and_wrong_chat_have_no_side_effects(self):
        payload = self.incoming("拍照")
        self.inspector.camera = Mock()
        with self.assertRaises(PermissionError):
            self.bind({"检查"}).handle_verified(payload)
        payload["event"]["message"]["chat_id"] = "other"
        with self.assertRaises(PermissionError):
            self.chat.handle_verified(payload)
        self.inspector.camera.capture.assert_not_called()
        self.post.assert_not_called()

    def test_offline_does_not_return_old_photo_or_observation(self):
        self.chat.handle_verified(self.incoming("检查"))
        before = self.flow.get("lamp")
        self.inspector.camera = Mock()
        self.inspector.camera.capture.side_effect = OSError("private device error")
        self.post.reset_mock()
        self.now += 1100
        for command in ("拍照", "检查"):
            self.now += 100
            reply = self.chat.handle_verified(self.incoming(command))
            self.assertIn("未取得有效新图", reply["text"])
            self.assertNotIn("private", str(reply))
        self.assertEqual(self.flow.get("lamp"), before)
        self.assertEqual([c.args[1]["msg_type"] for c in self.post.call_args_list], ["text", "text"])

    def test_delay_after_upload_blocks_image_message(self):
        def slow_upload(path, payload):
            if path.endswith("/images"):
                self.now += 1000
            return self.respond(path, payload)
        self.post.side_effect = slow_upload
        reply = self.chat.handle_verified(self.incoming("拍照"))
        self.assertEqual(reply["replies"][0]["platform"], "failed")
        self.assertEqual([c.args[1].get("msg_type") for c in self.post.call_args_list], [None, "text"])

    def test_private_check_sends_only_summary_and_timeout_does_not_undo_case(self):
        self.post.side_effect = TimeoutError("private details")
        reply = self.chat.handle_verified(self.incoming("检查"))
        self.assertEqual(reply["replies"][0]["platform"], "unknown")
        self.assertEqual(self.flow.get("lamp")["state"], "awaiting_confirmation")
        self.post.assert_called_once()
        body = self.post.call_args.args[1]
        self.assertEqual(body["msg_type"], "text")
        self.assertIn("灯亮", body["content"])
        self.assertNotIn("ou_fixture", body["content"])
        self.assertNotIn("private", str(reply))
        self.now += 1000
        self.assertIn("失效", self.chat.handle_verified(self.incoming("状态"))["text"])

    def test_sequence_across_connections_with_failed_delivery(self):
        def run(command, at, lamp=None, platform="accepted"):
            return replay_message(self.db, command, case_id="one", at_ms=at, lamp=lamp, platform=platform)
        first = run("检查", 1000, "on", "failed")
        self.assertEqual(first["response"]["replies"][0]["platform"], "failed")
        self.assertTrue(run("检查", 1000, "on")["duplicate"])
        self.assertEqual(run("状态", 1100)["response"]["summary"]["state"], "awaiting_confirmation")
        self.assertEqual(run("接手", 1200)["response"]["summary"]["state"], "handling")
        self.assertEqual(run("处理完成", 1300)["response"]["summary"]["state"], "awaiting_verification")
        covered = run("复查", 1400, "occluded")["response"]
        self.assertIn("遮挡", covered["text"])
        self.assertEqual(covered["summary"]["state"], "awaiting_verification")
        self.assertEqual(run("复查", 1500, "off")["response"]["summary"]["state"], "resolved")
        case = self.flow.get("chat-demo-one")
        self.assertEqual(len({e["observation"]["task_id"] for e in case["evidence"]}), 3)

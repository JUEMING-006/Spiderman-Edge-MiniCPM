"""Simulate both modes in temporary stores. No actual delivery or mobile device."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

from spiderman.app.lamp import LampInspector
from spiderman.app.lamp_chat import LampChat
from spiderman.app.lamp_receipts import confirm_received, list_replies
from spiderman.app.workflow import SqliteWorkflowStore, Workflow
from spiderman.device_adapter.pineacam import PineaCAM
from spiderman.mocks.feishu_replay import replay_message
from spiderman.mocks.lamp_replay import _fixture, _read
from spiderman.notifications.feishu import COMMANDS, Scope
from spiderman.notifications.feishu_output import FeishuOutput


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "local.sqlite"
        self.now = 1000
        self.store = self.enterContext(SqliteWorkflowStore(self.path))
        self.flow = Workflow(self.store, clock=lambda: self.now)
        self.scope = Scope("ou_fixture", "oc_fixture", "p2p", "desk-lamp", "case-1")
        fixture = _fixture(["on", "off"], self.flow.clock)
        camera = PineaCAM("test-camera", self.capture)
        deployment = fixture.deployment | {"sources": {"camera": camera.source_id}}
        self.inspector = LampInspector(fixture.scene, deployment, camera, fixture.model, clock=self.flow.clock)
        self.flow.create("case-1", self.inspector.config)
        self.post = Mock(side_effect=self.respond)
        self.chat = self.bind("live")

    def bind(self, mode):
        return LampChat(self.flow, self.inspector, FeishuOutput(self.post), app_id="cli_fixture",
                        tenant_key="fixture-tenant", scope=self.scope, commands=COMMANDS,
                        max_age_ms=500, mode=mode)

    def capture(self, task):
        frame = _read("pineacam/frame-v1.json")
        frame.update(source_id="test-camera", evidence_id=uuid4().hex, task_id=task, observed_at_ms=self.now)
        return json.dumps(frame).encode()

    def respond(self, path, payload):
        if path.endswith("/images"):
            return {"code": 0, "data": {"image_key": "img_private"}}
        return {"code": 0, "data": {"message_id": f"om_sensitive_{self.post.call_count}"}}

    def send(self, command):
        data = _read("feishu/private-text.json")
        data["header"]["create_time"] = str(self.now)
        data["event"]["message"].update(create_time=str(self.now), message_id="om_" + uuid4().hex,
                                          content=json.dumps({"text": command}))
        return self.chat.handle_verified(data)["replies"]

    def test_photo_and_time_are_independent_and_private(self):
        replies = self.send("拍照")
        records = list_replies(self.path, "case-1")
        image, text = records
        self.assertEqual([r["reply_id"] for r in records], [r["reply_id"] for r in replies])
        self.assertEqual([image["kind"], text["kind"]], ["image", "text"])
        self.assertTrue(image["evidence_id"])
        self.assertEqual(image["evidence_id"], text["evidence_id"])
        self.assertNotEqual(image["reply_id"], text["reply_id"])
        self.assertFalse(self.flow.get("case-1")["evidence"])
        self.assertEqual(list_replies(self.path, "other-case"), [])
        rows = self.store.db.connection.execute("SELECT * FROM lamp_replies ORDER BY rowid").fetchall()
        self.assertIn(sha256(b"om_sensitive_2").digest(), rows[0])
        for token in ("img_private", "om_sensitive", "oc_fixture", "ou_fixture", "message_digest"):
            self.assertNotIn(token, str((rows, replies, records)))
        confirm_received(self.path, image["reply_id"], received_at_ms=1010)
        self.assertEqual([r["phone_received_at_ms"] for r in list_replies(self.path, "case-1")],
                         [1010, None])

    def test_case_evidence_link_and_restart_without_advancing_workflow(self):
        for command in ("检查", "接手", "处理完成", "复查"):
            self.send(command)
            self.now += 10
        before = self.flow.get("case-1")
        records = list_replies(self.path, "case-1")
        old, new = [item["evidence_id"] for item in before["evidence"]]
        self.assertEqual([item["evidence_id"] for item in records], [old, old, old, new])
        self.assertTrue(all(r["phone_received_at_ms"] is None for r in records))
        reply_id = records[-1]["reply_id"]
        self.store.close()
        confirmed = confirm_received(self.path, reply_id, received_at_ms=1050)
        self.assertEqual(list_replies(self.path, "case-1")[-1], confirmed)
        self.assertEqual(confirmed, confirm_received(self.path, reply_id, received_at_ms=1050))
        with self.assertRaises(ValueError):
            confirm_received(self.path, reply_id, received_at_ms=1051)
        with SqliteWorkflowStore(self.path, readonly=True) as store:
            self.assertEqual(store.get("case-1"), before)

    def test_status_and_listing_do_not_create_or_migrate_tables(self):
        self.assertNotIn("reply_id", self.send("状态")[0])
        self.assertEqual(list_replies(self.path, "case-1"), [])
        self.assertFalse(self.store.db.connection.execute("PRAGMA table_info(lamp_replies)").fetchall())

    def test_legacy_table_only_migrates_on_send_and_cannot_confirm(self):
        db = self.store.db.connection
        key = uuid4().hex
        with db:
            db.execute("CREATE TABLE lamp_replies (id TEXT PRIMARY KEY,case_id TEXT,command TEXT,"
                       "kind TEXT,requested_at_ms INTEGER,platform_status TEXT,phone_received_at_ms INTEGER)")
            db.execute("INSERT INTO lamp_replies VALUES (?, 'case-1', '检查', 'text', 999, 'accepted', NULL)",
                       (key,))
        self.assertEqual(list_replies(self.path, "case-1")[0]["mode"], "legacy")
        self.assertEqual(len(db.execute("PRAGMA table_info(lamp_replies)").fetchall()), 7)
        with self.assertRaises(ValueError):
            confirm_received(self.path, key, received_at_ms=1000)
        self.send("检查")
        self.assertEqual([r["mode"] for r in list_replies(self.path, "case-1")], ["legacy", "live"])
        with self.assertRaises(ValueError):
            confirm_received(self.path, key, received_at_ms=1000)

    def test_synthetic_failed_and_unknown_are_not_proof(self):
        result = replay_message(self.path, "检查", case_id="test", lamp="on", at_ms=1000)
        replay = result["response"]["replies"][0]
        self.post.side_effect = [TimeoutError(), {"code": 1}, {"code": 0, "data": {}}]
        unknown, = self.send("检查")
        failed, = self.send("接手")
        missing, = self.send("处理完成")
        self.assertEqual([r["platform"] for r in (replay, unknown, failed, missing)],
                         ["accepted", "unknown", "failed", "unknown"])
        for record in (replay, unknown, failed, missing):
            with self.subTest(record=record), self.assertRaises(ValueError):
                confirm_received(self.path, record["reply_id"], received_at_ms=1020)

    def test_reject_invalid_time_identity_and_reused_platform_receipt(self):
        self.post.side_effect = None
        self.post.return_value = {"code": 0, "data": {"message_id": "om_duplicate"}}
        first, = self.send("检查")
        second, = self.send("接手")
        self.assertEqual(second["platform"], "unknown")
        for timestamp in (999, True, 1001.0, 10**18):
            with self.subTest(time=timestamp), self.assertRaises(ValueError):
                confirm_received(self.path, first["reply_id"], received_at_ms=timestamp)
        for key in ("om_duplicate", uuid4().hex, second["reply_id"]):
            with self.subTest(key=key), self.assertRaises(ValueError):
                confirm_received(self.path, key, received_at_ms=1020)
        self.assertIsNone(list_replies(self.path, "case-1")[0]["phone_received_at_ms"])

    def test_capture_failure_does_not_link_old_evidence(self):
        self.send("检查")
        self.inspector.camera = Mock()
        self.inspector.camera.capture.side_effect = OSError()
        self.send("拍照")
        latest = list_replies(self.path, "case-1")[-1]
        self.assertIsNone(latest["evidence_id"])
        self.assertEqual(latest["kind"], "text")

    def test_invalid_binding_or_missing_evidence_cannot_be_confirmed(self):
        reply, = self.send("检查")
        db = self.store.db.connection
        with db:
            db.execute("UPDATE lamp_replies SET evidence_id='missing'")
        with self.assertRaises(ValueError):
            confirm_received(self.path, reply["reply_id"], received_at_ms=1000)
        replay_message(self.path, "检查", case_id="test", lamp="on", at_ms=1000)
        with db:
            db.execute("UPDATE lamp_replies SET mode='live' WHERE case_id='chat-demo-test'")
        demo, = list_replies(self.path, "chat-demo-test")
        with self.assertRaises(ValueError):
            confirm_received(self.path, demo["reply_id"], received_at_ms=1000)

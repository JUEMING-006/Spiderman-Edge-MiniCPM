"""Synthetic inspection flow, including actual private-chat parsing. No MAP I/O."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from board.edge import map_session
from board.edge.permissions import Access, Policy
from board.edge.service import Monitor, Commands, Link
from spiderman.notifications.feishu_output import Receipt
from spiderman.agent.minicpm import MiniCPM
from tests.test_edge_remote import CONFIG, FakeCamera, FakeLease, message, sample


class InspectionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cam, self.lease = FakeCamera(), FakeLease()
        self.link = Link(CONFIG["chat_id"])
        self.link.output = Mock(disconnects=0, reconnected_at=0)
        self.commands = Commands(CONFIG, ":memory:", 10)
        self.addCleanup(self.commands.db.close)
        self.model = Mock()
        self.model.check.return_value = 2
        self.model.inspect.return_value = "整体昏暗"
        self.sent = []
        self.now = 1000
        self.m = Monitor("cam1", self.cam.cm, Mock(return_value=sample(mean=15)), self.sent.append,
                         photo=Mock(), lease=self.lease.cm, access=Access(Path(tmp.name), CONFIG),
                         inspection_model=self.model)
        self.addCleanup(self.m.close)
        self.m.save_policy(Policy(allowed=("回图",), standby=True))
        self.ins = self.m.inspection

    def receive(self, text, **kwargs):
        self.now += 10
        self.link.receive(message(text, at=self.now, **kwargs))
        self.link.poll(self.commands, self.m, self.now)

    def confirm(self, action="智能巡检"):
        self.receive(action)
        self.assertIn("可能计费", self.sent[-1])
        code = "确认巡检 " + self.ins.pending[0]
        self.receive(code)
        self.now += 50
        self.m.step(lambda: self.now)
        return code

    def finish(self):
        self.ins.worker.join(2)
        self.m.step(lambda: self.now)

    def deliver(self):
        mid = "om_" + str(self.now)
        self.link.output.send_card.return_value = Receipt("accepted", mid)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        return self.link.output.send_card.call_args.args[1]

    def click(self, name, actor="ou_test", sent=None):
        self.now += 10
        sent = sent or self.link.sent_menu
        data = json.loads(Path("examples/feishu/edge-action-v1.json").read_text("utf8"))
        data["header"].update(event_id="evt_"+str(self.now), create_time=str(self.now))
        data["event"]["operator"]["open_id"] = actor
        data["event"]["context"]["open_message_id"] = sent.message_id
        value = data["event"]["action"]["value"]
        value.update(version=sent.menu.version, command=name, code=sent.code)
        receipt = self.link.receive_button(data)
        self.link.poll(self.commands, self.m, self.now)
        return receipt["type"]

    def test_quick_inspection_confirm_and_retake(self):
        self.m.menu = self.link.send
        self.receive("更多")
        self.assertIn("智能巡检", str(self.deliver()))
        self.click("智能巡检")
        card = self.deliver()
        first = self.link.sent_menu
        self.assertIn("可能计费", str(card))
        self.assertIn("确认拍摄并分析", str(card))
        self.assertNotIn("确认巡检 ", str(card))
        self.assertEqual(self.cam.opens, 0)
        self.click("确认拍摄并分析", actor="ou_other")
        self.assertIsNone(self.ins.job)
        self.click("确认拍摄并分析")
        self.now += 30
        self.m.step(lambda: self.now)
        self.finish()
        result = self.deliver()
        self.assertIn("确认复拍并分析", str(result))
        self.assertEqual(self.click("确认拍摄并分析", sent=first), "warning")
        self.assertEqual(self.cam.opens, 1)
        self.m.read.return_value = sample(self.now+20,mean=135)
        self.model.inspect.return_value = "静物轮廓可辨"
        self.model.check.side_effect = PermissionError
        self.click("确认复拍并分析")
        self.now += 40
        self.m.step(lambda: self.now)
        self.finish()
        final = self.deliver()
        self.assertIn("复查对照", str(final))
        self.assertIn("人工确认视野", str(final))
        self.assertNotIn("确认复拍并分析", str(final))
        self.assertEqual(self.model.inspect.call_count, 2)

    def test_double_click_and_old_confirmation_do_not_resubmit(self):
        self.m.menu = self.link.send
        self.receive("智能巡检")
        self.deliver()
        old = self.link.sent_menu
        self.receive("智能巡检")
        self.click("确认拍摄并分析", sent=old)
        self.assertIsNone(self.ins.job)
        self.deliver()
        self.click("确认拍摄并分析")
        self.click("确认拍摄并分析")
        self.now += 40
        self.m.read.return_value = sample(self.now-1,mean=15)
        self.m.step(lambda: self.now)
        self.finish()
        self.assertEqual(self.model.inspect.call_count,1)
        self.assertEqual(self.cam.opens,1)

    def test_cancel_and_expired_card_do_not_capture(self):
        self.m.menu = self.link.send
        self.receive("智能巡检")
        self.deliver()
        with patch("board.edge.service.time.monotonic",return_value=self.link.sent_menu.expires):
            self.assertEqual(self.click("确认拍摄并分析"),"warning")
        self.click("取消巡检")
        self.click("确认拍摄并分析")
        self.assertIsNone(self.ins.job)
        self.m.read.assert_not_called()

    def test_explicit_consent_release_inference_and_recheck(self):
        def inspect(data, valid):
            self.assertTrue(valid())
            self.assertEqual(self.cam.opens, self.cam.closes)
            self.assertEqual(self.lease.enters, self.lease.exits)
            self.assertIsNone(self.m.owner)
            return "整体昏暗" if self.cam.opens == 1 else "静物轮廓可辨"
        self.model.inspect.side_effect = inspect
        code = self.confirm()
        self.finish()
        self.assertIn("检查镜头", self.sent[-1])
        self.receive(code)
        self.assertIsNone(self.ins.job)
        self.m.read.return_value = sample(self.now+45, mean=126)
        self.confirm("重新巡检")
        self.finish()
        self.assertIn("复查对照", self.sent[-1])
        self.assertIn("整体昏暗", self.sent[-1])
        self.assertIn("人工确认视野", self.sent[-1])
        self.assertEqual(self.cam.closes, 2)
        self.assertEqual(self.model.inspect.call_count, 2)
        self.m.photo.assert_not_called()

    def test_no_unbound_expired_or_cancelled_capture(self):
        self.receive("智能巡检", actor="ou_invalid")
        self.assertIsNone(self.ins.pending)
        self.receive("重新巡检")
        self.assertIsNone(self.ins.pending)
        self.receive("智能巡检")
        token = self.ins.pending[0]
        self.receive("全部停止")
        self.receive("确认巡检 "+token)
        self.receive("智能巡检")
        self.ins.clock = lambda: self.ins.pending[1]+1 if self.ins.pending else 1e12
        self.receive("确认巡检 " + self.ins.pending[0])
        self.m.step(lambda: self.now)
        self.assertEqual(self.cam.opens, 0)
        self.model.inspect.assert_not_called()

    def test_refuses_person_bad_source_stale_and_detector_failure(self):
        for kwargs in ({"boxes": ((1,2,3,4),)}, {"person_candidate": True},
                       {"people_available":False}, {"source":"other"}, {"clear":False},
                       {"observed":1}, {"observed":999999}):
            self.m.read.return_value = sample(**{"observed":self.now+46, "mean":25, **kwargs})
            self.confirm()
            self.assertIn("未上传", self.sent[-1])
            self.assertEqual(self.cam.closes, self.cam.opens)
        self.model.inspect.assert_not_called()

    def test_release_failure_never_uploads(self):
        self.cam.release_error = True
        self.confirm()
        self.model.inspect.assert_not_called()
        self.assertTrue(self.m.fault)

    def test_disabled_grants_and_missing_key(self):
        self.model.check.side_effect = PermissionError
        self.receive("智能巡检")
        self.assertIsNone(self.ins.pending)
        self.model.check.side_effect = None
        self.m.save_policy(Policy(allowed=("回图",)))
        self.receive("智能巡检")
        self.assertIsNone(self.ins.pending)
        self.assertEqual(self.cam.opens, 0)

    def test_pending_stop_and_disconnection_drop_late_reply(self):
        done = Event()
        self.addCleanup(done.set)
        def wait(*_):
            done.wait(2)
            return "疑似遮挡"
        self.model.inspect.side_effect = wait
        self.confirm()
        self.receive("拍照")
        self.assertIsNone(self.m.request)
        self.link.output.disconnects += 1
        self.link.poll(self.commands, self.m, self.now)
        done.set()
        self.finish()
        self.assertIsNone(self.ins.last)
        self.assertNotIn("疑似遮挡", str(self.sent))

    def test_network_error_redaction_and_no_retry(self):
        self.model.inspect.side_effect = RuntimeError("private")
        self.confirm()
        self.finish()
        self.assertNotIn("private", str(self.sent))
        self.assertIn("待核实", self.sent[-1])
        self.assertEqual(self.model.inspect.call_count, 1)

    def test_reused_evidence_does_not_recheck(self):
        self.confirm()
        self.finish()
        repeated = sample(1100, mean=115)
        repeated.frame.evidence_id = self.ins.last.evidence
        self.m.read.return_value = repeated
        self.confirm("重新巡检")
        self.assertIn("未上传", self.sent[-1])
        self.assertEqual(self.model.inspect.call_count, 1)

    def test_model_label_only_for_new_mode(self):
        model = MiniCPM(model_id="fixture", transport=lambda _: {
            "model":"fixture","choices":[{"finish_reason":"stop","message":{
                "content":'{"target":"watch-scene","state":"clear"}'}}]})
        self.assertEqual(model.inspect_watch(b"jpeg", allow_clear=True), "静物轮廓可辨")
        with self.assertRaises(ValueError):
            model.inspect_watch(b"jpeg")

    def test_single_label_or_complete_envelope_only(self):
        def check(content, model_id="fixture", finish="stop"):
            model = MiniCPM(model_id="fixture", transport=lambda _: {
                "model": model_id, "choices": [{"finish_reason":finish, "message":{"content":content}}]})
            return model.inspect_watch(b"jpeg", allow_clear=True)
        for response in ("blocked", "Blocked.", "疑似遮挡", '"blocked"',
                         '```json\n{"target":"watch-scene","state":"blocked"}\n```'):
            self.assertEqual(check(response), "疑似遮挡")
        for response in ("clear or blocked", "clear\n额外内容", "请回答 clear", "not clear",
                         '{"state":"blocked","state":"clear"}', '{"target":"other","state":"clear"}',
                         '{"state":"clear","id":"bad"}', '["clear"]'):
            with self.assertRaises(ValueError):
                check(response)
        with self.assertRaisesRegex(ValueError, "模型标识"):
            check("clear","different")
        with self.assertRaisesRegex(ValueError, "完整输出"):
            check("clear",finish="length")

    def test_per_photo_scope_binding_and_explicit_migration(self):
        class VolatileFile:
            def __init__(self):
                self.data = ""
            def lstat(self):
                return Mock(st_uid=0, st_mode=0o100600)
            def read_text(self):
                if not self.data:
                    raise FileNotFoundError
                return self.data
            def unlink(self):
                self.data = ""
        file = VolatileFile()
        binding = sha256(json.dumps([CONFIG[k] for k in (
            "source_id","app_id","tenant_key","chat_id","open_id")]).encode()).hexdigest()
        home = Mock()
        home.__truediv__ = Mock(return_value=Mock(read_text=lambda:json.dumps(CONFIG)))
        with patch.object(map_session, "session_file", return_value=file), patch.object(
                map_session, "_save", lambda p,d:setattr(p,"data",json.dumps(d))), patch.object(
                    MiniCPM, "from_map") as model:
            stream = BytesIO(b"fake-key\nPKpackage")
            map_session.prepare_map(home, stream)()
            self.assertEqual(stream.read(), b"PKpackage")
            with self.assertRaises(PermissionError):
                map_session.MapSession("wrong").check()
            session = map_session.MapSession(binding)
            self.assertIsNone(session.check())
            for _ in range(4):
                session.inspect(b"new",lambda:True)
            self.assertEqual(model.call_count, 4)
            self.assertIsNone(session.check())
            model.reset_mock()
            file.data = json.dumps(dict(binding=binding, key="fake-key", remaining=2, expires=1e12))
            self.assertEqual(session.check(),2)
            session.inspect(b"frame",lambda:True)
            self.assertEqual(session.check(),1)
            session.inspect(b"frame2",lambda:True)
            self.assertFalse(file.data)
            with self.assertRaises(FileNotFoundError):
                session.inspect(b"frame3",lambda:True)
            self.assertEqual(model.call_count, 2)
            file.data = json.dumps(dict(binding=binding, key="fake-key", remaining=1, expires=1e12))
            with patch.object(map_session, "REUSE_MAP_SESSION", True, create=True):
                stream = BytesIO(b"PKpackage")
                map_session.prepare_map(home, stream)()
                self.assertEqual(stream.read(), b"PKpackage")
            self.assertIsNone(session.check())
            self.assertNotIn("expires",file.data)

    def test_no_quota_banner_or_automatic_retry(self):
        self.model.check.return_value = None
        self.m.menu = self.link.send
        self.receive("智能巡检")
        card = self.deliver()
        self.assertNotIn("余 ", str(card))
        self.click("确认拍摄并分析")
        self.now += 60
        self.m.step(lambda:self.now)
        self.finish()
        card = self.deliver()
        self.assertIn("确认复拍并分析", str(card))
        self.assertNotIn("余 ", str(card))
        self.m.step(lambda:self.now)
        self.assertEqual(self.model.inspect.call_count, 1)

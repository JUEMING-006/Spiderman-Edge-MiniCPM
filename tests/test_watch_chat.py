"""Private text controls, simulated clocks and real SQLite. No network."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from spiderman.app import watch_photo
from spiderman.app.watch import History, Watch
from spiderman.app.watch_chat import WatchChat
from spiderman.device_adapter.pineacam import Frame
from spiderman.notifications.feishu import Scope
from spiderman.notifications.feishu_output import FeishuOutput, Receipt


class WatchChatTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.now = 1000
        self.history = History(self.path, replay=True)
        self.addCleanup(self.history.db.close)
        self.output = Mock(disconnects=0, reconnecting=False)
        self.output.send_text.return_value = Receipt("accepted", "fixture")
        self.start()
        self.watch = Watch("replay-test")
        self.watch.reference = (100, 4, 35)
        self.frame = Frame("A", "replay-test", "E", 1000, b"private-image")
        self.counter = 0

    def start(self, **options):
        binding = dict(app_id="cli_fixture", tenant_key="fixture-tenant", max_age_ms=1000,
                       scope=Scope("ou_fixture", "oc_fixture", "p2p", "workspace", "case"))
        self.chat = WatchChat(self.path, True, self.output, binding, clock=lambda: self.now, **options)
        self.addCleanup(self.chat.close)

    def add(self, kind="up"):
        f = replace(self.frame, task_id=f"T{self.now}", evidence_id=f"E{self.now}",
                    observed_at_ms=self.now)
        sample = SimpleNamespace(frame=f, mean=150, bright=10, dark=0, measured={"video_ms": 5100})
        self.history.add(self.watch, sample, (), (kind,))
        self.history.pulse(f.source_id, self.now, True)
        return self.history.recent()[0]["code"]

    def payload(self, text):
        self.counter += 1
        payload = json.loads(Path("examples/feishu/private-text.json").read_text("utf8"))
        payload["header"]["create_time"] = str(self.now)
        payload["event"]["message"].update(message_id=f"msg{self.counter}", create_time=str(self.now),
                                           content=json.dumps({"text": text}))
        return payload

    def send(self, text):
        self.assertEqual(self.chat.receive(self.payload(text)), "accepted")
        chat, message = self.output.send_text.call_args.args
        self.assertEqual(chat, "oc_fixture")
        self.assertTrue(message.startswith("【模拟回放】"))
        self.assertNotIn("private-image", message)
        return message

    def test_startup_phase_needs_fresh_local_frames_from_the_right_source(self):
        self.assertIn("回放", self.chat.phase())
        self.history.pulse("real-camera", self.now, True)
        self.assertIn("回放", self.chat.phase())
        self.history.pulse("replay-test", self.now, False)
        self.assertEqual(self.chat.phase(), "待设防")
        self.history.pulse("replay-test", self.now, True)
        self.assertEqual(self.chat.phase(), "已设防")
        self.now += 3000
        self.assertIn("中断", self.chat.phase())
        self.output.send_text.assert_not_called()

    def test_full_followup_requires_new_evidence_and_human_review(self):
        self.assertIn("未运行", self.send("状态"))
        code = self.add()
        self.assertEqual(self.chat.notify(), "accepted")
        self.assertIsNone(self.chat.notify())
        self.assertIn("已设防", self.send("值守状态"))
        self.assertIn(code, self.send("异常"))
        self.assertIn("先处理", self.send("申请复查 "+code))
        self.now += 50
        self.assertIn("尚未复核", self.send("确认处理 "+code))
        self.now += 50
        self.assertIn("已申请", self.send("申请复查 "+code))
        job = self.history.pending_review("replay-test", self.now)
        self.assertIsNotNone(job)
        self.assertIsNone(self.history.pending_review("other", self.now))
        self.now += 60
        frame = replace(self.frame, observed_at_ms=self.now, task_id="new", evidence_id="new-image")
        self.history.compare(job["id"], frame, job["requested"], self.now, comparison="疑似遮挡")
        self.assertEqual(self.chat.notify(), "accepted")
        self.assertIsNone(self.chat.notify())
        self.assertIn("疑似遮挡", self.send("查看异常 "+code))
        self.history.annotate(job["id"], "private-image", "整体昏暗")
        self.assertIn("核对照明", self.send("查看异常 "+code))
        self.assertEqual(self.history.get(job["id"])["review"], "待查看")
        self.output.send_photo.assert_not_called()

    def test_dark_cover_keeps_observation_and_checks_lens_before_lighting(self):
        code = self.add("cover")
        self.history.annotate(1, "private-image", "整体昏暗")
        message = self.send("查看异常 " + code)
        self.assertIn("整体昏暗，先检查镜头是否被挡，再核对照明并复拍", message)
        self.assertEqual(self.history.get(1)["review"], "待查看")
        self.output.send_photo.assert_not_called()

    def test_reject_duplicate_wrong_scope_expired_or_cross_mode(self):
        for command in ("确认处理 Waaaabbbb", "查看异常 1", "拍照", "检查"):
            with self.assertRaises(ValueError):
                self.chat.receive(self.payload(command))
        bad = self.payload("状态")
        bad["event"]["message"]["chat_id"] = "oc_other"
        with self.assertRaises(PermissionError):
            self.chat.receive(bad)
        stale = self.payload("异常")
        self.now += 1100
        with self.assertRaises(ValueError):
            self.chat.receive(stale)
        self.output.send_text.assert_not_called()
        message = self.payload("状态")
        self.chat.receive(message)
        self.start()
        self.chat.receive(message)
        self.output.send_text.assert_called_once()

    def test_offline_source_and_timeout_keep_pending(self):
        code = self.add()
        self.send("确认处理 "+code)
        self.now += 3500
        self.assertIn("无法复查", self.send("申请复查 "+code))
        self.history.pulse("replay-other", self.now, True)
        self.assertIn("无法复查", self.send("申请复查 "+code))
        self.history.pulse("replay-test", self.now, True)
        self.send("申请复查 "+code)
        self.assertIsNone(self.history.pending_review("replay-test", self.now+10001))
        self.assertIsNone(self.history.get(1)["new_at"])

    def test_no_historical_push_even_on_restart_and_no_repeat_unknown(self):
        self.add()
        self.start()
        self.assertIsNone(self.chat.notify())
        self.history.delete(1)
        self.now += 10
        self.add()
        self.output.send_text.return_value = Receipt("unknown")
        self.assertEqual(self.chat.notify(), "unknown")
        self.assertIsNone(self.chat.notify())
        self.now += 100
        self.add()
        self.now += 31000
        self.assertIsNone(self.chat.notify())
        self.output.send_text.assert_called_once()

    def test_digest_after_reconnect_never_retries_unknown_or_startup_history(self):
        old = self.add()
        self.start()
        self.now += 100
        uncertain = self.add()
        self.output.send_text.return_value = Receipt("unknown")
        self.assertEqual(self.chat.notify(), "unknown")
        self.output.reconnecting = True
        self.assertIsNone(self.chat.notify())
        self.now += 300
        code = self.add("fire")
        for _ in range(4):
            self.now += 12000
            self.add()
            self.assertIsNone(self.chat.notify())
        self.output.send_text.assert_called_once()
        self.output.reconnecting = False
        self.assertEqual(self.chat.notify(), "unknown")
        body = self.output.send_text.call_args.args[1]
        for token in ("模拟回放", "已恢复", "5 条", "历史摘要", code, "疑似火焰"):
            self.assertIn(token, body)
        for token in (old, uncertain, "private-image"):
            self.assertNotIn(token, body)
        self.assertIsNone(self.chat.notify())
        self.assertEqual(self.output.send_text.call_count, 2)
        self.output.send_photo.assert_not_called()

    def test_live_gap_one_notice_per_stall_and_no_alert_for_normal_stop(self):
        live = self.path.with_name("live.db")
        chat = WatchChat(live, False, self.output, self.chat.binding, clock=lambda: self.now)
        self.addCleanup(chat.close)
        history = chat.history
        history.pulse("device", self.now, True)
        self.now += 2999
        self.assertIsNone(chat.notify())
        self.now += 1
        self.assertEqual(chat.notify(), "accepted")
        self.assertIn("最后有效画面", self.output.send_text.call_args.args[1])
        self.assertNotIn("device", self.output.send_text.call_args.args[1])
        history.interrupt(self.now)
        self.assertIsNone(chat.notify())
        history.pulse("device", self.now, True)
        history.pulse()
        self.now += 5000
        self.assertIsNone(chat.notify())
        history.pulse("device", self.now, False)
        history.interrupt(self.now)
        self.assertIsNone(chat.notify())
        history.pulse("device", self.now, True)
        history.interrupt(self.now+1)
        self.now += 100
        self.assertEqual(chat.notify(), "accepted")
        self.assertIsNone(chat.notify())
        self.assertEqual(self.output.send_text.call_count, 2)
        self.output.send_photo.assert_not_called()

    def test_fire_alert_prioritized_without_model_or_photo_upload(self):
        self.add()
        self.now += 500
        code = self.add("fire")
        self.assertEqual(self.chat.notify(), "accepted")
        body = self.output.send_text.call_args.args[1]
        self.assertIn("疑似火焰", body)
        self.assertIn(code, body)
        self.assertEqual(self.chat.notify(), "accepted")
        self.assertIn("光线变亮", self.output.send_text.call_args.args[1])
        self.output.send_photo.assert_not_called()

    def test_delayed_review_is_reported_as_history_exactly_once(self):
        code = self.add()
        self.chat.notify()
        self.send("确认处理 "+code)
        self.send("申请复查 "+code)
        self.output.reconnecting = True
        self.assertIsNone(self.chat.notify())
        frame = replace(self.frame, observed_at_ms=self.now+80, task_id="new", evidence_id="new-image")
        self.history.compare(1, frame, self.now, self.now+100, comparison="疑似遮挡")
        self.now += 42000
        self.output.reconnecting = False
        self.assertEqual(self.chat.notify(), "accepted")
        body = self.output.send_text.call_args.args[1]
        self.assertIn("历史复查对照", body)
        self.assertIn(code, body)
        self.assertIsNone(self.chat.notify())
        self.assertEqual(self.history.get(1)["result"], "digest-accepted")
        self.assertEqual(self.history.get(1)["review"], "待查看")


    def test_card_round_trip_requires_matching_receipt_and_single_click(self):
        self.start(cards=True)
        self.output.send_card.return_value = Receipt("accepted", "om_example")
        code = self.add()
        self.assertEqual(self.chat.notify(), "accepted")
        chat, card = self.output.send_card.call_args.args
        self.assertEqual(chat, "oc_fixture")
        for field in ("模拟回放", code, "光线变亮", "待查看", "确认处理", "申请复查"):
            self.assertIn(field, json.dumps(card, ensure_ascii=False))
        actions = card["elements"][1]["actions"]
        payload = json.loads(Path("examples/feishu/watch-action-v1.json").read_text("utf8"))
        event = payload["event"]
        event["action"]["value"] = actions[0]["value"]
        for parent, key, bad in ((event["operator"], "open_id", "other"),
                                 (event["context"], "open_message_id", "wrong"),
                                 (event["context"], "open_chat_id", "other"),
                                 (event["action"]["value"], "code", "Rffffeeee"),
                                 (event["action"]["value"], "version", "unknown"),
                                 (event["action"]["value"], "command", "获取新图")):
            value = parent[key]
            parent[key] = bad
            with self.assertRaises((ValueError, PermissionError)):
                self.chat.receive(payload)
            parent[key] = value
        self.assertIsNone(self.history.get(1)["handled"])
        self.assertEqual(self.chat.receive(payload), "accepted")
        self.start(cards=True)
        payload["header"]["event_id"] = "another"
        self.assertIsNone(self.chat.receive(payload))
        event["action"]["value"] = actions[1]["value"]
        self.assertEqual(self.chat.receive(payload), "accepted")
        self.assertIsNone(self.chat.receive(payload))
        self.assertEqual(self.output.send_text.call_count, 2)
        self.assertEqual(self.history.get(1)["requested"], self.now)

    def test_card_two_separate_photo_approvals_and_followup_on_one_event(self):
        self.start(cards=True, photos=True)
        self.output.send_card.return_value = Receipt("accepted", "om_example")
        self.output.send_photo.return_value = Receipt("accepted", "om_image")
        code = self.add()
        self.assertEqual(self.chat.notify(), "accepted")
        actions = self.output.send_card.call_args.args[1]["elements"][1]["actions"]
        original = replace(self.frame, task_id="T1000", evidence_id="E1000")
        for index, command in enumerate(("查看抓拍", "获取新图")):
            self.now += 20
            self.assertIn("需电脑逐张授权", self.send(command + " " + code))
            job = watch_photo.waiting(self.history.db, original.source_id, self.now)
            self.assertEqual(job["code"], code)
            self.assertIsNone(self.chat.notify())
            self.assertEqual(self.output.send_photo.call_count, index)
            self.now += 20
            frame = replace(self.frame, observed_at_ms=self.now, jpeg=b"new-image") if index else original
            watch_photo.decide(self.history.db, job, self.now, frame)
            self.assertEqual(self.chat.notify(), "accepted")
            self.assertEqual(self.output.send_photo.call_args.args, ("oc_fixture", frame.jpeg))
            self.assertIsNone(self.history.get(1)["new_at"])
        for index, item in enumerate(actions):
            payload = json.loads(Path("examples/feishu/watch-action-v1.json").read_text("utf8"))
            payload["header"].update(event_id=f"event{index}", create_time=str(self.now))
            payload["event"]["action"]["value"] = item["value"]
            self.assertEqual(self.chat.receive(payload), "accepted")
            self.now += 20
        job = self.history.pending_review(original.source_id, self.now)
        late = replace(original, task_id="check", evidence_id="check-image", observed_at_ms=self.now)
        with self.assertRaises(ValueError):
            self.history.compare(job["id"], replace(late, observed_at_ms=job["requested"]),
                                 job["requested"], self.now, comparison="疑似遮挡")
        self.history.compare(job["id"], late, job["requested"], self.now, comparison="疑似遮挡")
        self.assertEqual(self.chat.notify(), "accepted")
        self.assertIn("复查对照", self.send("查看异常 " + code))
        self.assertEqual(self.history.get(1)["review"], "待查看")
        self.assertEqual(self.output.send_photo.call_count, 2)

    def test_card_microseconds_keep_original_time_and_freshness_limits(self):
        self.now = 1_797_942_439_000
        self.start(cards=True)
        self.output.send_card.return_value = Receipt("accepted", "om_example")
        code = self.add()
        self.chat.notify()
        payload = json.loads(Path("examples/feishu/watch-action-v1.json").read_text("utf8"))
        payload["event"]["action"]["value"]["code"] = code
        self.now += 1500
        for invalid in ((self.now-1000)*1000, (self.now+1)*1000, self.now*1_000_000):
            payload["header"]["create_time"] = str(invalid)
            with self.assertRaises(ValueError):
                self.chat.receive(payload)
        self.assertIsNone(self.history.get(1)["handled"])
        created = self.now-238
        for timestamp in (created, str(created), created*1000+567, str(created*1000+567)):
            payload["header"]["create_time"] = timestamp
            self.assertEqual(self.chat.parse(payload)[1], created)
        self.assertEqual(self.chat.receive(payload), "accepted")
        self.assertEqual(self.history.get(1)["handled"], self.now)
        self.assertIsNone(self.chat.receive(payload))
        self.output.send_text.assert_called_once()

    def test_card_fallback_only_for_definite_rejection(self):
        self.start(cards=True)
        for status in ("failed", "unknown"):
            self.now += 1
            self.add()
            self.output.send_card.return_value = Receipt(status)
            self.chat.notify()
            self.assertIsNone(self.chat.notify())
        self.output.send_text.assert_called_once()

    def test_interrupt_and_stop_cancel_review_across_rearming(self):
        for stop in (False, True):
            self.now += 100
            code = self.add()
            self.send("确认处理 "+code)
            self.send("申请复查 "+code)
            self.now += 110
            self.history.pulse("replay-test", self.now, True)
            if stop:
                self.history.pulse()
            else:
                self.history.interrupt(self.now+1)
            self.history.pulse("replay-test", self.now+5, True)
            self.assertIsNone(self.history.pending_review("replay-test", self.now+10))
        gaps = self.history.db.execute("SELECT last_at FROM watch_gaps").fetchall()
        self.assertEqual([g[0] for g in gaps], [1210])

    def photo(self, mode="获取新图"):
        self.start(photos=True)
        self.frame = replace(self.frame, jpeg=b"\xff\xd8\xffphoto\xff\xd9")
        code = self.add()
        self.chat.notify()
        payload = self.payload(mode+" "+code)
        self.assertEqual(self.chat.receive(payload), "accepted")
        self.assertIsNone(self.chat.receive(payload))
        job = watch_photo.waiting(self.history.db, "replay-test", self.now)
        self.assertIsNotNone(job)
        return job

    def test_photo_disabled_people_wrong_source_and_stale(self):
        code = self.add()
        with self.assertRaises(ValueError):
            self.chat.receive(self.payload("查看抓拍 "+code))
        self.start(photos=True)
        self.assertIn("本机", self.send("获取新图 "+self.add("less")))
        self.history.pulse("replay-other", self.now, True)
        self.assertIn("未在值守", self.send("获取新图 "+code))
        self.now += 60000
        self.history.pulse("replay-test", self.now, True)
        self.assertIn("过期", self.send("查看抓拍 "+code))
        self.output.send_photo.assert_not_called()

    def test_light_event_during_brief_person_dropout_stays_local(self):
        self.start(photos=True)
        self.watch.people.stable = 1
        code = self.add()
        self.assertTrue(self.history.get(1)["private_frame"])
        self.assertIn("本机", self.send("查看抓拍 "+code))
        self.output.send_photo.assert_not_called()

    def test_original_and_new_photo_are_distinct_and_never_mark_reviewed(self):
        for mode in ("查看抓拍", "获取新图"):
            self.now += 100
            job = self.photo(mode)
            original = replace(self.frame, task_id=f"T{self.now}", evidence_id=f"E{self.now}",
                               observed_at_ms=self.now)
            self.now += 20
            fresh = replace(self.frame, observed_at_ms=self.now, jpeg=b"new")
            wrong, right = (original, fresh) if mode == "获取新图" else (fresh, original)
            for bad in (wrong, replace(right, source_id="other"), replace(right, task_id=original.task_id,
                                                                         jpeg=b"other")):
                watch_photo.decide(self.history.db, job, self.now, bad)
                self.assertIsNone(self.chat.notify())
            watch_photo.decide(self.history.db, job, self.now, right)
            self.output.send_photo.return_value = Receipt("unknown")
            self.assertEqual(self.chat.notify(), "unknown")
            self.assertIsNone(self.chat.notify())
            self.assertEqual(self.output.send_photo.call_args.args, ("oc_fixture", right.jpeg))
            self.assertIsNone(self.history.get(job["event"])["new_at"])
            self.assertIn("回执未知", self.send("查看异常 "+job["code"]))
        self.assertEqual(self.output.send_photo.call_count, 2)

    def test_denial_timeout_disconnect_and_reconnect_prevent_photo(self):
        for fault in ("deny", "timeout", "disconnect", "reconnect"):
            self.now += 100
            job = self.photo()
            self.now += 50
            frame = replace(self.frame, observed_at_ms=self.now)
            watch_photo.decide(self.history.db, job, self.now, None if fault == "deny" else frame)
            if fault == "timeout":
                self.now += 30000
                self.history.pulse("replay-test", self.now, True)
            if fault == "disconnect":
                self.history.interrupt(self.now)
            if fault == "reconnect":
                self.output.reconnecting = True
                self.chat.notify()
                self.output.reconnecting = False
            self.chat.notify()
            self.chat.notify()
        self.output.send_photo.assert_not_called()

    def test_disconnect_during_upload_does_not_post_message(self):
        job = self.photo()
        self.now += 20
        watch_photo.decide(self.history.db, job, self.now, replace(self.frame, observed_at_ms=self.now))
        def upload(path, payload):
            self.history.interrupt(self.now)
            return {"code": 0, "data": {"image_key": "fake"}}
        transport = Mock(side_effect=upload)
        self.chat.output = FeishuOutput(transport)
        self.assertEqual(self.chat.notify(), "failed")
        transport.assert_called_once()
        self.assertIn("image", transport.call_args.args[1])
        transport.side_effect = None
        transport.return_value = {"code": 0, "data": {"message_id": "gap"}}
        self.assertEqual(self.chat.notify(), "accepted")
        self.assertEqual(transport.call_args.args[1]["msg_type"], "text")
        self.assertIn("画面中断", transport.call_args.args[1]["content"])
        self.assertIsNone(self.chat.notify())

    def test_fast_reconnect_and_slow_approval_do_not_leak_photos(self):
        for fault in ("between-polls", "expired"):
            job = self.photo()
            self.now += 10
            watch_photo.decide(self.history.db, job, self.now, replace(self.frame, observed_at_ms=self.now))
            if fault == "between-polls":
                self.output.disconnects += 1
            else:
                for _ in range(30):
                    self.now += 1000
                    self.history.pulse("replay-test", self.now, True)
            self.chat.notify()
            self.chat.notify()
            self.output.send_photo.assert_not_called()

    def test_uploaded_photo_expires_before_send(self):
        job = self.photo()
        self.now += 100
        watch_photo.decide(self.history.db, job, self.now, replace(self.frame, observed_at_ms=self.now))
        def slow_upload(path, payload):
            for _ in range(30):
                self.now += 1000
                self.history.pulse("replay-test", self.now, True)
            return {"code": 0, "data": {"image_key": "fake"}}
        transport = Mock(side_effect=slow_upload)
        self.chat.output = FeishuOutput(transport)
        self.assertEqual(self.chat.notify(), "failed")
        transport.assert_called_once()
        self.assertIsNone(self.chat.notify())

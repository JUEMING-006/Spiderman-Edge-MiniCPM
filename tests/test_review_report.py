"""Exercise both report buckets using temporary, synthetic records only."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from spiderman.app.lamp_receipts import begin_reply, confirm_received, finish_reply
from spiderman.app.review_report import summarize_reviews
from spiderman.app.workflow import SqliteWorkflowStore, Workflow
from spiderman.decision.rules import CheckConfig
from spiderman.mocks.feishu_replay import replay_message
from spiderman.mocks.lamp_replay import replay_lamp
from spiderman.notifications.feishu import Event, Scope
from spiderman.notifications.feishu_output import Receipt
from spiderman.protocol import message


class ReviewReportTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "reviews.sqlite"

    def make_case(self, key="private-case", *, stop_at="复查", initial="present"):
        cfg = CheckConfig("desk-lamp", "lighting", "r1", "fixture-camera", "absent", max_age_ms=100)
        scope = Scope("fixture-person", "fixture-chat", "p2p", cfg.scene_id, key)
        tick, replies = 1000, {}
        with SqliteWorkflowStore(self.path) as store:
            flow = Workflow(store, clock=lambda: tick)
            flow.create(key, cfg)
            db = store.db.connection
            for command in ("检查", "接手", "处理完成", "复查"):
                tick += 10
                if command == "接手":
                    flow.confirm(key, actor=scope.actor)
                elif command == "处理完成":
                    flow.handled(key, actor=scope.actor)
                else:
                    frame = f"frame-{key}-{tick}"
                    obs = message("observation", task_id=f"task-{key}-{tick}", source=cfg.source,
                                  observed_at_ms=tick, intent="report_marker", detail="lamp_visible",
                                  finding=initial if command == "检查" else "absent")
                    flow.observe(key, obs, evidence_id=frame, scope=(cfg.scene_id, cfg.check_id, cfg.revision))
                event = Event(f"evt-{tick}", scope, command, tick)
                reply = begin_reply(db, event, "text", "live", frame, tick)
                finish_reply(db, reply, Receipt("accepted", f"om_{key}_{tick}"))
                replies[command] = reply
                if command == stop_at:
                    return replies

    def test_three_synthetic_rechecks_and_no_receipt_replay(self):
        for case in ("a", "b", "c"):
            for tick, (command, lamp) in enumerate((
                    ("检查", "on"), ("接手", None), ("处理完成", None),
                    ("复查", "occluded"), ("复查", "off")), 1000):
                replay_message(self.path, command, case_id=case, at_ms=tick, lamp=lamp)
        summary = summarize_reviews(self.path)
        self.assertEqual(summary["synthetic"], dict(cases=3, completed=3, platform_accepted=0, phone_confirmed=0))
        self.assertEqual(summary["live"]["cases"], 0)
        replay_lamp(self.path)
        self.assertEqual(summarize_reviews(self.path)["synthetic"]["completed"], 4)

    def test_only_both_matched_mobile_receipts_count_and_query_is_private(self):
        replies = self.make_case()
        self.assertEqual(summarize_reviews(self.path)["live"], dict(cases=1, completed=1, platform_accepted=1, phone_confirmed=0))
        for command in ("复查", "接手", "处理完成"):
            confirm_received(self.path, replies[command], received_at_ms=1100)
        self.assertEqual(summarize_reviews(self.path)["live"]["phone_confirmed"], 0)
        confirm_received(self.path, replies["检查"], received_at_ms=1100)
        before = self.path.read_bytes()
        self.assertEqual(summarize_reviews(self.path), {
            "live": dict(cases=1, completed=1, platform_accepted=1, phone_confirmed=1),
            "synthetic": dict(cases=0, completed=0, platform_accepted=0, phone_confirmed=0), "excluded": 0})
        self.assertEqual(self.path.read_bytes(), before)

    def test_unfinished_or_already_off_cases_do_not_count(self):
        self.make_case("already-off", stop_at="检查", initial="absent")
        for index, step in enumerate(("检查", "接手", "处理完成")):
            self.make_case(f"open-{index}", stop_at=step)
        self.assertEqual(summarize_reviews(self.path)["live"], dict(cases=4, completed=0, platform_accepted=0, phone_confirmed=0))

    def test_untrustworthy_receipts_cannot_confirm_delivery(self):
        replies = self.make_case()
        for command in ("检查", "复查"):
            confirm_received(self.path, replies[command], received_at_ms=1100)
        db = self.enterContext(SqliteWorkflowStore(self.path)).db.connection
        for field, bad in (("phone_received_at_ms", 1039), ("requested_at_ms", 1030),
                           ("message_digest", None), ("platform_status", "unknown"), ("command", "拍照"),
                           ("evidence_id", "wrong"), ("kind", "image"), ("mode", "synthetic")):
            with self.subTest(field=field):
                reply_id = replies["复查"]
                original, = db.execute(f"SELECT {field} FROM lamp_replies WHERE id=?", (reply_id,)).fetchone()
                with db:
                    db.execute(f"UPDATE lamp_replies SET {field}=? WHERE id=?", (bad, reply_id))
                result = summarize_reviews(self.path)
                self.assertEqual(result["live"]["phone_confirmed"], 0)
                self.assertEqual(result["live"]["platform_accepted"], int(field == "phone_received_at_ms"))
                self.assertEqual(result["excluded"], int(field == "mode"))
                with db:
                    db.execute(f"UPDATE lamp_replies SET {field}=? WHERE id=?", (original, reply_id))

    def test_old_schema_and_relabeled_demos_are_never_live(self):
        replay_message(self.path, "检查", case_id="demo", at_ms=1000, lamp="on")
        with SqliteWorkflowStore(self.path) as store:
            db = store.db.connection
            with db:
                db.execute("UPDATE lamp_replies SET mode='live'")
            self.assertEqual(summarize_reviews(self.path)["excluded"], 1)
            with db:
                db.execute("ALTER TABLE lamp_replies RENAME TO original")
                db.execute("CREATE TABLE lamp_replies AS SELECT id,case_id,command,kind,requested_at_ms,"
                           "platform_status,phone_received_at_ms FROM original")
            self.assertEqual(summarize_reviews(self.path)["excluded"], 1)
            self.assertEqual(len(db.execute("PRAGMA table_info(lamp_replies)").fetchall()), 7)

    def test_corrupt_chain_or_stale_evidence_is_excluded(self):
        self.make_case()
        store = self.enterContext(SqliteWorkflowStore(self.path))
        case = store.get("private-case")
        for obj, field, bad in (
                (case["evidence"][1]["observation"], "observed_at_ms", 1030),
                (case["evidence"][1]["observation"], "source", "other-camera"),
                (case["evidence"][1]["observation"], "detail", "occluded"),
                (case["evidence"][1]["observation"], "task_id", "task-private-case-1010"),
                (case["history"][2], "at_ms", 999),
                (case["history"][3], "actor", "unassigned"),
                (case["history"][4], "at_ms", 1140),
                (case["history"][4], "evidence_id", "frame-private-case-1010"),
                (case["history"][4]["decision"], "reason", "mismatch"),
                (case, "verification_after_ms", None)):
            with self.subTest(field=field, bad=bad):
                original, obj[field] = obj[field], bad
                with store.db.connection as db:
                    db.execute("UPDATE workflows SET payload=?", (json.dumps(case),))
                self.assertEqual(summarize_reviews(self.path)["excluded"], 1)
                obj[field] = original

    def test_reused_evidence_disqualifies_both_cases_and_damaged_json_is_skipped(self):
        for key in ("one", "two", "three", "four"):
            self.make_case(key)
        with SqliteWorkflowStore(self.path) as store, store.db.connection as db:
            db.execute("UPDATE workflows SET payload=replace(payload,'frame-two','frame-one') WHERE case_id='two'")
            db.execute("UPDATE workflows SET payload='{' WHERE case_id='three'")
        result = summarize_reviews(self.path)
        self.assertEqual(result["excluded"], 3)
        self.assertEqual(result["live"]["completed"], 1)

    def test_missing_database_is_not_created(self):
        with self.assertRaises(sqlite3.OperationalError):
            summarize_reviews(self.path)
        self.assertFalse(self.path.exists())

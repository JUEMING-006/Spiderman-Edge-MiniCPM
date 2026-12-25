"""Offline tests for bounded local incident evidence (phase B)."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from board.edge.incident_archive import (
    IncidentArchive, VERSION, DELIVERY_CHANNELS, record_markers,
    record_detail_text, history_text, DELIVERY_STATUS_LABELS,
)
from board.edge.service import _archive_delivery

BASE = 1_700_000_000_000


def sample(at, *, hazards=(), boxes=(), clear=True, people_available=True,
           candidate=False, hazards_available=True, mean=120, bright=10):
    frame = SimpleNamespace(source_id="cam1", observed_at_ms=at,
                            task_id="task-" + str(at), evidence_id="ev-" + str(at))
    pic = b"\xff\xd8img" + str(at).encode() + b"\xff\xd9"
    return SimpleNamespace(frame=frame, jpeg=pic, histogram=[0] * 256,
                           mean=mean, bright=bright, dark=4.0, boxes=tuple(boxes),
                           clear=clear, people_available=people_available,
                           person_candidate=candidate, hazards=tuple(hazards),
                           hazards_available=hazards_available)


def people(sample_value):
    return {
        "clear": sample_value.clear,
        "available": sample_value.people_available,
        "person_candidate": sample_value.person_candidate,
        "boxes": sample_value.boxes,
        "stable": 0,
        "obstructed": not sample_value.clear,
        "frame_ok": True,
    }


class ArchiveCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.archive = IncidentArchive(self.home, "binding-fixture")
        self.addCleanup(self.archive.flush)

    def obs(self, s, now, *, allow_images=False, calibrated=True,
            fire_active=False, smoke_active=False, event_id=None, enable=True):
        self.archive.observe(
            s, now_ms=now, round_id="round-1", source="cam1", grant_version=3,
            armed=True, calibrated=calibrated, allow_record=enable,
            allow_images=allow_images, people=people(s), scores={"fire_max": 0.8},
            fire_active=fire_active, smoke_active=smoke_active,
            hazards_available=s.hazards_available, event_id=event_id)


class ArchiveTests(ArchiveCase):
    def test_candidate_upgrades_in_place_with_frame_ids(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False)
        rid = self.archive._open["fire"]["manifest"]["id"]
        self.obs(sample(BASE + 200, hazards=("fire",)), BASE + 200,
                 allow_images=False, fire_active=True, event_id="EV-87654321")
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["id"], rid)
        self.assertEqual(record["state"], "confirmed")
        self.assertEqual(record["event_id"], "EV-87654321")
        self.assertEqual(record["first_frame"]["task_id"], "task-" + str(BASE))
        self.assertTrue(record["first_frame"]["evidence_id"])
        self.assertEqual(record["last_frame"]["observed_ms"], BASE + 200)

    def test_uncalibrated_recovery_is_explicitly_unreliable(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False,
                 calibrated=False, fire_active=True)
        self.obs(sample(BASE + 100), BASE + 100, allow_images=False, calibrated=False)
        self.obs(sample(BASE + 5200), BASE + 5200, allow_images=False, calibrated=False)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["state"], "recovered")
        self.assertFalse(record["comparison"]["reliable"])
        self.assertIn("无事前对照", record["comparison"]["reasons"])
        self.assertIn("环境基准不足", record["comparison"]["reasons"])

    def test_short_candidate_stays_transient_and_metrics_only_without_retention(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False)
        self.obs(sample(BASE + 120), BASE + 120, allow_images=False)
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["version"], VERSION)
        self.assertEqual(record["state"], "transient")
        self.assertIn("短暂候选，未确认", record["display_state"])
        self.assertEqual(record["hit_frames"], 1)
        self.assertEqual(record["missing_reason"], "images_not_authorized")
        self.assertEqual(record["roles"], {})
        self.assertEqual(record["first_observed_ms"], BASE)
        if os.name == "posix":
            self.assertEqual((self.archive.folder / record["id"]).stat().st_mode & 0o777, 0o700)

    def test_pre_first_confirmed_recovery_roles_manifest_and_private_modes(self):
        for i in range(4):
            at = BASE - 2000 + i * 500
            self.obs(sample(at), at, allow_images=True)
        first = sample(BASE, hazards=("fire",), mean=160, bright=35)
        self.obs(first, BASE, allow_images=True)
        self.obs(sample(BASE + 200, hazards=("fire",), mean=170, bright=40),
                 BASE + 200, allow_images=True, fire_active=True, event_id="EV-12345678")
        self.obs(sample(BASE + 500), BASE + 500, allow_images=True)
        self.obs(sample(BASE + 5600, mean=125, bright=12), BASE + 5600, allow_images=True)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["state"], "recovered")
        self.assertIn("待人工核实", record["display_state"])
        self.assertEqual(record["event_id"], "EV-12345678")
        self.assertEqual(record["confirmed_ms"], BASE + 200)
        self.assertEqual(len(record["pre"]), 4)
        self.assertEqual(set(record["roles"]), {"first", "confirmed", "recovery"})
        # The recovery frame is stored as a new role; first is never replaced.
        self.assertEqual(record["roles"]["first"]["observed_ms"], BASE)
        self.assertIn("recovery", record["roles"])
        self.assertTrue(record["comparison"]["reliable"])
        self.assertIn("不自动解除预警", record["comparison"]["note"])
        self.assertEqual(record["comparison"]["after_ms"], BASE + 5600)
        folder = self.archive.folder / record["id"]
        if os.name == "posix":
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        for name in ("manifest.json", "first.jpg", "confirmed.jpg", "recovery.jpg",
                     "pre-0.jpg", "pre-1.jpg", "pre-2.jpg", "pre-3.jpg"):
            path = folder / name
            self.assertTrue(path.is_file(), name)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, name)

    def test_mixed_people_blocks_first_image_but_records_first_frame_metrics(self):
        self.obs(sample(BASE, hazards=("fire",), candidate=True, clear=False),
                 BASE, allow_images=True)
        self.obs(sample(BASE + 200, hazards=("fire",), clear=True),
                 BASE + 200, allow_images=True, fire_active=True)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["state"], "confirmed")
        self.assertEqual(record["first_observed_ms"], BASE)
        self.assertEqual(record["missing_reason"], "people_or_visibility_gate")
        self.assertNotIn("first", record["roles"])
        self.assertIn("confirmed", record["roles"])
        self.assertFalse((self.archive.folder / record["id"] / "first.jpg").exists())

    def test_hazard_detector_offline_does_not_finalize_transient_or_confirmed(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False)
        # Candidate remains open while detector is unavailable.
        s = sample(BASE + 200, hazards_available=False)
        self.obs(s, BASE + 200, allow_images=False)
        self.archive.flush()
        self.assertEqual(self.archive.list_records()[0]["state"], "candidate")
        self.obs(sample(BASE + 400, hazards=("fire",)), BASE + 400,
                 allow_images=False, fire_active=True)
        self.obs(s, BASE + 600, allow_images=False)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["state"], "confirmed")
        self.assertTrue(record.get("detector_unavailable"))

    def test_retention_prunes_oldest_and_respects_count_and_age(self):
        archive = IncidentArchive(self.home, "bounded", max_events=2, max_age_ms=1000)
        self.addCleanup(archive.flush)
        for i in range(3):
            at = BASE + i * 100
            s = sample(at, hazards=("fire",))
            archive.observe(s, now_ms=at, round_id="r", source="cam1", grant_version=1,
                            armed=True, calibrated=True, allow_record=True,
                            allow_images=False, people=people(s), scores={},
                            fire_active=False, smoke_active=False,
                            hazards_available=True)
            s2 = sample(at + 50)
            archive.observe(s2, now_ms=at + 50, round_id="r", source="cam1", grant_version=1,
                            armed=True, calibrated=True, allow_record=True,
                            allow_images=False, people=people(s2), scores={},
                            fire_active=False, smoke_active=False,
                            hazards_available=True)
        archive.flush()
        records = archive.list_records()
        self.assertEqual(len(records), 2)
        self.assertEqual([r["first_observed_ms"] for r in records], [BASE + 100, BASE + 200])
        # A later event with now beyond 24h/age limit evicts older records.
        at = BASE + 2000
        s = sample(at, hazards=("smoke",))
        archive.observe(s, now_ms=at, round_id="r2", source="cam1", grant_version=1,
                        armed=True, calibrated=True, allow_record=True,
                        allow_images=False, people=people(s), scores={},
                        fire_active=False, smoke_active=False, hazards_available=True)
        archive.flush()
        records = archive.list_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["first_observed_ms"], at)

    def test_write_failure_and_partial_directory_do_not_raise_or_leave_temps(self):
        partial = self.archive.folder / ".tmp-crash"
        partial.mkdir()
        (partial / "half").write_bytes(b"x")
        again = IncidentArchive(self.home, "binding-fixture")
        self.addCleanup(again.flush)
        self.assertFalse(partial.exists())
        with patch.object(Path, "mkdir", side_effect=PermissionError):
            bad = IncidentArchive(self.home, "blocked")
        self.assertFalse(bad.available)
        s = sample(BASE, hazards=("fire",))
        bad.observe(s, now_ms=BASE, round_id="r", source="cam1", grant_version=1,
                    armed=True, calibrated=True, allow_record=True, allow_images=True,
                    people=people(s), scores={}, fire_active=False, smoke_active=False,
                    hazards_available=True)
        bad.flush()
        self.assertTrue(bad.last_error)

    def test_untrusted_time_stops_new_writes_and_keeps_submitted_records(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False)
        self.obs(sample(BASE + 100), BASE + 100, allow_images=False)
        self.archive.observe(sample(BASE + 200), now_ms=0, round_id="round-1", source="cam1",
                             grant_version=3, armed=True, calibrated=True,
                             allow_record=True, allow_images=True, people={}, scores={})
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "transient")
        self.assertTrue(self.archive._time_invalid)

    def test_low_frame_rate_crosses_threshold_without_replacing_first_frame(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False)
        rid = self.archive._open["fire"]["manifest"]["id"]
        self.obs(sample(BASE + 700, hazards=("fire",)), BASE + 700,
                 allow_images=False, fire_active=True)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["id"], rid)
        self.assertEqual(record["state"], "confirmed")
        self.assertEqual(record["hit_frames"], 2)
        self.assertEqual(record["first_frame"]["observed_ms"], BASE)
        self.assertEqual(record["last_frame"]["observed_ms"], BASE + 700)


class ArchiveHistoryAndBackfillTests(ArchiveCase):
    def test_history_lists_reverse_order_with_markers_and_safe_detail(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False,
                 event_id="EV-12345678")
        rid = self.archive._open["fire"]["manifest"]["id"]
        self.obs(sample(BASE + 1000, hazards=("smoke",)), BASE + 1000,
                 allow_images=False, event_id="EV-87654321")
        self.assertTrue(self.archive.note_delivery(
            event_id="EV-12345678", channel="feishu_text", status="accepted",
            detail="platform_accepted", at_ms=BASE + 10))
        self.assertTrue(self.archive.note_delivery(
            event_id="EV-12345678", channel="feishu_photo", status="blocked",
            detail="people_or_visibility_gate", at_ms=BASE + 11))
        self.assertTrue(self.archive.note_delivery(
            event_id="EV-12345678", channel="map_analysis", status="blocked",
            detail="map_key_missing", at_ms=BASE + 12))
        self.assertTrue(self.archive.note_delivery(
            event_id="EV-12345678", channel="voice", status="played",
            detail="played_unverified", at_ms=BASE + 13))
        self.assertTrue(self.archive.note_human(
            event_id="EV-12345678", action="我来处理", actor_ref="abc123def456",
            at_ms=BASE + 20))
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 2)
        fire = next(item for item in records if item["id"] == rid)
        markers = record_markers(fire)
        self.assertIn("已通知", markers)
        self.assertIn("未分析：缺少有效 MAP 密钥", markers)
        self.assertIn("待人工核实", markers)
        self.assertEqual(DELIVERY_STATUS_LABELS["accepted"], "平台已受理")
        self.assertNotIn("手机", DELIVERY_STATUS_LABELS["accepted"])
        self.assertNotIn("确认", DELIVERY_STATUS_LABELS["accepted"])
        detail = record_detail_text(fire)
        self.assertIn("留证详情", detail)
        self.assertIn("通知：平台已受理", detail)
        self.assertIn("飞书图片：已拦截（人员或可见性未通过）", detail)
        self.assertIn("飞书文字：平台已受理", detail)
        self.assertIn("模型：未分析（缺少有效 MAP 密钥）", detail)
        self.assertIn("人工：我来处理", detail)
        self.assertNotIn("MAP 分析：", detail)
        self.assertNotIn("EV-12345678", detail)
        self.assertNotIn("round-1", detail)
        self.assertNotIn("用户已确认", detail)
        self.assertNotIn("手机实收", detail.split("说明：")[0])
        # Detail never exposes private file paths or image bytes.
        self.assertNotIn(str(self.archive.folder), detail)
        self.assertNotIn("first.jpg", detail)
        self.assertNotIn("manifest.json", detail)
        self.assertNotIn("\xff\xd8", detail)
        # History list is reverse chronological and shows both records.
        listing = history_text(records)
        self.assertLess(listing.find("疑似烟雾"), listing.find("疑似火焰"))
        self.assertIn("短暂候选，未确认", listing)
        self.assertNotIn(rid, listing)
        self.assertNotIn(str(self.archive.folder), listing)

    def test_delivery_backfill_before_record_creation_is_applied_on_bind(self):
        event_id = "EV-abcdef12"
        self.assertTrue(self.archive.note_delivery(
            event_id=event_id, channel="feishu_card", status="accepted",
            detail="platform_accepted", at_ms=BASE))
        self.assertTrue(self.archive.note_human(
            event_id=event_id, action="已核实", actor_ref="deadbeef1234", at_ms=BASE + 1))
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False,
                 event_id=event_id)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["deliveries"]["record"], "written")
        self.assertEqual(record["deliveries"]["feishu_card"], "accepted")
        self.assertEqual(record["deliveries"]["feishu_photo"], "not_attempted")
        self.assertEqual(record["human_actions"][0]["action"], "已核实")
        self.assertEqual(record["human_actions"][0]["actor_ref"], "deadbeef1234")
        self.assertIn("人工登记：已核实", record_markers(record))
        # Human registration never closes or auto-resolves the record.
        self.assertEqual(record["state"], "candidate")
        self.assertEqual(record["display_state"], "疑似火焰 · 观察中")

    def test_terminal_delivery_is_not_downgraded_and_bad_codes_are_rejected(self):
        event_id = "EV-aaaaaaaa"
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False,
                 event_id=event_id)
        self.assertTrue(self.archive.note_delivery(
            event_id=event_id, channel="map_analysis", status="returned",
            detail="observed", at_ms=BASE))
        self.assertFalse(self.archive.note_delivery(
            event_id=event_id, channel="map_analysis", status="blocked",
            detail="privacy", at_ms=BASE + 1))
        self.assertFalse(self.archive.note_delivery(
            event_id=event_id, channel="bogus", status="accepted"))
        self.assertFalse(self.archive.note_delivery(
            event_id=event_id, channel="feishu_text", status="bogus"))
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["deliveries"]["map_analysis"], "returned")
        self.assertIn("模型已返回", record_markers(record))

    def test_clear_history_deletes_immediately_and_never_resurrects_old_records(self):
        event_id = "EV-12345678"
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False,
                 event_id=event_id)
        self.archive.flush()
        old = self.archive.list_records()[0]["id"]
        self.assertTrue((self.archive.folder / old).is_dir())
        self.archive.note_delivery(event_id=event_id, channel="feishu_text",
                                   status="attempted", detail="queued", at_ms=BASE)
        removed = self.archive.clear_history()
        self.assertGreaterEqual(removed, 1)
        self.assertEqual(self.archive.list_records(), [])
        self.assertFalse((self.archive.folder / old).exists())
        # Late/queued results for the deleted record must not recreate it.
        self.archive.note_delivery(event_id=event_id, channel="feishu_text",
                                   status="accepted", detail="platform_accepted",
                                   at_ms=BASE + 1)
        self.archive.note_human(event_id=event_id, action="误报", at_ms=BASE + 2)
        self.archive.flush()
        self.assertEqual(self.archive.list_records(), [])
        # A later genuine observation is a new record, not the deleted one.
        self.obs(sample(BASE + 1000, hazards=("fire",)), BASE + 1000,
                 allow_images=False, event_id=event_id)
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        self.assertNotEqual(records[0]["id"], old)
        self.assertEqual(records[0]["deliveries"]["feishu_text"], "not_attempted")

    def test_binding_isolation_and_queue_full_degrades_without_blocking(self):
        other = IncidentArchive(self.home, "other-binding")
        self.addCleanup(other.flush)
        self.obs(sample(BASE, hazards=("fire",)), BASE, allow_images=False)
        self.archive.flush()
        self.assertEqual(len(self.archive.list_records()), 1)
        self.assertEqual(other.list_records(), [])

        gate = threading.Event()
        entered = threading.Event()
        original = IncidentArchive._write_item

        def slow(instance, *args):
            entered.set()
            gate.wait(3)
            return original(instance, *args)

        with patch.object(IncidentArchive, "_write_item", slow):
            archive = IncidentArchive(self.home, "queue-full", queue_size=1)
            self.addCleanup(archive.flush)
            self.addCleanup(gate.set)
            event_id = "EV-00000001"
            s = sample(BASE, hazards=("fire",))
            archive.observe(s, now_ms=BASE, round_id="r", source="cam1",
                            grant_version=1, armed=True, calibrated=True,
                            allow_record=True, allow_images=False,
                            people=people(s), scores={}, fire_active=False,
                            smoke_active=False, hazards_available=True,
                            event_id=event_id)
            self.assertTrue(entered.wait(1))
            self.assertTrue(archive.note_delivery(
                event_id=event_id, channel="feishu_text", status="accepted",
                detail="platform_accepted", at_ms=BASE))
            self.assertFalse(archive.note_delivery(
                event_id=event_id, channel="feishu_photo", status="accepted",
                detail="platform_accepted", at_ms=BASE))
            self.assertEqual(archive.last_error, "queue_full")
            self.assertGreaterEqual(archive.dropped, 1)
            gate.set()
            archive.flush()

    def test_comparison_text_describes_visible_change_without_auto_resolve(self):
        for i in range(4):
            at = BASE - 2000 + i * 500
            self.obs(sample(at), at, allow_images=True)
        self.obs(sample(BASE, hazards=("fire",), mean=160, bright=35), BASE,
                 allow_images=True, event_id="EV-12345678")
        self.obs(sample(BASE + 200, hazards=("fire",), mean=170, bright=40),
                 BASE + 200, allow_images=True, fire_active=True,
                 event_id="EV-12345678")
        self.obs(sample(BASE + 500), BASE + 500, allow_images=True,
                 event_id="EV-12345678")
        self.obs(sample(BASE + 5600, mean=125, bright=12), BASE + 5600,
                 allow_images=True, event_id="EV-12345678")
        self.archive.flush()
        line = self.archive.comparison_text(event_id="EV-12345678")
        self.assertIn("本地留证：疑似火焰已消退 · 待人工核实", line)
        self.assertIn("留证对照：可靠", line)
        self.assertIn("仅描述可见变化，不自动解除预警", line)
        self.assertEqual(self.archive.list_records()[0]["state"], "recovered")


class RecaptureDeliveryClassificationTests(unittest.TestCase):
    def manifest(self, **deliveries):
        values = {name: "not_attempted" for name in DELIVERY_CHANNELS}
        values["record"] = "written"
        values.update(deliveries)
        return {
            "id": "INC-1a2b3c4d",
            "kind": "fire",
            "state": "recovered",
            "display_state": "疑似火焰已消退 · 待人工核实",
            "first_observed_ms": BASE,
            "hit_frames": 1,
            "peak_score": 0.8,
            "first_people": {
                "clear": True, "available": True, "person_candidate": False,
                "boxes": [], "stable": 0, "obstructed": False, "frame_ok": True,
            },
            "roles": {},
            "missing_reason": "",
            "comparison": None,
            "deliveries": values,
            "delivery_details": {},
            "human_actions": [],
        }

    def test_archive_delivery_keeps_feishu_recapture_and_map_separate(self):
        recapture = SimpleNamespace(status="accepted", detail="platform_accepted", attempts=1)
        model = SimpleNamespace(status="accepted", detail="observed", attempts=1)
        self.assertEqual(_archive_delivery("recapture", recapture),
                         ("accepted", "platform_accepted"))
        self.assertEqual(_archive_delivery("recapture_map", model),
                         ("returned", "observed"))

    def test_recapture_feishu_only_never_claims_model_returned(self):
        detail = record_detail_text(self.manifest(recapture="accepted"))
        self.assertIn("通知：平台已受理", detail)
        self.assertIn("复拍图片：平台已受理", detail)
        self.assertIn("模型：未发起", detail)
        self.assertNotIn("模型：已返回", detail)
        self.assertNotIn("仅本地", detail)
        markers = record_markers(self.manifest(recapture="accepted"))
        self.assertIn("已通知", markers)
        self.assertIn("未分析：未发起", markers)

    def test_recapture_map_only_never_claims_feishu_delivery(self):
        detail = record_detail_text(self.manifest(recapture_map="returned"))
        self.assertIn("通知：未发起", detail)
        self.assertIn("模型：已返回", detail)
        self.assertNotIn("复拍图片：", detail)

    def test_recapture_both_channels_and_both_disabled(self):
        both = record_detail_text(self.manifest(
            recapture="accepted", recapture_map="returned"))
        self.assertIn("通知：平台已受理", both)
        self.assertIn("复拍图片：平台已受理", both)
        self.assertIn("模型：已返回", both)
        neither = record_detail_text(self.manifest())
        self.assertIn("通知：未发起", neither)
        self.assertIn("模型：未发起", neither)
        self.assertNotIn("复拍图片：", neither)

    def test_notification_statuses_are_distinct_and_do_not_hide_partial_failure(self):
        partial = self.manifest(feishu_card="accepted", feishu_photo="failed")
        partial["delivery_details"] = {"feishu_photo": {"detail": "expired_or_revoked"}}
        detail = record_detail_text(partial)
        self.assertIn("通知：部分失败", detail)
        self.assertIn("飞书卡片：平台已受理", detail)
        self.assertIn("飞书图片：失败（已过期或撤权）", detail)
        attempted = record_detail_text(self.manifest(feishu_text="attempted"))
        self.assertIn("通知：已尝试", attempted)
        self.assertIn("飞书文字：已尝试", attempted)
        self.assertNotIn("仅本地", attempted)
        unknown = record_detail_text(self.manifest(feishu_photo="unknown"))
        self.assertIn("通知：结果未知", unknown)
        self.assertIn("飞书图片：结果未知", unknown)
        blocked = self.manifest(map_analysis="blocked")
        blocked["delivery_details"] = {"map_analysis": {"detail": "map_key_missing"}}
        blocked_detail = record_detail_text(blocked)
        self.assertIn("模型：未分析（缺少有效 MAP 密钥）", blocked_detail)
        for internal in ("failed", "attempted", "unknown"):
            self.assertNotIn(internal, blocked_detail)

    def test_legacy_recapture_returned_is_unverified_not_rewritten(self):
        record = self.manifest(recapture="returned")
        before = json.dumps(record, ensure_ascii=False, sort_keys=True)
        detail = record_detail_text(record)
        self.assertIn("通知：结果未核实", detail)
        self.assertIn("复拍图片：结果未核实（旧记录）", detail)
        self.assertIn("模型：未发起", detail)
        self.assertNotIn("模型：已返回", detail)
        self.assertNotIn("仅本地", detail)
        markers = record_markers(record)
        self.assertIn("复拍图结果未核实", markers)
        self.assertNotIn("仅本地", markers)
        self.assertEqual(before, json.dumps(record, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    unittest.main()

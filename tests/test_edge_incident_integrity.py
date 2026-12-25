"""Public synthetic regressions for detection, evidence and notification boundaries."""
from io import BytesIO
import unittest
from unittest.mock import Mock, patch

from board.edge.auto_events import event_analysis_text, event_status_card, event_summary
from board.edge.camera_watch import read_sample
from board.edge.incident_archive import history_text, record_detail_text
from board.edge.map_session import MapSession
from tests.test_edge_auto_integration import AutoMonitorCase, frame
from tests.test_edge_incident_archive import ArchiveCase, BASE, sample


class ColorEvidenceTests(unittest.TestCase):
    def capture(self, *, detected, layered=False, flat=False, smoke=False):
        from PIL import Image
        im = Image.new("RGB", (640, 480), (80, 80, 80))
        if flat or layered:
            im.paste((240, 170, 40), (80, 80, 240, 200))
        if layered:
            im.paste((255, 235, 160), (110, 105, 205, 175))
        data = BytesIO()
        im.save(data, format="JPEG", quality=85)
        cam, detector = Mock(), Mock()
        cam.read.return_value.to_jpeg.return_value.to_bytes.return_value = data.getvalue()
        score = .94 if detected else 0.0
        detector.last = {"fire_max": score}
        hits = {"fire"} if detected else set()
        if smoke:
            hits.add("smoke")
        detector.detect.return_value = ([], hits, True)
        result = read_sample(cam, "fixture", detector)
        self.assertEqual(detector.last["fire_max"], score)
        self.assertEqual(result.fire_score, score)
        return result

    def test_warm_rectangle_cannot_invent_detection_or_raise_score(self):
        self.assertFalse(self.capture(detected=False, flat=True).hazards)
        self.assertFalse(self.capture(detected=False, layered=True).hazards)

    def test_rejected_colour_does_not_erase_detector_score_or_smoke(self):
        self.assertEqual(self.capture(detected=True, smoke=True).hazards, {"smoke"})
        self.assertFalse(self.capture(detected=True, flat=True).hazards)

    def test_supported_candidate_preserves_raw_score_and_separate_metrics(self):
        s = self.capture(detected=True, layered=True)
        self.assertEqual(s.hazards, {"fire"})
        self.assertGreater(s.warm_fraction, .04)
        self.assertGreater(s.core_fraction, 0)


class JobBoundaryTests(AutoMonitorCase):
    def test_active_gate_cannot_send_a_clear_frame_as_a_fire_supplement(self):
        self.auto(capture=True, map=True, safe_recapture=True)
        self.fire(person_candidate=True, clear=False)
        event = self.active_event()
        self.watch.gates["fire"].active = True
        for hazards, available in [((), True), (("fire",), False)]:
            self.now += 100
            self.monitor._advance_auto_events(
                frame(self.now, hazards=hazards, hazards_available=available), self.now, ())
            self.assertIsNone(self.monitor._auto_job)
            self.assertFalse(event.safe_recapture_used)
        self.assertEqual(self.model.calls, [])

    def test_reappearing_candidate_blocks_recovery_before_gate_rearms(self):
        self.auto(capture=True, recapture=True, recapture_map=True, map=True)
        self.fire(person_candidate=True, clear=False)
        event = self.active_event()
        self.watch.gates["fire"].active = False
        self.now += 100
        self.monitor._advance_auto_events(frame(self.now), self.now, ())
        self.now += 5100
        self.monitor._advance_auto_events(frame(self.now), self.now, ())
        self.assertEqual(event.recapture.status, "requested")
        self.now += 100
        self.monitor._advance_auto_events(frame(self.now, hazards=("fire",)), self.now, ())
        self.assertEqual(event.recapture.status, "cancelled")
        self.assertIsNone(event.recapture_photo)
        self.assertIsNone(self.monitor._auto_job)

    def test_no_billable_request_for_expired_photo_before_release(self):
        self.auto(capture=True, map=True)
        self.fire()
        event = self.active_event()
        self.now += 2100
        self.monitor.step(lambda: self.now)
        self.assertIsNone(self.monitor._auto_job)
        self.assertFalse(event.analysis_pending)
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.camera.closes, 0)

    def test_slow_camera_release_does_not_submit_an_expired_frame(self):
        self.auto(capture=True, map=True)
        self.fire()
        release = self.monitor._release_for_auto_pause

        def slow_release():
            self.now += 2100
            return release()

        self.monitor._release_for_auto_pause = slow_release
        self.monitor.step(lambda: self.now)
        self.monitor._auto_job["worker"].join(2)
        self.assertEqual(self.model.calls, [])
        self.release_model(self.now + 100)
        self.assertFalse(self.monitor._auto_paused)
        self.assertIsNotNone(self.monitor.cam)

    def test_revoke_without_another_frame_discards_preview(self):
        self.auto(capture=True, record=True, retain_images=True)
        self.monitor.archive = Mock()
        self.auto(capture=True, record=True)
        self.monitor.archive.discard_previews.assert_called_once_with()


class BillingTests(unittest.TestCase):
    def test_revoke_while_preparing_larger_model_blocks_second_request(self):
        primary, backup = Mock(), Mock()
        primary.inspect_anomaly.return_value = Mock(candidate="无法判断", uncertainty="")
        authorized = True

        def factory(**settings):
            nonlocal authorized
            if primary.inspect_anomaly.called:
                authorized = False
                return backup
            return primary

        session = MapSession("fixture")
        session._load = Mock(return_value=(None, {"key": "fixture", "mode": "per-photo"}))
        with patch("spiderman.agent.minicpm.MiniCPM.from_map", side_effect=factory):
            with self.assertRaises(TimeoutError):
                session.inspect_anomaly(b"synthetic", lambda: authorized)
        primary.inspect_anomaly.assert_called_once()
        backup.inspect_anomaly.assert_not_called()

    def test_lost_reply_cannot_start_larger_model(self):
        session = MapSession("fixture")
        session._load = Mock(return_value=(None, {"key": "fixture", "mode": "per-photo"}))
        with patch("spiderman.agent.minicpm.MiniCPM.from_map") as factory:
            factory.return_value.inspect_anomaly.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                session.inspect_anomaly(b"synthetic", lambda: True)
            factory.assert_called_once()
            factory.return_value.inspect_anomaly.assert_called_once()


class ArchiveIntegrityTests(ArchiveCase):
    def test_bad_frames_interrupt_recovery_and_never_supply_evidence(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, fire_active=True)
        self.obs(sample(BASE + 100), BASE + 100)
        wrong = sample(BASE + 5000)
        wrong.frame.source_id = "other"
        self.obs(wrong, BASE + 5000, allow_images=True)
        self.obs(sample(BASE + 5200), BASE + 5200)
        self.obs(sample(BASE + 9700, hazards_available=False), BASE + 9700)
        self.obs(sample(BASE + 10400), BASE + 10400)
        self.obs(sample(BASE + 11000), BASE + 17000, allow_images=True)
        self.obs(sample(BASE + 18000), BASE + 18000)
        self.archive.flush()
        self.assertEqual(self.archive.list_records()[0]["state"], "recovering")
        self.obs(sample(BASE + 23100), BASE + 23100)
        self.archive.flush()
        self.assertEqual(self.archive.list_records()[0]["state"], "recovered")

    def test_smoke_comparison_uses_smoke_score(self):
        self.obs(sample(BASE, hazards=("smoke",)), BASE, smoke_active=True)
        self.obs(sample(BASE + 100), BASE + 100)
        self.obs(sample(BASE + 5200), BASE + 5200)
        self.archive.flush()
        delta = self.archive.list_records()[0]["comparison"]["delta"]
        self.assertIn("smoke_score", delta)
        self.assertNotIn("fire_score", delta)

    def test_revoke_image_storage_drops_pre_event_burst(self):
        self.obs(sample(BASE), BASE, allow_images=True)
        self.obs(sample(BASE + 100, hazards=("fire",)), BASE + 100, allow_images=False)
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["pre"], [])
        self.assertFalse(list((self.archive.folder / record["id"]).glob("*.jpg")))

    def test_smoke_cannot_take_fire_delivery_id_in_a_mixed_frame(self):
        self.obs(sample(BASE, hazards=("fire", "smoke")), BASE,
                 event_id="EV-12345678", fire_active=True, smoke_active=True)
        self.archive.flush()
        records = {r["kind"]: r for r in self.archive.list_records()}
        self.assertEqual(records["fire"]["event_id"], "EV-12345678")
        self.assertIsNone(records["smoke"]["event_id"])

    def test_history_has_reliability_without_internal_identifiers(self):
        self.obs(sample(BASE, hazards=("fire",)), BASE, fire_active=True,
                 event_id="EV-12345678")
        self.obs(sample(BASE + 100), BASE + 100)
        self.obs(sample(BASE + 5200), BASE + 5200)
        self.archive.flush()
        record = self.archive.list_records()[0]
        for text in (history_text([record]), record_detail_text(record)):
            self.assertIn("对照不足", text)
            self.assertNotIn("EV-12345678", text)
            self.assertNotIn("round-1", text)


class LatestAdviceTests(unittest.TestCase):
    def test_recheck_replaces_advice_but_preserves_first_finding(self):
        event = dict(id="EV-12345678", source="camera", state="recovered",
                     analysis={"candidate": "疑似现场火焰"},
                     recapture_observed_ms=5000, recapture={"status": "observed"})
        self.assertIn("对照新图", event_analysis_text(event))
        event["recapture_analysis"] = {"candidate": "未见明确火焰"}
        for text in (event_summary(event), str(event_status_card(event, "123456"))):
            self.assertIn("疑似现场火焰", text)
            self.assertIn("未见明确火焰", text)
            self.assertIn("核对现场及周边", text)
            self.assertNotIn("已安全", text)

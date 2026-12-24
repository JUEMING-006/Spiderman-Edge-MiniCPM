"""Synthetic frames only. No account, camera, network or display needed."""
from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from spiderman.agent.minicpm import MiniCPM
from spiderman.agent.hazards import Hazards, WEIGHTS as HAZARD_WEIGHTS, checked
from spiderman.agent.people import People, YoloX, WEIGHTS
from spiderman.app.watch import GUIDANCE, History, Watch, validate_time
from spiderman.app.watch_exposure import HighlightGuard, fixed_settings, highlights
from spiderman.device_adapter.pineacam import Frame
from spiderman.device_adapter.preview import DEFAULTS, Sample


def scene(at, mean=100, contrast=35, source="synthetic"):
    hist = [0] * 256
    hist[mean - contrast] += 50
    hist[mean + contrast] += 50
    frame = Frame(f"task-{at}", source, f"photo-{at}", at, b"test-only")
    return Sample(frame, None, DEFAULTS.copy(), {"exposure": 6000, "gain": 2048}, mean,
                  sum(hist[230:]), sum(hist[:26]), hist, 0)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.at = 0
        self.watch = Watch("synthetic")

    def frames(self, count, boxes=(), hazards=(), hazards_available=True, **spec):
        events = []
        for _ in range(count):
            self.at += 200
            sample = scene(self.at, **spec)
            events.extend(self.watch.feed(sample, boxes, self.at, hazards=hazards,
                                          hazards_available=hazards_available))
        return events

    def test_hazard_detector_offline_is_unknown_not_candidate_recovery(self):
        self.frames(8)
        self.assertEqual(self.frames(7, hazards=("fire",)), ["fire"])
        self.assertTrue(self.watch.gates["fire"].active)
        self.frames(10, hazards=(), hazards_available=False)
        self.assertTrue(self.watch.gates["fire"].active)
        self.assertIn("烟火检测不可用", self.watch.status)
        self.frames(10)
        self.assertFalse(self.watch.gates["fire"].active)

    def test_hazards_require_calibration_persistence_and_clear_view_to_rearm(self):
        self.frames(7, hazards=("smoke",))
        self.assertIsNone(self.watch.reference)
        self.frames(6)
        self.assertEqual(self.frames(2, hazards=("fire",)), [])
        self.frames(2)
        self.assertEqual(self.frames(7, hazards=("fire", "smoke")), ["smoke", "fire"])
        self.assertIn("疑似火焰", self.watch.status)
        self.assertEqual(self.frames(10, mean=0, contrast=0), ["cover"])
        self.assertEqual(self.frames(8, hazards=("fire",)), [])
        self.frames(8)
        self.assertEqual(self.frames(5, hazards=("fire",)), ["fire"])

    def test_fire_during_calibration_still_confirms_and_keeps_reference_unset(self):
        events = self.frames(4, hazards=("fire",))
        self.assertIn("fire", events)
        self.assertIsNone(self.watch.reference)
        self.assertIn("尚未设防", self.watch.status)

    @unittest.skipUnless(find_spec("PIL"), "optional Pillow")
    def test_benchmark_counts_class_errors_once_per_clip(self):
        from spiderman.app.watch_benchmark import measure
        from spiderman.mocks.watch_clip import interference
        people, hazards = Mock(), Mock()
        people.detect.return_value = ()
        hazards.detect.side_effect = [()] * 8 + [[("fire", (), .9)]] * 17
        result = measure(interference("screen"), people, hazards, {"smoke"})
        self.assertEqual(result["frames"], 24)
        self.assertEqual(result["false_positives"], ["fire"])
        self.assertEqual(result["misses"], ["smoke"])

    def test_hazard_model_integrity(self):
        with self.assertRaises(ValueError):
            checked(b"not the pinned export")

    @unittest.skipUnless(find_spec("cv2"), "optional OpenCV")
    def test_hazard_labels_padding_and_overlap(self):
        import numpy as np
        output = np.zeros((1, 6, 8400), dtype=np.float32)
        output[0, :, 0] = [80, 160, 80, 100, .82, 0]
        output[0, :, 1] = [80, 160, 80, 100, .78, 0]
        output[0, :, 2] = [80, 160, 80, 100, 0, .71]
        output[0, :, 3] = [80, 10, 20, 10, 0, .93]
        output[0, :, 4] = [300, 190, 60, 40, .48, .31]
        result = Hazards.decode(output, 320, 240, 0, 80, 2)
        self.assertEqual([(k, box) for k, box, _ in result],
                         [("smoke", (20, 15, 40, 50)), ("fire", (20, 15, 40, 50))])
        output[0, 2, 2] = np.nan
        with self.assertRaises(ValueError):
            Hazards.decode(output, 320, 240, 0, 80, 2)

    @unittest.skipUnless(HAZARD_WEIGHTS.is_file() and find_spec("cv2") and find_spec("PIL"),
                         "optional fire/smoke weights")
    def test_real_hazard_weights_synthetic_room(self):
        from spiderman.mocks.watch_clip import room
        detector = Hazards()
        for t in (0, 6, 16, 26):
            self.assertEqual(detector.detect(room(t)), [])

    def test_calibration_needs_clear_stable_empty_frames(self):
        self.frames(8, boxes=[(0, 0, 12, 20)])
        self.frames(8, mean=4, contrast=0)
        self.frames(8, contrast=0)
        self.frames(1, mean=150)
        self.frames(5)
        self.assertIsNone(self.watch.reference)
        self.frames(1)
        self.assertEqual(self.watch.reference, (100, 0, 35))
        self.assertFalse(fixed_settings(scene(0))["auto"])
        self.assertEqual(fixed_settings(scene(0))["exposure"], 6000)

    def test_glint_sustained_change_and_recovery(self):
        self.frames(6)
        self.assertEqual(self.frames(2, mean=145), [])
        self.frames(2)
        self.assertEqual(self.frames(9, mean=145), ["up"])
        self.assertEqual(self.frames(9, mean=125), [])
        self.assertEqual(self.frames(9, mean=145), [])
        self.frames(9)
        self.assertEqual(self.frames(4, mean=145), ["up"])
        self.assertEqual(self.frames(8, mean=60), ["down"])

    def test_bright_region_without_mean_change(self):
        self.frames(6)
        fired = []
        for i in range(4):
            self.at += 200
            fired.extend(self.watch.feed(replace(scene(self.at), bright=15), (), self.at))
        self.assertEqual(fired, ["up"])

    def test_cover_has_priority_and_rearms(self):
        self.frames(6)
        cover = dict(mean=6, contrast=1, boxes=[(0, 0, 80, 140)])
        self.assertEqual(self.frames(15, **cover), ["cover"])
        self.frames(9)
        self.assertEqual(self.frames(6, mean=90, contrast=2), ["cover"])

    def test_person_requires_persistence_and_can_coincide_with_light(self):
        self.frames(6)
        person = [(80, 30, 90, 180)]
        self.assertEqual(self.frames(2, person), [])
        self.frames(1)
        self.assertEqual(self.frames(10, person, mean=150), ["person", "up"])
        self.frames(7)
        self.assertEqual(self.frames(4, person), ["person"])

    def test_stale_future_duplicate_or_wrong_source(self):
        self.frames(6)
        for at, source, now in [(1200, "synthetic", 1200), (1300, "other", 1300),
                                (1400, "synthetic", 1399), (1400, "synthetic", 3400),
                                (3300, "synthetic", 3300)]:
            with self.assertRaises(ValueError):
                self.watch.feed(scene(at, source=source), (), now)
        for k in ("task_id", "evidence_id"):
            photo = scene(1400)
            duplicate = replace(photo.frame, **{k: getattr(self.watch.last, k)})
            with self.assertRaises(ValueError):
                self.watch.feed(replace(photo, frame=duplicate), (), 1400)
        validate_time(scene(100), 2099)

    def test_stable_counts_and_occlusion_freeze(self):
        self.frames(6)
        one = [(10, 30, 40, 120)]
        self.assertEqual(self.frames(5, one), ["person"])
        self.assertEqual(self.frames(2, one*2), [])
        self.assertEqual(self.frames(1, one), [])
        self.assertEqual(self.frames(6, one*2), ["more"])
        self.assertEqual(self.watch.people.stable, 2)
        self.assertEqual(self.frames(5, one), [])
        self.assertEqual(self.frames(10, mean=4, contrast=1), ["cover"])
        self.assertEqual(self.watch.people.stable, 2)
        self.assertEqual(self.frames(9, one*2), [])
        self.assertEqual(self.frames(8, one), ["less"])
        self.assertEqual(self.frames(8), ["less"])
        self.assertEqual(self.watch.people.stable, 0)
        self.assertEqual(self.frames(8, one*3), ["person"])

    def test_low_confidence_person_after_arming_is_unknown_not_departure(self):
        self.frames(6)
        one = [(10, 30, 40, 120)]
        self.assertEqual(self.frames(5, one), ["person"])
        self.assertEqual(self.watch.people.stable, 1)

        def detection_sample(at, *, candidate, available):
            base = scene(at)
            return SimpleNamespace(
                frame=base.frame, picture=base.picture, settings=base.settings,
                measured=base.measured, mean=base.mean, bright=base.bright,
                dark=base.dark, histogram=base.histogram, received=base.received,
                person_candidate=candidate, people_available=available)

        # A low-confidence person candidate with no high-confidence box must
        # not be interpreted as zero people / departure.
        for _ in range(12):
            self.at += 200
            sample = detection_sample(self.at, candidate=True, available=True)
            self.assertEqual(list(self.watch.feed(sample, (), self.at)), [])
        self.assertEqual(self.watch.people.stable, 1)
        # Detector unavailable is also unknown and must not announce departure.
        for _ in range(12):
            self.at += 200
            sample = detection_sample(self.at, candidate=False, available=False)
            self.assertEqual(list(self.watch.feed(sample, (), self.at)), [])
        self.assertEqual(self.watch.people.stable, 1)
        # A genuinely clear view still produces one departure event.
        self.assertEqual(self.frames(8), ["less"])
        self.assertEqual(self.watch.people.stable, 0)

    def test_manual_exposure_keeps_analog_gain_and_waits_for_readback(self):
        settings = dict(DEFAULTS, auto=False, exposure=5000, gain=3072)
        sample = replace(scene(100, 205, 35), settings=settings,
                         measured={"exposure": 10000, "gain": 66665})
        self.assertEqual(fixed_settings(sample), settings)
        self.assertEqual(fixed_settings(sample, .7), dict(settings, exposure=3500))
        guard = HighlightGuard()
        for _ in range(4):
            self.assertIsNone(guard.next_settings(sample))
        self.assertEqual(guard.steps, 0)

    def test_exposure_is_bounded_and_rejects_flashes(self):
        guard = HighlightGuard()
        bright = scene(100, 205, 35)
        self.assertTrue(highlights(bright))
        self.assertIsNone(guard.next_settings(bright))
        self.assertIsNone(guard.next_settings(scene(200)))
        self.assertIsNone(guard.next_settings(bright))
        self.assertIsNone(guard.next_settings(bright))
        adjusted = guard.next_settings(bright)
        self.assertEqual(adjusted["exposure"], 3600)
        self.assertFalse(adjusted["auto"])
        for _ in range(20):
            guard.next_settings(bright)
        self.assertEqual(guard.steps, 3)
        guard.reset(False)
        for _ in range(6):
            self.assertIsNone(guard.next_settings(bright))
        self.assertEqual(fixed_settings(bright, .001)["exposure"], 100)
        self.assertEqual(fixed_settings(bright, 100)["exposure"], 30000)

    @unittest.skipUnless(find_spec("PIL"), "optional Pillow")
    def test_lit_blurred_cover_suppresses_light_event(self):
        from PIL import Image
        texture = Image.new("L", (128, 96))
        smooth = Image.new("L", (128, 96))
        texture.putdata([100 + 80 * ((x//6) % 2) for _ in range(96) for x in range(128)])
        smooth.putdata([55 + x//2 for _ in range(96) for x in range(128)])
        events = []
        for i in range(12):
            photo = texture if i < 6 else smooth
            sample = replace(scene(i*200, 140 if i < 6 else 87), picture=photo,
                             histogram=photo.histogram())
            events.extend(self.watch.feed(sample, (), i*200))
        self.assertEqual(events, ["cover"])

    @unittest.skipUnless(find_spec("cv2"), "optional OpenCV")
    def test_yolox_counts_people_removes_duplicates_and_padding(self):
        import numpy as np

        output = np.zeros((1, 3549, 85), dtype=np.float32)
        for cell in (52*10+10, 52*10+11, 52*10+36, 52*46+8, 52*25+25):
            output[0, cell, :6] = (0, 0, np.log(6), np.log(10), .9, .8)
        output[0, 52*25+25, 6] = .95
        boxes = YoloX.decode(output, 640, 480)
        self.assertEqual(len(boxes), 2)
        self.assertEqual(boxes[0], (86, 62, 74, 123))
        with self.assertRaises(ValueError):
            YoloX.decode(output[:, :200], 640, 480)

    @unittest.skipUnless(find_spec("cv2") and find_spec("PIL") and WEIGHTS.is_file(),
                         "optional local YOLOX weights")
    def test_yolox_real_weights_synthetic_input(self):
        from PIL import Image
        self.assertEqual(YoloX(WEIGHTS).detect(Image.new("RGB", (640, 480))), ())

    def test_history_survives_restart_and_new_capture_is_bound(self):
        self.frames(6)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.db"
            old = scene(2000, 145)
            store = History(path)
            store.add(self.watch, old, [(1, 2, 3, 4)], ("person", "up"))
            store.review(2, "已查看")
            store.db.close()
            store = History(path)
            try:
                self.assertEqual(len(store.recent()), 2)
                self.assertEqual(store.get(2)["people"], 1)
                self.assertEqual(store.get(2)["review"], "已查看")
                fresh = scene(2500).frame
                for frame in [old.frame, replace(fresh, source_id="other"),
                              replace(fresh, evidence_id=old.frame.evidence_id),
                              replace(fresh, task_id=old.frame.task_id),
                              replace(fresh, observed_at_ms=2200), replace(fresh, observed_at_ms=2300),
                              replace(fresh, observed_at_ms=2600)]:
                    with self.assertRaises(ValueError):
                        store.compare(2, frame, 2300, 2550)
                self.assertIsNone(store.get(2)["new_jpeg"])
                store.compare(2, fresh, 2300, 2550)
                store.annotate(2, "无法确定")
                self.assertEqual(store.get(2)["review"], "待查看")
                self.assertEqual(store.get(2)["new_evidence"], fresh.evidence_id)
                with self.assertRaises(ValueError):
                    store.compare(2, scene(3000).frame, 2900, 3000)
                store.delete(2)
                self.assertIsNone(store.get(2))
                self.assertIsNotNone(store.get(1))
            finally:
                store.db.close()

    @unittest.skipUnless(find_spec("cv2") and find_spec("PIL"), "optional watch dependencies")
    def test_local_detector_blank_image(self):
        from PIL import Image
        self.assertEqual(People().detect(Image.new("RGB", (640, 480))), ())


class ModelTests(unittest.TestCase):
    def test_scene_is_not_lamp_or_free_text(self):
        transport = Mock()
        model = MiniCPM(model_id="offline", transport=transport)
        def reply(target="scene", state="dark", name="offline", reason="stop"):
            text = json.dumps({"target": target, "state": state})
            transport.return_value = {"model": name, "choices": [
                {"finish_reason": reason, "message": {"content": text}}]}
            return model.describe_scene(b"synthetic")
        for state, suggestion in (("bright", "光源"), ("dark", "照明"), ("blocked", "镜头"),
                                  ("uncertain", "待核实")):
            self.assertIn(suggestion, GUIDANCE[reply(state=state)])
        self.assertEqual(reply(), "整体昏暗")
        self.assertEqual(reply(state="uncertain"), "无法确定")
        for spec in (dict(target="desk-lamp"), dict(state="on"), dict(name="other"),
                     dict(reason="length"), dict(state=["dark"])):
            with self.assertRaises(ValueError):
                reply(**spec)

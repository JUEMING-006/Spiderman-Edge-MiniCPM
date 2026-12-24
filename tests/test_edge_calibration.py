"""No real camera, model, private configuration or notification transport."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from board.edge.camera_watch import camera_only
from board.edge.service import Monitor


class PendingCalibrationTests(TestCase):
    def setUp(self):
        self.camera = Mock()
        self.camera.exposure.return_value = 10000
        self.texts, self.menus = [], []
        self.m = Monitor("fixture", lambda: nullcontext(self.camera), Mock(), self.texts.append,
                         photo=Mock(), live_factory=Mock(), menu=self.menus.append,
                         detectors=SimpleNamespace(people=object(), errors=[]))
        self.addCleanup(self.m.close)
        self.m.toggle_photos()
        self.m.toggle_video()
        self.at = 10000
        self.m.command("开启值守", self.at)

    def frames(self, n, people=0, mean=115, contrast=18, hazards=(), possible=False,
               available=True, delay=0):
        for _ in range(n):
            self.at += 250
            hist = [0]*256
            hist[mean - contrast] += 1
            hist[mean + contrast] += 1
            frame = SimpleNamespace(observed_at_ms=self.at, source_id="fixture",
                                    evidence_id="frame"+str(self.at), task_id="job"+str(self.at))
            self.m.read.return_value = SimpleNamespace(
                frame=frame, boxes=[None]*people, hazards=hazards, picture=None,
                histogram=hist, mean=mean, bright=50*sum(hist[230:]), dark=50*sum(hist[:26]),
                person_candidate=possible, people_available=available, jpeg=b"sample",
                clear=not (people or possible) and available)
            self.m.step(lambda: self.at+delay)

    def test_read_latency_counts_toward_watch_frame_age(self):
        self.frames(1)
        self.at += 250
        before = self.at
        def delayed_read(cam, source):
            self.at += 2100
            frame = self.m.read.return_value
            frame.frame = SimpleNamespace(source_id="fixture", observed_at_ms=before - 10,
                                          task_id="late", evidence_id="late")
            return frame
        self.m.read.side_effect = delayed_read
        self.m.step(lambda: self.at)
        self.assertIsNone(self.m.watch)
        self.assertIn("取景中断", self.texts[-1])

    def test_occupied_for_a_minute_then_recover_and_detect_light(self):
        self.frames(240, people=2)
        self.assertIsNone(self.m.watch.reference)
        self.assertEqual(self.m.watch.people.stable, 2)
        self.assertEqual(self.m.count, 2)
        self.assertEqual(sum("疑似有人" in t for t in self.texts), 1)
        self.assertEqual(len(self.menus), 1)
        self.assertIn("环境待校准", self.menus[0].summary)
        self.assertNotIn("已设防", self.menus[0].summary)
        self.assertIn("关闭值守", self.menus[0].actions)
        for cmd in ("拍照", "查看现场"):
            self.assertNotIn(cmd, self.menus[0].actions)
            self.m.command(cmd, self.at)
        self.frames(6, people=1)
        self.assertIn("人数减少", self.m.recent)
        self.frames(6, people=2)
        self.assertIn("人数增加", self.m.recent)
        self.frames(10)
        self.assertIsNone(self.m.watch.reference)
        self.frames(1)
        self.assertEqual(self.m.watch.reference, (115, 0, 18))
        self.assertIn("已设防", self.menus[-1].summary)
        self.assertIn("拍照", self.menus[-1].actions)
        self.assertIn("查看现场", self.menus[-1].actions)
        self.assertIsNone(self.m.request)
        self.m.live_factory.assert_not_called()
        self.m.photo.assert_not_called()
        self.frames(4, mean=165)
        self.assertIn("光线变亮", self.m.recent)

    def test_weak_or_missing_person_detection_cannot_supply_baseline(self):
        self.frames(5)
        self.frames(1, possible=True)
        self.frames(5)
        self.assertIsNone(self.m.watch.reference)
        self.frames(125, available=False)
        self.assertIsNone(self.m.watch.reference)
        self.assertIn("人员检测不可用", self.m.status())
        self.assertIsNone(self.m.count)
        self.frames(6)
        self.assertTrue(self.m.watch.reference)

    def test_cover_never_counts_as_departure_and_hazards_do_not_seed_reference(self):
        self.frames(6, people=1)
        self.frames(140, mean=3, contrast=1)
        self.assertIn("疑似遮挡", self.m.status())
        self.assertEqual(self.m.watch.people.stable, 1)
        self.assertIsNone(self.m.count)
        self.assertFalse(any("人数减少" in x for x in self.texts))
        self.camera.exposure.assert_not_called()
        self.frames(9, hazards=("smoke", "fire"))
        self.assertEqual(sum("疑似火焰" in t and "疑似烟雾" in t for t in self.texts), 1)
        self.assertIsNone(self.m.watch.reference)
        self.frames(6)
        self.assertTrue(self.m.watch.reference)

    def test_persistent_overexposure_is_bounded_and_never_changes_armed_view(self):
        self.frames(180, mean=235, contrast=15)
        writes = [c.args for c in self.camera.exposure.call_args_list if c.args]
        self.assertEqual(writes, [(6000,)] * 4)
        self.assertIn("亮度 235", self.m.status())
        self.assertIn("过亮", self.m.status())
        self.assertIsNone(self.m.watch.reference)
        self.assertEqual(len(self.menus), 1)
        self.frames(6)
        self.assertTrue(self.m.watch.reference)
        self.camera.exposure.reset_mock()
        self.frames(10, mean=235, contrast=15)
        self.camera.exposure.assert_not_called()

    def test_highlight_clipped_half_white_frame_adjusts_even_with_hazard(self):
        # Half pure white / half black: mean is only ~127.5, but 50% of pixels
        # are clipped. The old mean-only rule would not adjust at all.
        for _ in range(30):
            self.at += 250
            hist = [0] * 256
            hist[0] = 50
            hist[255] = 50
            frame = SimpleNamespace(observed_at_ms=self.at, source_id="fixture",
                                    evidence_id="clip"+str(self.at),
                                    task_id="clip"+str(self.at))
            self.m.read.return_value = SimpleNamespace(
                frame=frame, boxes=[], hazards=("fire",), picture=None,
                histogram=hist, mean=127.5, bright=50, dark=50,
                person_candidate=False, people_available=True, jpeg=b"sample",
                clear=True)
            self.m.step(lambda: self.at)
        writes = [c.args for c in self.camera.exposure.call_args_list if c.args]
        self.assertTrue(writes, "highlight clipping must trigger exposure adjustment")
        self.assertEqual(writes[0], (6000,))

    def test_exposure_error_keeps_monitoring_and_shows_reason(self):
        self.camera.exposure.side_effect = OSError()
        self.frames(12, mean=20, contrast=15)
        self.assertIn("曝光调节失败", self.m.status())
        self.frames(6)
        self.assertTrue(self.m.watch.reference)

    def test_flicker_pending_only_once_and_does_not_report_full_arm(self):
        for _ in range(80):
            self.frames(1, mean=90)
            self.frames(1, mean=140)
        self.assertEqual(len(self.menus), 1)
        self.assertIn("波动", self.menus[-1].summary)
        self.assertNotIn("已设防", self.menus[-1].summary)
        self.assertIsNone(self.m.watch.reference)
        self.m.command("关闭值守", self.at)
        self.assertIsNone(self.m.watch)

    def test_stale_frame_still_disarms_and_next_arm_starts_clean(self):
        self.frames(6, people=1)
        self.frames(1, people=1, delay=2000)
        self.assertIsNone(self.m.watch)
        self.assertIn("取景中断", self.m.status())
        self.m.command("设防", self.at+2100)
        self.assertFalse(self.m.pending_notice)
        self.assertEqual(self.m.watch.people.stable, 0)
        self.assertIsNone(self.m.watch.reference)


class CameraOnlyExposureTests(TestCase):
    def test_camera_only_does_not_write_total_gain_back_as_analog_gain(self):
        api = Mock()
        cam = api.Camera.return_value
        cam.exposure.return_value = 4800
        # Real MaixCAM2 getter returns total gain (analog * digital); writing
        # this back as analog gain overexposes the image catastrophically.
        cam.gain.return_value = 66665
        with camera_only(api):
            pass
        cam.exposure.assert_called_with(4800)
        cam.gain.assert_not_called()
        cam.skip_frames.assert_any_call(12)
        cam.close.assert_called_once()

from contextlib import contextmanager
from io import BytesIO
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from board.edge.service import Monitor


class CameraQualityContractTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("PIL"), "Pillow needed for board sample")
    def test_color_masks_match_original_integer_rules_and_percentiles(self):
        from PIL import Image
        import random
        from board.edge.camera_watch import _fire_color_stats

        def reference(image):
            data = image.convert("RGB").resize((160, 120)).tobytes()
            warm = core = 0
            levels = []
            for r, g, b in zip(data[::3], data[1::3], data[2::3]):
                w = r >= 180 and g >= 80 and r >= g+30 and r >= b+50
                c = r >= 230 and g >= 160 and b <= 200
                warm += w
                core += c
                if w or c:
                    levels.append((r+2*g+b)//4)
            levels.sort()
            t = len(levels)//10
            return warm/19200, core/19200, levels[-t-1]-levels[t] if levels else 0

        rng = random.Random(62)
        boundary = [(r, g, b) for r in (179, 180, 229, 230, 255)
                    for g in (79, 80, 159, 160, r-30, r-29)
                    for b in (r-50, r-49, 200, 201, 255)]
        mixed = Image.new("RGB", (160, 120))
        mixed.putdata((boundary * 128))
        cases = [mixed, mixed.convert("L"), Image.new("RGB", mixed.size)]
        for size in ((160, 120), (640, 360), (160, 120), (160, 120)):
            cases.append(Image.frombytes("RGB", size, rng.randbytes(3*size[0]*size[1])))
        for image in cases:
            self.assertEqual(_fire_color_stats(image), reference(image))

    def test_profiles_cover_balanced_watch_live_and_photo_quality(self):
        from board.edge.camera_quality import LIVE_PROFILES, PHOTO, WATCH

        self.assertEqual((WATCH.width, WATCH.height), (1280, 720))
        self.assertFalse(WATCH.auto_exposure)
        self.assertEqual(
            {key: (profile.width, profile.height)
             for key, profile in LIVE_PROFILES.items()},
            {"sd": (640, 480), "hd": (1280, 720), "fhd": (1920, 1080)},
        )
        self.assertEqual((PHOTO.width, PHOTO.height), (1920, 1080))
        self.assertGreaterEqual(PHOTO.jpeg_quality, 90)
        self.assertTrue(all(profile.auto_exposure for profile in LIVE_PROFILES.values()))

    def test_auto_profile_uses_sensor_auto_exposure_without_writing_gain(self):
        from board.edge.camera_quality import LIVE_HD
        from board.edge.camera_watch import camera_only

        api = Mock()
        cam = api.Camera.return_value
        with camera_only(api, LIVE_HD):
            pass

        api.Camera.assert_called_once_with(1280, 720)
        cam.exp_mode.assert_called_once_with(api.AeMode.Auto)
        cam.awb_mode.assert_called_once_with(api.AwbMode.Auto)
        cam.exposure.assert_not_called()
        cam.gain.assert_not_called()
        cam.close.assert_called_once()

    def test_1080p_uses_yuv_format_while_hd_keeps_default_rgb(self):
        from board.edge.camera_quality import LIVE_FHD, LIVE_HD, PHOTO
        from board.edge.camera_watch import camera_only

        sentinel = object()
        api = Mock()
        with camera_only(api, LIVE_FHD, sentinel):
            pass
        api.Camera.assert_called_once_with(1920, 1080, format=sentinel)

        api = Mock()
        with camera_only(api, LIVE_HD, sentinel):
            pass
        api.Camera.assert_called_once_with(1280, 720)

        api = Mock()
        with camera_only(api, PHOTO, sentinel):
            pass
        api.Camera.assert_called_once_with(1920, 1080, format=sentinel)

    @unittest.skipUnless(find_spec("cv2") and find_spec("numpy"),
                         "OpenCV and NumPy needed for YUV conversion")
    def test_yvu420sp_converts_to_rgb_for_detection(self):
        import cv2
        import numpy as np

        from board.edge.camera_watch import _yvu420sp_to_rgb

        width, height = 64, 36
        rgb = np.zeros((height, width, 3), dtype=np.uint8)
        rgb[:, :] = (235, 120, 20)
        planar = cv2.cvtColor(rgb, cv2.COLOR_RGB2YUV_I420).reshape(-1)
        y = planar[:width * height]
        u = planar[width * height:width * height * 5 // 4]
        v = planar[width * height * 5 // 4:]
        vu = np.empty(u.size * 2, dtype=np.uint8)
        vu[0::2] = v
        vu[1::2] = u
        data = y.tobytes() + vu.tobytes()
        frame = SimpleNamespace(
            width=lambda: width, height=lambda: height,
            format=lambda: "Format.FMT_YVU420SP",
            to_bytes=lambda copy=True: data,
        )

        result = _yvu420sp_to_rgb(frame)
        self.assertEqual(result.shape, (height, width, 3))
        self.assertLess(np.abs(result[height // 2, width // 2].astype(int) - rgb[0, 0]).max(), 8)

    @unittest.skipUnless(find_spec("PIL"), "Pillow needed for board sample")
    def test_detection_uses_downsampled_frame_while_jpeg_keeps_live_resolution(self):
        from PIL import Image

        from board.edge.camera_quality import LIVE_HD
        from board.edge.camera_watch import read_sample

        encoded = BytesIO()
        Image.new("RGB", (1280, 720), (72, 81, 93)).save(encoded, "JPEG", quality=84)
        cam = Mock()
        raw = cam.read.return_value
        small = raw.resize.return_value
        raw.to_jpeg.return_value.to_bytes.return_value = encoded.getvalue()
        detector = Mock()
        detector.people = object()
        detector.world = object()
        detector.last = {}
        detector.person_candidate = False
        detector.detect.return_value = ((), set(), True)

        result = read_sample(cam, "cam1", detector, LIVE_HD)

        self.assertTrue({"detect_ms","encode_ms","stats_ms","color_ms"} <= result.timings.keys())
        self.assertGreaterEqual(result.timings["stats_ms"], result.timings["color_ms"])
        raw.resize.assert_called_once_with(640, 360)
        detector.detect.assert_called_once_with(small)
        raw.to_jpeg.assert_called_once_with(84)
        self.assertEqual(result.jpeg, encoded.getvalue())
        self.assertEqual((result.width, result.height), (1280, 720))
        self.assertEqual(result.quality, "hd")

    @unittest.skipUnless(find_spec("PIL"), "Pillow needed for board sample")
    def test_1080p_detection_uses_rgb_conversion_and_keeps_full_jpeg(self):
        from PIL import Image

        from board.edge.camera_quality import LIVE_FHD
        from board.edge.camera_watch import read_sample

        encoded = BytesIO()
        Image.new("RGB", (1920, 1080), (72, 81, 93)).save(encoded, "JPEG", quality=84)
        cam = Mock()
        raw = cam.read.return_value
        small = raw.resize.return_value
        raw.to_jpeg.return_value.to_bytes.return_value = encoded.getvalue()
        rgb = object()
        detector = Mock()
        detector.people = object()
        detector.world = object()
        detector.last = {}
        detector.person_candidate = False
        detector.detect.return_value = ((), set(), True)

        with patch("board.edge.camera_watch._is_yvu420sp", return_value=True), \
                patch("board.edge.camera_watch._converted_rgb_frame", return_value=rgb):
            result = read_sample(cam, "cam1", detector, LIVE_FHD)

        raw.resize.assert_called_once_with(640, 360)
        detector.detect.assert_called_once_with(rgb)
        raw.to_jpeg.assert_called_once_with(84)
        self.assertEqual(result.jpeg, encoded.getvalue())
        self.assertEqual((result.width, result.height), (1920, 1080))


class ProfileSwitchTests(unittest.TestCase):
    def test_failed_release_blocks_reopen_and_marks_fault(self):
        from board.edge.camera_quality import LIVE_HD, LIVE_FHD
        opened = []

        @contextmanager
        def session_for(profile):
            opened.append(profile.key)
            yield object()
            raise OSError("close failed")

        monitor = Monitor("cam1", None, None, lambda _: None, session_for=session_for)
        self.addCleanup(monitor.close)
        monitor._open_camera(LIVE_HD)
        with self.assertRaises(OSError):
            monitor._open_camera(LIVE_FHD)
        self.assertTrue(monitor.fault)
        # A failed release cannot prove the old camera is closed. Keep its
        # owner and camera references so a later close can retry safely.
        self.assertIsNotNone(monitor.owner)
        self.assertIsNotNone(monitor.cam)
        self.assertIsNone(monitor._open_camera(LIVE_FHD))
        self.assertEqual(opened, ["hd"])

    def test_monitor_releases_old_camera_before_reopening_with_another_profile(self):
        from board.edge.camera_quality import LIVE_HD, PHOTO

        events = []
        reads = []

        @contextmanager
        def session_for(profile):
            events.append(("open", profile.key))
            try:
                yield SimpleNamespace(profile=profile.key)
            finally:
                events.append(("close", profile.key))

        def read_for(camera, source, profile):
            reads.append((camera.profile, source, profile.key))
            return SimpleNamespace(jpeg=b"jpeg")

        monitor = Monitor("cam1", None, None, lambda _: None,
                          session_for=session_for, read_for=read_for)
        self.addCleanup(monitor.close)

        self.assertEqual(monitor._open_camera(LIVE_HD).profile, "hd")
        monitor._read_camera(LIVE_HD)
        self.assertEqual(monitor._open_camera(PHOTO).profile, "photo")
        monitor._read_camera(PHOTO)

        self.assertEqual(events, [
            ("open", "hd"),
            ("close", "hd"),
            ("open", "photo"),
        ])
        self.assertEqual(reads, [
            ("hd", "cam1", "hd"),
            ("photo", "cam1", "photo"),
        ])

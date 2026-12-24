"""Camera tuning is a separate, local preview path. No device or credentials."""
from io import BytesIO, StringIO
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from board.pineacam import preview as board
from spiderman.device_adapter import preview as pv


EXAMPLE = json.loads(Path("examples/pineacam/preview-v1.json").read_text("utf8"))


def lines(*items):
    return BytesIO(b"".join(json.dumps(d).encode() + b"\n" for d in items))


def setup_camera(cam):
    cam.read.return_value.to_jpeg.return_value.to_bytes.return_value = b"\xff\xd8\xfftest\xff\xd9"
    cam.exposure.return_value = 9970
    cam.gain.return_value = 2048
    cam.luma.return_value = 6
    return cam


class SSHFailureTests(unittest.TestCase):
    def test_diagnostic_is_specific_without_forwarding_raw_output(self):
        for raw, expected in (
            (b"ssh: connect to host private-address port 22: Connection timed out", "USB"),
            (b"ssh: connect to host private-address port 22: Connection refused", "拒绝"),
            (b"Host key verification failed.", "身份校验"),
            (b"root@private-address: Permission denied (publickey,password).", "登录"),
            (b"python3: can't open file 'spiderman-pineacam/preview.py'", "预览脚本"),
        ):
            problems = []
            stream = BytesIO(b"unknown device log\n" + raw + b"\n" + b"X"*12000)
            pv._read_errors(stream, problems)
            self.assertTrue(stream.closed)
            self.assertEqual(len(problems), 1)
            self.assertIn(expected, problems[0])
            self.assertNotIn("private-address", problems[0])


class BoardSessionTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.cam = setup_camera(self.api.Camera.return_value)
        self.out = StringIO()

    def run_preview(self, *items):
        board.serve(lines(*items), self.out, self.api, "camera-test")

    def test_bad_request_before_camera_open(self):
        for changed in ({"width": 800}, {"auto": 1}, {"luma": True}, {"warmup": 0},
                        {"exposure": 1}, {"gain": -1}, {"remote": True}):
            with self.assertRaises(ValueError):
                self.run_preview(dict(EXAMPLE, settings=pv.DEFAULTS | changed))
        for change in ({"version": "2"}, {"task_id": "short"}, {"extra": True}):
            with self.assertRaises(ValueError):
                self.run_preview(EXAMPLE | change)
        self.api.Camera.assert_not_called()

    def test_live_reconfiguration_and_release(self):
        self.assertEqual(pv.DEFAULTS, EXAMPLE["settings"])
        manual = dict(pv.DEFAULTS, auto=False, awb=False, gain=3000, luma=5)
        self.run_preview(EXAMPLE, dict(EXAMPLE, settings=manual), EXAMPLE)
        self.api.Camera.assert_called_once_with(640, 480)
        self.cam.gain.assert_any_call(3000)
        self.cam.exposure.assert_any_call(5000)
        self.cam.exp_mode.assert_called_once_with(self.api.AeMode.Auto)
        self.cam.awb_mode.assert_any_call(self.api.AwbMode.Manual)
        self.cam.awb_mode.assert_any_call(self.api.AwbMode.Auto)
        self.cam.close.assert_called_once()
        packets = [json.loads(s) for s in self.out.getvalue().splitlines()]
        self.assertEqual(len({p["frame"]["evidence_id"] for p in packets}), 3)

    def test_must_release_before_switching_resolution(self):
        self.cam.is_closed.return_value = False
        with self.assertRaises(OSError):
            self.run_preview(EXAMPLE, dict(EXAMPLE, settings=dict(pv.DEFAULTS, width=1280)))
        self.api.Camera.assert_called_once()
        self.cam.close.assert_called_once()

    def test_timeout_and_broken_pipe_close(self):
        self.cam.read.return_value = None
        with self.assertRaises(TimeoutError):
            self.run_preview(EXAMPLE)
        self.cam.close.assert_called_once()
        self.cam.read.return_value = Mock()
        setup_camera(self.cam)
        self.out = Mock()
        self.out.write.side_effect = BrokenPipeError
        with self.assertRaises(BrokenPipeError):
            self.run_preview(EXAMPLE)
        self.assertEqual(self.cam.close.call_count, 2)

    def test_example_response_uses_frame_v1(self):
        self.run_preview(EXAMPLE)
        packet = json.loads(self.out.getvalue())
        self.assertEqual(packet["version"], "preview-v1")
        frame = pv.PineaCAM("camera-test", lambda _: json.dumps(packet["frame"]).encode())
        self.assertEqual(frame.capture(EXAMPLE["task_id"]).jpeg, b"\xff\xd8\xfftest\xff\xd9")


@unittest.skipUnless(importlib.util.find_spec("PIL"), "optional camera dependencies")
class HostTests(unittest.TestCase):
    def picture(self, value=240):
        from PIL import Image
        with BytesIO() as jpg:
            Image.new("RGB", (640, 480), (value,)*3).save(jpg, format="JPEG")
            return jpg.getvalue()

    def sample(self, value=240, **changes):
        api = Mock()
        cam = setup_camera(api.Camera.return_value)
        cam.read.return_value.to_jpeg.return_value.to_bytes.return_value = self.picture(value)
        out = StringIO()
        board.serve(lines(EXAMPLE), out, api, "camera-test")
        raw = out.getvalue().encode()
        args = dict(task=EXAMPLE["task_id"], source="camera-test", settings=pv.DEFAULTS)
        return pv.decode(raw, **(args | changes))

    def test_producer_to_host_and_local_snapshot(self):
        sample = self.sample()
        self.assertEqual(sample.bright, 100)
        self.assertEqual(sample.dark, 0)
        self.assertLess(pv.suggest(sample)["exposure"], sample.measured["exposure"])
        self.assertFalse(pv.suggest(sample)["auto"])
        dark = self.sample(0)
        self.assertGreater(pv.suggest(dark)["exposure"], dark.measured["exposure"])
        self.assertEqual(pv.suggest(self.sample(125)), pv.DEFAULTS)
        with tempfile.TemporaryDirectory() as td:
            path = pv.save_sample(sample, Path(td))
            self.assertEqual(path.read_bytes(), sample.frame.jpeg)
            data = json.loads(path.with_suffix(".json").read_text("utf8"))
            self.assertEqual(data["mode"], "preview-only")
            self.assertEqual(data["measured"]["gain"], 2048)
            with self.assertRaises(FileExistsError):
                pv.save_sample(sample, Path(td))

    def test_wrong_task_camera_size_or_broken_response(self):
        for override in (dict(source="other"), dict(task="a"*32),
                         dict(settings=dict(pv.DEFAULTS, width=1280))):
            with self.assertRaises(ValueError):
                self.sample(**override)
        with self.assertRaises(ValueError):
            pv.decode(b'{"version":"x","version":"preview-v1"}', "a"*32, "camera-test", pv.DEFAULTS)
        with self.assertRaises(OSError):
            pv.read_frame(Mock(stdout=BytesIO()), "camera-test", pv.DEFAULTS)

    def test_window_saves_only_a_new_frame_and_no_preview_on_start(self):
        try:
            import tkinter as tk
            from PIL import ImageTk
            root = tk.Tk()
        except (ImportError, RuntimeError):
            self.skipTest("Tk unavailable")
        except tk.TclError:
            self.skipTest("no Tk display")
        from spiderman.app.camera_debug import Viewfinder
        self.addCleanup(root.destroy)
        root.withdraw()
        with tempfile.TemporaryDirectory() as td, patch.object(pv, "LOCAL", Path(td)), \
                patch.object(pv, "SETTINGS", Path(td)/"prefs.json"), patch.object(pv, "start") as start:
            view = Viewfinder(root)
            start.assert_not_called()
            view.present(1, self.sample())
            view.shoot()
            view.present(view.pending-1, self.sample())
            self.assertFalse(list(Path(td).rglob("*.jpg")))
            view.present(view.pending+1, self.sample())
            self.assertEqual(len(list(Path(td).rglob("*.jpg"))), 1)
            view.save()
            self.assertEqual(json.loads(pv.SETTINGS.read_text()), pv.DEFAULTS)
            view.clear()
            self.assertIsNone(view.current)
            self.assertEqual(view.snap["state"], "disabled")

"""Offline GUI integration. All camera and network boundaries are replaced."""
from io import BytesIO
from dataclasses import replace
import json
import time
import unittest
from unittest.mock import Mock, patch

from spiderman.app.watch import History, Watch
from spiderman.device_adapter import preview as pv
from spiderman.device_adapter.pineacam import Frame


class WatchWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
            from PIL import Image, ImageTk
        except ImportError:
            self.skipTest("optional desktop components missing")
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        root.withdraw()
        self.addCleanup(root.destroy)
        from spiderman.app import watch_window as ui
        self.ui = ui
        self.history = History(":memory:")
        self.addCleanup(self.history.db.close)
        self.detector = Mock()
        self.detector.name = "synthetic"
        self.detector.detect.return_value = ()
        self.start = self.enterContext(patch.object(pv, "start"))
        self.model = self.enterContext(patch.object(ui.MiniCPM, "from_map"))
        self.confirm = self.enterContext(patch.object(ui.messagebox, "askyesno", return_value=False))
        self.clock = self.enterContext(patch.object(ui, "now_ms", return_value=10000))
        self.enterContext(patch("threading.Thread.start"))
        self.window = ui.Window(root, self.history, self.detector)
        self.im = Image.new("RGB", (640, 480), "#778899")
        data = BytesIO()
        self.im.save(data, "JPEG")
        self.photo = data.getvalue()

    def sample(self, at, mean=100):
        hist = [0] * 256
        hist[mean-30] = hist[mean+30] = 100
        frame = Frame("task"+str(at), "fake", "id"+str(at), at, self.photo)
        return pv.Sample(frame, self.im, self.window.session.settings, {"exposure": 4000, "gain": 2400},
                         mean, 0, 0, hist, time.monotonic())

    def trigger(self, person=False):
        w = self.window
        self.assertIsNone(w.session)
        w.connect.invoke()
        w.present(0, self.sample(10000))
        self.assertIsNone(w.watch)
        w.arm.invoke()
        for i in range(10):
            at = 10200+i*200
            self.clock.return_value = at
            if person and i >= 6:
                self.detector.detect.return_value = [(25, 40, 300, 380)]
            w.present(i, self.sample(at, 100 if i < 6 else 150))
        self.assertIsInstance(w.watch, Watch)
        self.assertEqual(w.row["kind"], "up")
        self.assertEqual(len(self.history.recent()), 2 if person else 1)
        w.ask()
        self.confirm.assert_not_called()
        self.model.assert_not_called()
        self.start.assert_not_called()

    def test_view_uses_preview_and_ends_on_arming_or_stop(self):
        w = self.window
        self.assertEqual(w.view_button["state"], "disabled")
        w.connect.invoke()
        w.present(0, self.sample(10000))
        w.view_button.invoke()
        view = w.viewer
        updated = self.sample(10000)
        w.present(1, updated)
        self.assertEqual(view.latest, (updated.received, self.photo))
        w.arm.invoke()
        self.assertTrue(view.closed.is_set())
        self.assertIsNone(view.latest)
        self.assertEqual(w.view_button["state"], "disabled")
        w.arm.invoke()
        w.present(2, self.sample(10000))
        w.view_button.invoke()
        view = w.viewer
        w.stop()
        self.assertTrue(view.closed.is_set())
        self.assertIsNone(view.latest)
        self.assertIsNone(w.viewer)

    def test_connection_failure_visible_on_canvas_and_retry_clears_it(self):
        w = self.window
        def messages():
            return " ".join(w.live.itemcget(i, "text") for i in w.live.find_all())
        w.connect.invoke()
        self.assertIn("正在连接", messages())
        w.session.problem = "无法连接开发板。请检查 USB。"
        w.session.done.set()
        w.tick()
        self.assertIn("USB", messages())
        self.assertEqual(w.connect["text"], "重试预览")
        self.assertEqual(w.arm["state"], "disabled")
        w.connect.invoke()
        self.assertIn("正在连接", messages())
        self.assertNotIn("USB", messages())

    def test_preview_arm_review_wait_for_new_frame_then_disconnect(self):
        self.trigger()
        w = self.window
        self.clock.return_value = 12100
        w.compare.invoke()
        requested = w.pending[1]
        self.clock.return_value = 12300
        w.present(requested-1, self.sample(12050))
        w.present(requested+1, self.sample(12090))
        self.assertIsNone(w.row["new_jpeg"])
        w.present(requested+2, self.sample(12200))
        self.assertEqual(w.row["new_at"], 12200)
        w.buttons[1].invoke()
        self.assertEqual(w.row["review"], "已查看")
        w.session.last = Mock(received=time.monotonic()-3)
        w.tick()
        self.assertTrue(w.session.stop.is_set())
        self.assertIsNone(w.sample)
        self.assertIsNone(w.watch)
        w.session.done.set()
        w.tick()
        self.assertFalse(w.released)
        w.ask()
        self.confirm.assert_not_called()

    def test_exposure_buttons_and_no_changes_after_arming(self):
        w = self.window
        w.connect.invoke()
        w.present(0, self.sample(10000))
        w.tuning[0].invoke()
        self.assertEqual(w.session.settings["exposure"], 2800)
        self.assertFalse(w.session.settings["auto"])
        self.assertEqual(w.arm["state"], "disabled")
        w.present(1, replace(self.sample(10000), measured={"exposure": 2800, "gain": 2400}))
        self.assertIn("调前 4000", w.readout["text"])
        self.assertIn("实测 2800", w.readout["text"])
        w.arm.invoke()
        self.assertTrue(all(b["state"] == "disabled" for b in w.tuning))
        for i in range(12):
            at = 10200+i*200
            self.clock.return_value = at
            w.present(i, self.sample(at, 100 if i < 6 else 210))
        self.assertIn("高亮偏多", w.readout["text"])
        self.assertEqual(w.session.settings["exposure"], 2800)
        w.arm.invoke()
        self.assertEqual(w.session.settings["exposure"], 2800)

    def test_import_camera_exposure_preserves_geometry_and_invalid_is_ignored(self):
        w = self.window
        w.connect.invoke()
        w.present(0, self.sample(10000))
        with patch.object(pv, "SETTINGS") as settings:
            settings.read_text.return_value = "{}"
            w.tuning[3].invoke()
            self.assertEqual(w.session.settings, pv.DEFAULTS)
            settings.read_text.return_value = json.dumps(
                dict(pv.DEFAULTS, width=1280, exposure=3600, gain=1200, luma=5, auto=False))
            w.tuning[3].invoke()
            self.assertEqual(w.session.settings,
                             dict(pv.DEFAULTS, exposure=3600, gain=1200, luma=5, auto=False))
            self.assertFalse(w.guard.automatic)
            w.present(1, replace(self.sample(10000), settings=pv.DEFAULTS))
            self.assertIsNone(w.sample)

    def test_automatic_correction_stops_at_baseline(self):
        w = self.window
        w.connect.invoke()
        for i in range(3):
            w.present(i, self.sample(10000, 205))
        self.assertEqual(w.session.settings["exposure"], 2400)
        self.assertIsNone(w.sample)
        w.present(4, replace(self.sample(10000), measured={"exposure": 2400, "gain": 2400}))
        w.arm.invoke()
        for i in range(14):
            at = 10200+i*200
            self.clock.return_value = at
            w.present(i, self.sample(at, 100 if i < 6 else 205))
        self.assertEqual(w.guard.steps, 1)
        self.assertEqual(w.row["kind"], "up")

    def test_departure_is_private_even_at_zero(self):
        self.trigger(person=True)
        w = self.window
        for i in range(16):
            at = 12300+i*200
            self.clock.return_value = at
            self.detector.detect.return_value = [(10, 30, 70, 180), (160, 20, 80, 180)] if i < 7 else []
            w.present(i, self.sample(at, 150))
        self.assertEqual(w.row["kind"], "less")
        self.assertIn("2→0", w.row["detail"])
        self.assertEqual(w.row["people"], 0)
        w.stop()
        w.session.done.set()
        w.tick()
        w.ask()
        self.confirm.assert_not_called()

    def test_person_blocks_upload_even_on_simultaneous_light_event(self):
        self.trigger(person=True)
        w = self.window
        w.stop()
        w.session.done.set()
        w.tick()
        self.assertTrue(w.released)
        for event in self.history.recent():
            w.refresh(event["id"])
            self.assertEqual(w.analyze["state"], "disabled")
            w.ask()
        self.confirm.assert_not_called()
        self.model.assert_not_called()

    def test_new_photo_waits_for_requested_frame_and_local_authorization(self):
        self.trigger()
        w = self.window
        db = self.history.db
        with db:
            db.execute("""INSERT INTO watch_photo VALUES
                (1,'req','owner',1,'获取新图',12000,42000,'waiting',NULL,NULL)""")
        self.clock.return_value = 12300
        w.present(0, self.sample(12100))
        w.present(w.photo_job[1]-1, self.sample(12200))
        self.assertIsNone(w.photo_dialog)
        w.present(w.photo_job[1]+1, self.sample(12300))
        self.assertIsNone(db.execute("SELECT jpeg FROM watch_photo").fetchone()[0])
        buttons = [b for b in w.photo_dialog.winfo_children() if b.winfo_class() == "Button"]
        buttons[-1].invoke()
        self.assertEqual(tuple(db.execute("SELECT taken,jpeg FROM watch_photo").fetchone()),
                         (12300, self.photo))
        w.stop()
        self.assertIsNone(db.execute("SELECT 1 FROM watch_photo").fetchone())

    def test_existing_dark_cover_shows_context_without_reanalysis_or_record_change(self):
        self.trigger()
        w = self.window
        key = w.selected
        with self.history.db:
            self.history.db.execute("UPDATE events SET kind='cover' WHERE id=?", (key,))
        old = "fixture  0.31s   /   整体昏暗，核对照明后复拍"
        self.history.annotate(key, old, "整体昏暗")
        w.refresh(key)
        self.assertIn("0.31s   /   整体昏暗，先检查镜头是否被挡，再核对照明并复拍", w.opinion["text"])
        self.assertEqual(self.history.get(key)["opinion"], old)
        self.assertEqual(self.history.get(key)["review"], "待查看")
        self.model.assert_not_called()

    def test_decline_offline_and_approved_advice_keeps_pending(self):
        self.trigger()
        w = self.window
        w.stop()
        w.session.done.set()
        w.tick()
        w.ask()
        self.confirm.assert_called_once()
        self.model.assert_not_called()
        self.confirm.return_value = True
        for finding, action in (("疑似遮挡", "检查镜头"), ("有明显高亮区域", "检查光源"),
                                ("整体昏暗", "核对照明"), ("无法确定", "仍待核实")):
            self.model.return_value.describe_scene.return_value = finding
            with patch.object(self.ui.threading, "Thread") as thread:
                w.ask()
                thread.call_args.kwargs["target"]()
                w.tick()
            self.model.return_value.describe_scene.assert_called_once_with(self.photo)
            self.model.return_value.describe_scene.reset_mock()
            self.assertIn(action, w.row["opinion"])
            self.assertIn(self.ui.MODEL, w.row["opinion"])
            self.assertRegex(w.row["opinion"], r"\d+\.\d{2}s")
            self.assertEqual(w.row["finding"], finding)
            self.assertEqual(w.row["review"], "待查看")
        self.assertEqual(self.confirm.call_count, 5)
        self.model.return_value.describe_scene.side_effect = TimeoutError
        with patch.object(self.ui.threading, "Thread") as thread:
            w.ask()
            thread.call_args.kwargs["target"]()
            w.tick()
        self.assertIn("待核实", w.row["opinion"])
        self.assertIsNone(w.row["finding"])
        self.assertEqual(w.row["review"], "待查看")

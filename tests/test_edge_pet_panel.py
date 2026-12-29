"""Offline tests for the lightweight native-size pet interface."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

try:
    from PIL import Image
except ImportError:
    raise unittest.SkipTest("Pet rendering requires Pillow")

from board.edge.auto_policy import AutoPolicy
from board.edge.permissions import Policy
from board.edge.pet_panel import (
    ANIMATION_DEGRADED_INTERVAL,
    ANIMATION_INTERVAL,
    ANIMATION_RESUME_DELAY,
    PetPanel,
)
from board.edge.startup_panel import StartupPanel
from board.edge.ui_preferences import UiPreferences


class FakeImage:
    class Format:
        FMT_RGB888 = 1

    @staticmethod
    def from_bytes(width, height, _format, data, copy=False):
        assert copy
        return width, height, bytes(data)


class FakeScreen:
    def __init__(self, width=640, height=480):
        self._width, self._height = width, height
        self.frames = []

    def width(self):
        return self._width

    def height(self):
        return self._height

    def show(self, frame):
        self.frames.append(frame)


class FakeLink:
    def __init__(self, online=True):
        self.online = online
        self.phase = "正在连接"
        self.failed = False
        self.last_send = ""

    def connected(self):
        return self.online


class FakeMonitor:
    def __init__(self, policy=None, *, wake_enabled=True, wake_state="idle"):
        self.access = SimpleNamespace(policy=policy or Policy())
        self.auto_policy = AutoPolicy()
        self.wake_access = SimpleNamespace(enabled=wake_enabled)
        self.wake_state = wake_state
        self.watch = None
        self.live = None
        self.request = None
        self.fault = None
        self.problem = ""
        self.count = 0
        self._private = False
        self._wake_resource_fault = False
        self.saved = []
        self.saved_auto = []
        self.saved_wake = []
        self.asked = 0
        self.unlocked = 0

    @property
    def private(self):
        return self._private

    def wake_view(self):
        return {"enabled": self.wake_access.enabled, "state": self.wake_state,
                "code": self.wake_state}

    def ask_local(self):
        self.asked += 1

    def local_privacy(self):
        self.unlocked += 1
        self._private = False

    def save_policy(self, policy):
        self.saved.append(policy)
        self.access.policy = policy

    def save_auto_policy(self, policy):
        self.saved_auto.append(policy)
        self.auto_policy = policy

    def save_wake_access(self, enabled):
        self.saved_wake.append(enabled)
        self.wake_access.enabled = enabled
        return True


class PetPanelTests(unittest.TestCase):
    def panel(self, *, width=640, height=480, asset_dir=None,
              animation_enabled=True, save_animation=None):
        screen = FakeScreen(width, height)
        panel = PetPanel(screen, FakeImage, asset_dir=asset_dir,
                         animation_enabled=animation_enabled,
                         save_animation=save_animation)
        return panel, screen

    def test_home_tap_uses_native_logical_coordinates(self):
        panel, _screen = self.panel(width=1280, height=960)
        monitor = FakeMonitor()
        panel.show(FakeLink(), monitor, now=10.0)
        panel.touch(monitor, (640, 780, True), 10.1)
        self.assertEqual(monitor.asked, 0)
        panel.touch(monitor, (640, 780, False), 10.2)
        self.assertEqual(monitor.asked, 1)

    def test_fault_mode_uses_only_known_short_labels(self):
        panel, _ = self.panel()
        link = FakeLink()
        monitor = FakeMonitor()
        monitor.fault = True
        cases = {
            "相机释放异常，请到现场检查": "相机释放异常",
            "语音资源释放异常，请到现场检查": "语音资源异常",
            "运行占用标记已变化，请现场核查": "运行占用异常",
            "未分类内部故障详情": "设备资源异常",
        }
        for problem, expected in cases.items():
            monitor.problem = problem
            self.assertEqual(panel._status(link, monitor)["mode"], expected)

    def test_pet_requires_uninterrupted_tap_and_online_release(self):
        panel, _ = self.panel()
        m, link = FakeMonitor(), FakeLink()
        panel.show(link, m, 1)
        panel.touch(m, (310, 232, True), 2)
        panel.touch(m, (605, 228, True), 2.1)
        panel.touch(m, (0, 0, False), 2.2)
        panel.touch(m, (310, 232, True), 3)
        link.online = False
        panel.touch(m, (0, 0, False), 3.1)
        self.assertEqual(m.asked, 0)
        link.online = True
        panel.touch(m, (310, 232, True), 4)
        panel.touch(m, (0, 0, False), 4.1)
        self.assertEqual(m.asked, 1)

    def test_web_and_recording_preempt_settings_then_idle_waits(self):
        panel, screen = self.panel()
        m, link = FakeMonitor(), FakeLink()
        panel.show(link, m, 1)
        panel.tap(m, "settings")
        m._web_view = True
        panel.show(link, m, 2)
        self.assertIsNone(panel.draft)
        self.assertEqual(panel.hit(m, 365, 400), "end")
        m._web_view = False
        m._recording_resources_active = lambda: True
        panel.show(link, m, 3)
        self.assertIsNone(panel.hit(m, 300, 200))
        self.assertEqual(panel.hit(m, 365, 400), "end")
        m._recording_resources_active = lambda: False
        panel.show(link, m, 4)
        n = len(screen.frames)
        panel.show(link, m, 4 + ANIMATION_RESUME_DELAY - 0.1)
        self.assertEqual(len(screen.frames), n)
        panel.show(link, m, 4 + ANIMATION_RESUME_DELAY + 0.1)
        self.assertEqual(len(screen.frames), n + 1)

    def test_live_and_watch_keep_separate_touch_targets(self):
        panel, _ = self.panel()
        m = FakeMonitor()
        m.watch = SimpleNamespace(reference=True)
        m.live = SimpleNamespace(purpose="video", flags="VPS",
                                 grant=SimpleNamespace(active=lambda: True))
        panel.show(FakeLink(), m, 1)
        self.assertEqual([panel.hit(m, x, 400) for x in (195, 365, 535)],
                         ["disarm", "end", "talk"])
        m._recording_resources_active = lambda: True
        self.assertNotIn("talk", [z[0] for z in panel._snapshot(m)["actions"]])

    def test_idle_animation_is_throttled_and_stops_during_watch(self):
        panel, screen = self.panel()
        monitor = FakeMonitor()
        link = FakeLink()
        panel.show(link, monitor, now=10.0)
        self.assertEqual(len(screen.frames), 1)
        panel.show(link, monitor, now=10.0 + ANIMATION_INTERVAL / 2)
        self.assertEqual(len(screen.frames), 1)
        panel.show(link, monitor, now=10.0 + ANIMATION_INTERVAL + 0.01)
        self.assertEqual(len(screen.frames), 2)
        monitor.watch = SimpleNamespace(reference=True)
        panel.show(link, monitor, now=11.0)
        self.assertEqual(len(screen.frames), 3)
        panel.show(link, monitor, now=12.0)
        self.assertEqual(len(screen.frames), 3)

    def test_degraded_animation_keeps_slow_updates(self):
        panel, screen = self.panel()
        monitor, link = FakeMonitor(), FakeLink()
        panel._animation_degraded = True
        panel.show(link, monitor, now=10.0)
        count = len(screen.frames)
        panel.show(link, monitor, now=10.0 + ANIMATION_INTERVAL + 0.01)
        self.assertEqual(len(screen.frames), count)
        panel.show(link, monitor, now=10.0 + ANIMATION_DEGRADED_INTERVAL + 0.01)
        self.assertEqual(len(screen.frames), count + 1)

    def test_settings_save_and_cancel_keep_original_authorization(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_remote")
        panel.tap(monitor, "回图")
        panel.tap(monitor, "连线")
        panel.tap(monitor, "save")
        self.assertEqual(monitor.saved[-1].allowed, ("回图", "连线"))
        self.assertIsNone(panel.draft)

        original = monitor.access.policy
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_remote")
        panel.tap(monitor, "回图")
        panel.tap(monitor, "cancel")
        self.assertEqual(monitor.access.policy, original)
        self.assertEqual(len(monitor.saved), 1)

    def test_site_reply_requires_phone_to_site_grant(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_voice")
        panel.tap(monitor, "现场回话")
        self.assertNotIn("现场回话", panel.draft)
        panel.tap(monitor, "喊话")
        panel.tap(monitor, "现场回话")
        self.assertIn("现场回话", panel.draft)
        self.assertIn("喊话", panel.draft)

    def test_wake_and_standard_auto_policy_are_explicit_drafts(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor(wake_enabled=False, wake_state="disabled")
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_wake")
        panel.tap(monitor, "小巡唤醒")
        self.assertTrue(panel.wake)
        self.assertFalse(monitor.wake_access.enabled)
        panel.tap(monitor, "save")
        self.assertEqual(monitor.saved_wake, [True])
        self.assertEqual(monitor.saved, [])

        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_preset")
        self.assertIsNone(panel.hit(monitor, 478, 445))
        panel.touch(monitor, (166, 218, True), 1)
        panel.touch(monitor, (166, 218, False), 1.1)
        self.assertEqual(panel.hit(monitor, 478, 445), "save")
        self.assertFalse(monitor.saved_auto)
        panel.tap(monitor, "save")
        self.assertEqual(len(monitor.saved_auto), 1)
        self.assertTrue(monitor.saved_auto[0].capture)
        self.assertTrue(monitor.saved_auto[0].map)
        self.assertFalse(monitor.saved_auto[0].voice)

    def test_animation_preference_is_only_applied_after_save(self):
        saved = []
        panel, _screen = self.panel(save_animation=lambda value: saved.append(value) or True)
        monitor = FakeMonitor()
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_wake")
        panel.tap(monitor, "动态效果")
        self.assertFalse(panel.animation_draft)
        self.assertTrue(panel.animation_enabled)
        self.assertEqual(saved, [])
        panel.tap(monitor, "save")
        self.assertFalse(panel.animation_enabled)
        self.assertEqual(saved, [False])
        self.assertEqual(monitor.saved + monitor.saved_auto + monitor.saved_wake, [])

    def test_failed_animation_preference_save_keeps_editing(self):
        panel, _screen = self.panel(save_animation=lambda _value: False)
        monitor = FakeMonitor()
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_wake")
        panel.tap(monitor, "动态效果")
        panel.tap(monitor, "save")
        self.assertTrue(panel.animation_enabled)
        self.assertFalse(panel.animation_draft)
        self.assertIsNotNone(panel.draft)
        self.assertTrue(panel._animation_error)

    def test_slow_animation_degrades_before_stopping(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        link = FakeLink()
        with patch("board.edge.pet_panel.time.monotonic", side_effect=(0.0, 0.2, 0.3, 0.5)):
            panel.show(link, monitor, now=10.0)
            panel.show(link, monitor, now=11.0)
        self.assertTrue(panel._animation_degraded)
        self.assertFalse(panel._animation_suspended)

    def test_hard_slow_animation_frames_fall_back_to_static(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        link = FakeLink()
        with patch("board.edge.pet_panel.time.monotonic", side_effect=(0.0, 0.6, 0.7, 1.3)):
            panel.show(link, monitor, now=10.0)
            panel.show(link, monitor, now=11.0)
        self.assertTrue(panel._animation_suspended)

    def test_saving_enabled_animation_retries_after_suspension(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        panel._animation_suspended = True
        panel.tap(monitor, "settings")
        panel.tap(monitor, "cat_wake")
        panel.tap(monitor, "save")
        self.assertFalse(panel._animation_suspended)

    def test_settings_reuses_canvas_between_redraws(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        link = FakeLink()
        panel.tap(monitor, "settings")
        panel.show(link, monitor, now=1.0)
        first = panel._canvas
        panel.tap(monitor, "cat_remote")
        panel.show(link, monitor, now=2.0)
        self.assertIs(first, panel._canvas)

    def test_private_mode_requires_two_second_hold(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        monitor._private = True
        self.assertFalse(panel.touch(monitor, (320, 400, True), 10.0))
        self.assertFalse(panel.touch(monitor, (320, 400, True), 11.9))
        self.assertFalse(panel.touch(monitor, (320, 400, True), 12.01))
        self.assertEqual(monitor.unlocked, 1)

    def test_jpeg_loads_once_and_bad_asset_falls_back(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            Image.new("RGB", (640, 480), "#102030").save(root / "pet_bg.jpg", "JPEG")
            panel, screen = self.panel(asset_dir=root)
            self.assertEqual(panel._background.size, (640, 480))
            panel.show(FakeLink(), FakeMonitor(), now=1.0)
            self.assertEqual(len(screen.frames), 1)
            (root / "pet_bg.jpg").write_bytes(b"broken")
            fallback, _screen = self.panel(asset_dir=root)
            self.assertEqual(fallback._background.size, (640, 480))

    def test_official_voice_tap_is_preferred_even_while_watch_is_active(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        monitor.watch = SimpleNamespace(reference=True, gates={})
        monitor.pet_voice_view = lambda: {
            "configured": True,
            "available": True,
            "state": "idle",
            "can_toggle": True,
            "notice_code": "",
            "notice": "",
        }
        toggle = Mock(return_value=True)
        monitor.pet_voice_toggle = toggle
        panel.show(FakeLink(), monitor, now=1.0)
        self.assertEqual(panel.hit(monitor, 320, 220), "ask")
        self.assertIsNone(panel.hit(monitor, 325, 122))
        self.assertIsNone(panel.hit(monitor, 125, 220))
        panel.touch(monitor, (320, 220, True), 1.1)
        panel.touch(monitor, (320, 220, False), 1.2)
        self.assertEqual(monitor.asked, 0)
        self.assertTrue(toggle.called)

    def test_busy_voice_button_stays_visible_but_cannot_start_when_blocked(self):
        panel, _ = self.panel()
        monitor = FakeMonitor()
        monitor.watch = SimpleNamespace(reference=True, gates={})
        monitor.pet_voice_view = lambda: {
            "configured": True, "state": "idle", "can_toggle": False,
        }
        draw_label = Mock(wraps=panel._label)
        panel._label = draw_label
        panel.show(FakeLink(), monitor, now=1.0)
        self.assertIn("对话暂不可用", [call.args[2] for call in draw_label.call_args_list])
        self.assertIsNone(panel.hit(monitor, 320, 220))

    def test_configured_but_unavailable_official_voice_never_falls_back(self):
        panel, _screen = self.panel()
        monitor = FakeMonitor()
        monitor.pet_voice_view = lambda: {
            "configured": True,
            "available": False,
            "state": "unavailable",
            "can_toggle": False,
            "notice_code": "resource_busy",
            "notice": "当前正在使用麦克风或扬声器",
        }
        monitor.pet_voice_toggle = lambda: False
        panel.show(FakeLink(), monitor, now=1.0)
        self.assertFalse(panel._snapshot(monitor)["ask"])
        panel.touch(monitor, (320, 220, True), 1.1)
        panel.touch(monitor, (320, 220, False), 1.2)
        self.assertEqual(monitor.asked, 0)

    def test_official_voice_state_stops_idle_animation_and_updates_label(self):
        panel, screen = self.panel()
        monitor = FakeMonitor()
        state = {"value": "active"}
        monitor.pet_voice_view = lambda: {
            "configured": True,
            "available": True,
            "state": state["value"],
            "can_toggle": True,
            "notice_code": "",
            "notice": "",
        }
        monitor.pet_voice_toggle = lambda: True
        panel.show(FakeLink(), monitor, now=1.0)
        count = len(screen.frames)
        panel.show(FakeLink(), monitor, now=2.0)
        self.assertEqual(count, len(screen.frames))
        state["value"] = "stopping"
        panel.show(FakeLink(), monitor, now=3.0)
        self.assertEqual(count + 1, len(screen.frames))


class StartupPanelTests(unittest.TestCase):
    def test_privacy_latches_through_release(self):
        panel = StartupPanel(FakeScreen(), FakeImage)
        for pressed in (True, False):
            touch = SimpleNamespace(read=lambda: (62, 394, pressed))
            self.assertFalse(panel.poll_exit(touch, 1))
        self.assertTrue(panel.privacy)

    def test_phase_is_cached_and_top_hold_requests_exit(self):
        screen = FakeScreen()
        panel = StartupPanel(screen, FakeImage)
        panel.show("正在准备")
        panel.show("正在准备")
        self.assertEqual(len(screen.frames), 1)
        touch = SimpleNamespace(read=lambda: (320, 20, True))
        self.assertFalse(panel.poll_exit(touch, 10.0))
        self.assertTrue(panel.poll_exit(touch, 11.01))


class UiPreferencesTests(unittest.TestCase):
    def test_missing_defaults_static_and_saved_choice_persists(self):
        with TemporaryDirectory() as folder:
            prefs = UiPreferences(folder)
            self.assertFalse(prefs.animation)
            self.assertTrue(prefs.save(True))
            self.assertTrue(UiPreferences(folder).animation)
            self.assertTrue(prefs.save(False))
            self.assertFalse(UiPreferences(folder).animation)

    def test_corrupt_preference_fails_toward_static(self):
        with TemporaryDirectory() as folder:
            Path(folder, "ui.json").write_text("{", encoding="utf8")
            prefs = UiPreferences(folder)
            self.assertFalse(prefs.animation)
            self.assertIn("静态", prefs.error)


if __name__ == "__main__":
    unittest.main()

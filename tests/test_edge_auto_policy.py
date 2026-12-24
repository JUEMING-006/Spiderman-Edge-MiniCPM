"""Offline tests for the one-round automatic inspection policy and panel page."""
from dataclasses import FrozenInstanceError
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from board.edge.auto_policy import AutoPolicy
from board.edge.permissions import Policy


GRANTS = ("capture", "feishu", "map", "recapture", "recapture_map", "voice",
          "safe_recapture")
PAUSES = ("feishu_paused", "map_paused", "recapture_paused", "voice_paused")
FIELDS = GRANTS + PAUSES
PAUSE_PAIRS = (
    ("feishu_paused", "feishu"),
    ("map_paused", "map"),
    ("recapture_paused", "recapture"),
    ("voice_paused", "voice"),
)


class AutoPolicyTests(unittest.TestCase):
    def test_defaults_are_all_false_and_effective_properties_are_closed(self):
        policy = AutoPolicy()
        for name in FIELDS:
            with self.subTest(name=name):
                self.assertIs(getattr(policy, name), False)
        for name in ("capture_enabled", "feishu_enabled", "map_enabled",
                     "recapture_enabled", "recapture_map_enabled", "voice_enabled",
                     "safe_recapture_enabled",
                     "outgoing_granted", "any_granted"):
            with self.subTest(name=name):
                self.assertIs(getattr(policy, name), False)

    def test_policy_is_immutable_and_reset_returns_a_fresh_default(self):
        policy = AutoPolicy(capture=True, voice=True)
        with self.assertRaises(FrozenInstanceError):
            policy.capture = False
        fresh = policy.reset()
        self.assertIsNot(fresh, policy)
        self.assertEqual(fresh, AutoPolicy())
        self.assertIsNot(AutoPolicy().reset(), AutoPolicy())
        self.assertEqual(policy, AutoPolicy(capture=True, voice=True))

    def test_validation_is_strict_for_every_boolean_field(self):
        for name in FIELDS:
            for bad in (1, 0, "yes", "false", None, [], object()):
                with self.subTest(name=name, bad=bad), self.assertRaises(ValueError):
                    AutoPolicy(**{name: bad})
        all_granted_and_paused = AutoPolicy(**{name: True for name in FIELDS})
        self.assertTrue(all_granted_and_paused.capture)
        self.assertTrue(all_granted_and_paused.voice_paused)

    def test_pause_bits_require_their_underlying_grant(self):
        for paused, granted in PAUSE_PAIRS:
            with self.subTest(paused=paused):
                with self.assertRaises(ValueError):
                    AutoPolicy(**{paused: True})
                with self.assertRaises(ValueError):
                    AutoPolicy(**{paused: True, granted: False})
                valid = AutoPolicy(**{paused: True, granted: True})
                self.assertIs(getattr(valid, paused), True)
                self.assertIs(getattr(valid, granted), True)

    def test_capture_feishu_map_and_recapture_effective_flags(self):
        capture_cases = (
            (dict(), False),
            (dict(capture=True), True),
            (dict(capture=True, voice=True, voice_paused=True), True),
        )
        for kwargs, expected in capture_cases:
            with self.subTest(capture=kwargs):
                self.assertIs(AutoPolicy(**kwargs).capture_enabled, expected)

        feishu_cases = (
            (dict(feishu=True), False),
            (dict(capture=True), False),
            (dict(capture=True, feishu=True), True),
            (dict(capture=True, feishu=True, feishu_paused=True), False),
            (dict(capture=False, feishu=True, feishu_paused=True), False),
        )
        for kwargs, expected in feishu_cases:
            with self.subTest(feishu=kwargs):
                self.assertIs(AutoPolicy(**kwargs).feishu_enabled, expected)

        map_cases = (
            (dict(map=True), False),
            (dict(capture=True), False),
            (dict(capture=True, map=True), True),
            (dict(capture=True, map=True, map_paused=True), False),
            (dict(map=True, map_paused=True), False),
        )
        for kwargs, expected in map_cases:
            with self.subTest(map=kwargs):
                self.assertIs(AutoPolicy(**kwargs).map_enabled, expected)

        recapture_cases = (
            (dict(recapture=True), False),
            (dict(capture=True, recapture=True), True),
            (dict(capture=True, recapture=True, recapture_paused=True), False),
            (dict(recapture=True, recapture_paused=True), False),
        )
        for kwargs, expected in recapture_cases:
            with self.subTest(recapture=kwargs):
                self.assertIs(AutoPolicy(**kwargs).recapture_enabled, expected)

    def test_recapture_map_needs_capture_recapture_map_grant_and_unpaused_map(self):
        enabled = dict(capture=True, map=True, recapture=True, recapture_map=True)
        self.assertIs(AutoPolicy(**enabled).recapture_map_enabled, True)
        self.assertIs(AutoPolicy(**enabled, feishu=True, feishu_paused=True,
                                 voice=True, voice_paused=True).recapture_map_enabled, True)
        denied = (
            dict(enabled, capture=False),
            dict(enabled, map=False),
            dict(enabled, recapture=False),
            dict(enabled, recapture_map=False),
            dict(enabled, map_paused=True),
            dict(enabled, recapture_paused=True),
        )
        for kwargs in denied:
            with self.subTest(kwargs=kwargs):
                self.assertIs(AutoPolicy(**kwargs).recapture_map_enabled, False)
        only_recapture_map = AutoPolicy(capture=True, recapture=True, recapture_map=True)
        self.assertIs(only_recapture_map.recapture_enabled, True)
        self.assertIs(only_recapture_map.recapture_map_enabled, False)
        full = AutoPolicy(**enabled)
        paused = full.remote_outgoing(True)
        self.assertIs(paused.recapture_map_enabled, False)
        self.assertIs(paused.remote_outgoing(False).recapture_map_enabled, True)

    def test_voice_is_independent_of_capture_and_can_be_paused(self):
        self.assertIs(AutoPolicy(voice=True).voice_enabled, True)
        self.assertIs(AutoPolicy(capture=True).voice_enabled, False)
        self.assertIs(AutoPolicy(voice=True, voice_paused=True).voice_enabled, False)
        self.assertIs(AutoPolicy(voice_paused=True, voice=True).voice, True)
        self.assertIs(AutoPolicy(voice=True, voice_paused=True).outgoing_granted, False)

    def test_safe_recapture_needs_capture_map_and_no_outgoing_pause(self):
        self.assertFalse(AutoPolicy(safe_recapture=True).safe_recapture_enabled)
        self.assertFalse(AutoPolicy(capture=True, safe_recapture=True).safe_recapture_enabled)
        self.assertTrue(AutoPolicy(capture=True, map=True,
                                   safe_recapture=True).safe_recapture_enabled)
        paused = AutoPolicy(capture=True, map=True, map_paused=True,
                            safe_recapture=True)
        self.assertFalse(paused.safe_recapture_enabled)
        self.assertFalse(paused.remote_outgoing(True).safe_recapture_enabled)
        self.assertTrue(paused.remote_outgoing(False).safe_recapture_enabled)

    def test_outgoing_and_any_granted_look_only_at_base_grants(self):
        cases = (
            (dict(), False, False),
            (dict(capture=True), False, True),
            (dict(feishu=True), True, True),
            (dict(feishu=True, feishu_paused=True), True, True),
            (dict(map=True), True, True),
            (dict(map=True, map_paused=True), True, True),
            (dict(recapture=True), True, True),
            (dict(recapture=True, recapture_paused=True), True, True),
            (dict(recapture_map=True), False, True),
            (dict(voice=True), False, True),
            (dict(voice=True, voice_paused=True), False, True),
            (dict(capture=True, feishu=True, map=True, recapture=True),
             True, True),
        )
        for kwargs, outgoing, any_grant in cases:
            policy = AutoPolicy(**kwargs)
            with self.subTest(kwargs=kwargs):
                self.assertIs(policy.outgoing_granted, outgoing)
                self.assertIs(policy.any_granted, any_grant)

    def test_local_keeps_unspecified_fields_and_returns_a_new_policy(self):
        base = AutoPolicy(
            capture=True, feishu=True, map=True, recapture=True,
            recapture_map=True, voice=True, feishu_paused=True,
            map_paused=True, recapture_paused=True, voice_paused=True,
        )
        same = base.local()
        self.assertEqual(same, base)
        self.assertIsNot(same, base)

        feishu_off = base.local(feishu=False)
        self.assertEqual(
            (feishu_off.feishu, feishu_off.feishu_paused), (False, False))
        self.assertEqual(feishu_off.map, base.map)
        self.assertEqual(feishu_off.map_paused, True)
        self.assertEqual(feishu_off.recapture_paused, True)
        self.assertEqual(feishu_off.voice_paused, True)

        map_off = base.local(map=False)
        self.assertEqual((map_off.map, map_off.map_paused), (False, False))
        self.assertEqual(map_off.recapture_map, True)
        self.assertEqual(map_off.recapture_paused, True)
        self.assertIs(map_off.recapture_map_enabled, False)

        recapture_off = base.local(recapture=False)
        self.assertEqual(
            (recapture_off.recapture, recapture_off.recapture_paused), (False, False))
        self.assertEqual(recapture_off.recapture_map, True)
        self.assertIs(recapture_off.recapture_map_enabled, False)

        voice_off = base.local(voice=False)
        self.assertEqual((voice_off.voice, voice_off.voice_paused), (False, False))
        self.assertEqual(voice_off.feishu_paused, True)

        capture_off = base.local(capture=False)
        self.assertIs(capture_off.capture, False)
        self.assertIs(capture_off.capture_enabled, False)
        self.assertIs(capture_off.feishu_enabled, False)
        self.assertIs(capture_off.map_enabled, False)
        self.assertIs(capture_off.recapture_enabled, False)
        self.assertIs(capture_off.recapture_map_enabled, False)
        self.assertEqual(capture_off.feishu_paused, True)
        self.assertEqual(capture_off.map_paused, True)
        self.assertEqual(capture_off.recapture_paused, True)
        # The original immutable policy is untouched by every local edit.
        self.assertTrue(base.feishu and base.map and base.recapture and base.voice)
        self.assertTrue(base.feishu_paused and base.map_paused
                        and base.recapture_paused and base.voice_paused)

        all_primary_off = base.local(feishu=False, map=False, recapture=False, voice=False)
        for paused, _ in PAUSE_PAIRS:
            self.assertIs(getattr(all_primary_off, paused), False)
        self.assertTrue(all_primary_off.capture)
        self.assertTrue(all_primary_off.recapture_map)
        self.assertIs(all_primary_off.outgoing_granted, False)

    def test_local_rejects_non_bool_and_cannot_set_pauses(self):
        for name in GRANTS:
            for bad in (1, 0, "yes", [], object()):
                with self.subTest(name=name, bad=bad), self.assertRaises(ValueError):
                    AutoPolicy().local(**{name: bad})
        base = AutoPolicy(capture=True, feishu=True)
        with self.assertRaises(TypeError):
            base.local(feishu_paused=False)
        self.assertTrue(base.local(feishu=None).feishu)
        cleared = base.local(feishu=False)
        self.assertFalse(cleared.feishu_paused)
        with self.assertRaises(ValueError):
            AutoPolicy(feishu=True, feishu_paused=True).local(feishu=0)

    def test_local_disable_clears_pause_and_reenable_does_not_restore_it(self):
        for paused, granted in PAUSE_PAIRS:
            with self.subTest(granted=granted):
                base = AutoPolicy(**{granted: True, paused: True})
                off = base.local(**{granted: False})
                self.assertIs(getattr(off, paused), False)
                on = off.local(**{granted: True})
                self.assertIs(getattr(on, granted), True)
                self.assertIs(getattr(on, paused), False)

    def test_remote_outgoing_denied_when_no_outgoing_grant_exists(self):
        denied = (
            AutoPolicy(),
            AutoPolicy(capture=True),
            AutoPolicy(voice=True),
            AutoPolicy(voice=True, voice_paused=True),
            AutoPolicy(recapture_map=True),
            AutoPolicy(capture=True, recapture_map=True),
            AutoPolicy(capture=True, voice=True),
        )
        for policy in denied:
            with self.subTest(policy=policy):
                self.assertIs(policy.outgoing_granted, False)
                for pause in (True, False):
                    with self.assertRaises(PermissionError):
                        policy.remote_outgoing(pause)

    def test_remote_outgoing_pauses_and_resumes_only_existing_grants(self):
        cases = (
            (dict(capture=True, feishu=True),
             dict(feishu_paused=True, map_paused=False, recapture_paused=False)),
            (dict(capture=True, map=True),
             dict(feishu_paused=False, map_paused=True, recapture_paused=False)),
            (dict(capture=True, recapture=True),
             dict(feishu_paused=False, map_paused=False, recapture_paused=True)),
            (dict(capture=True, feishu=True, recapture=True),
             dict(feishu_paused=True, map_paused=False, recapture_paused=True)),
            (dict(feishu=True, map=True),
             dict(feishu_paused=True, map_paused=True, recapture_paused=False)),
        )
        for kwargs, expected_pauses in cases:
            with self.subTest(kwargs=kwargs):
                base = AutoPolicy(**kwargs)
                paused = base.remote_outgoing(True)
                self.assertIsNot(paused, base)
                for name, expected in expected_pauses.items():
                    self.assertIs(getattr(paused, name), expected)
                    self.assertIs(getattr(base, name), False)
                for name in GRANTS:
                    self.assertEqual(getattr(paused, name), getattr(base, name))
                self.assertEqual(paused.remote_outgoing(True), paused)
                for prop in ("feishu_enabled", "map_enabled",
                             "recapture_enabled", "recapture_map_enabled"):
                    self.assertIs(getattr(paused, prop), False)
                self.assertEqual(paused.remote_outgoing(False), base)
                for name in PAUSES:
                    self.assertIs(getattr(base.remote_outgoing(False), name), False)

    def test_remote_outgoing_never_widens_and_leaves_voice_pause_alone(self):
        base = AutoPolicy(capture=True, feishu=True, map=True, recapture=True,
                          recapture_map=True, voice=True)
        for pause in (True, False):
            result = base.remote_outgoing(pause)
            for name in GRANTS:
                self.assertEqual(getattr(result, name), getattr(base, name))
            self.assertIs(result.voice_paused, False)
            if not pause:
                self.assertEqual(result, base)
        paused = base.remote_outgoing(True)
        self.assertIs(paused.feishu_paused, True)
        self.assertIs(paused.map_paused, True)
        self.assertIs(paused.recapture_paused, True)
        self.assertIs(paused.voice_enabled, True)
        self.assertIs(paused.recapture_map_enabled, False)
        resumed = paused.remote_outgoing(False)
        self.assertEqual(resumed, base)
        self.assertTrue(resumed.recapture_map_enabled)

        voice_paused = AutoPolicy(voice=True, voice_paused=True, feishu=True, map=True)
        after_pause = voice_paused.remote_outgoing(True)
        self.assertIs(after_pause.voice_paused, True)
        self.assertIs(after_pause.voice_enabled, False)
        after_resume = after_pause.remote_outgoing(False)
        self.assertIs(after_resume.voice_paused, True)
        self.assertIs(after_resume.feishu_paused, False)
        self.assertIs(after_resume.map_paused, False)
        self.assertIs(after_resume.feishu, True)
        self.assertIs(after_resume.map, True)
        self.assertEqual(after_resume, voice_paused)
        self.assertIs(after_resume.remote_voice(False).voice_enabled, True)
        self.assertIs(voice_paused.voice_enabled, False)

        narrow = AutoPolicy(capture=True, feishu=True)
        self.assertEqual(narrow.remote_outgoing(False), narrow)

    def test_remote_outgoing_rejects_non_bool_pause(self):
        for bad in (1, 0, "yes", None, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                AutoPolicy(feishu=True).remote_outgoing(bad)

    def test_remote_voice_requires_voice_grant_and_only_changes_voice_pause(self):
        denied = (
            AutoPolicy(),
            AutoPolicy(capture=True),
            AutoPolicy(feishu=True),
            AutoPolicy(capture=True, map=True, recapture=True, recapture_map=True),
            AutoPolicy(recapture_map=True),
        )
        for policy in denied:
            with self.subTest(policy=policy):
                for pause in (True, False):
                    with self.assertRaises(PermissionError):
                        policy.remote_voice(pause)

        granted = AutoPolicy(voice=True)
        paused = granted.remote_voice(True)
        self.assertIs(paused.voice, True)
        self.assertIs(paused.voice_paused, True)
        self.assertIs(paused.voice_enabled, False)
        self.assertIs(granted.voice_paused, False)
        self.assertIs(granted.voice_enabled, True)
        self.assertEqual(paused.remote_voice(True), paused)
        self.assertEqual(paused.remote_voice(False), granted)
        self.assertEqual(granted.remote_voice(False), granted)
        for name in GRANTS:
            self.assertEqual(getattr(paused, name), getattr(granted, name))

        mixed = AutoPolicy(capture=True, feishu=True, map=True, recapture=True,
                           voice=True, feishu_paused=True, map_paused=True,
                           recapture_paused=True)
        mixed_paused = mixed.remote_voice(True)
        self.assertIs(mixed_paused.voice_paused, True)
        self.assertIs(mixed_paused.feishu_paused, True)
        self.assertIs(mixed_paused.map_paused, True)
        self.assertIs(mixed_paused.recapture_paused, True)
        for name in GRANTS:
            self.assertEqual(getattr(mixed_paused, name), getattr(mixed, name))
        mixed_resumed = mixed_paused.remote_voice(False)
        self.assertIs(mixed_resumed.voice_paused, False)
        self.assertIs(mixed_resumed.voice_enabled, True)
        self.assertEqual(mixed_resumed.feishu_paused, True)
        self.assertEqual(mixed_resumed.map_paused, True)
        self.assertEqual(mixed_resumed.recapture_paused, True)
        for name in GRANTS:
            self.assertEqual(getattr(mixed_resumed, name), getattr(mixed, name))

    def test_remote_voice_rejects_non_bool_pause(self):
        for bad in (1, 0, "yes", None, []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                AutoPolicy(voice=True).remote_voice(bad)


class FakeMonitor:
    """Only the panel-facing surface; no cameras, display, touch or storage."""
    def __init__(self, policy=None, auto_policy=None):
        self.access = SimpleNamespace(policy=policy if policy is not None else Policy(),
                                      error="")
        self.auto_policy = auto_policy if auto_policy is not None else AutoPolicy()
        self.watch = False
        self.live = None
        self.request = None
        self.private = False
        self.fault = False
        self.problem = ""
        self.detectors = None
        self.count = None
        self.saved_policy = []
        self.saved_auto = []

    def save_policy(self, policy):
        self.saved_policy.append(policy)
        self.access.policy = policy
        return True

    def save_auto_policy(self, policy):
        self.saved_auto.append(policy)
        self.auto_policy = policy
        return True


@unittest.skipUnless(find_spec("PIL"), "board display")
class AutoPanelTests(unittest.TestCase):
    def setUp(self):
        from board.edge import panel as panel_module
        self.module = panel_module
        self.screen = Mock()
        self.screen.width.return_value, self.screen.height.return_value = 480, 320
        self.image = Mock()
        self.panel = panel_module.Panel(self.screen, self.image)
        self.monitor = FakeMonitor()
        self.link = SimpleNamespace(connected=lambda: True, phase="", reason="",
                                    last_send=None, failed=False)

    def tap(self, x, y, monitor=None, panel=None):
        monitor = self.monitor if monitor is None else monitor
        panel = self.panel if panel is None else panel
        panel.touch(monitor, (x, y, True), 10)
        panel.touch(monitor, (x, y, False), 10.2)
        panel.show(self.link, monitor)

    def y_row(self, name):
        mod = self.module
        index = [key for _, key in mod.ROWS].index(name)
        return mod.ROW_TOP + index * mod.ROW_STEP + mod.ROW_HEIGHT // 2

    def y_auto(self, field):
        mod = self.module
        index = [name for _, name in mod.AUTO_ROWS].index(field)
        return (mod.AUTO_ROW_TOP + index * mod.AUTO_ROW_STEP
                + mod.AUTO_ROW_HEIGHT // 2)

    def open_first(self):
        self.tap(50, 250)
        self.assertIsNotNone(self.panel.draft)
        self.assertIs(self.panel.auto_page, False)

    def enter_auto(self):
        mod = self.module
        x = (mod.AUTO_BUTTON[0] + mod.AUTO_BUTTON[2]) // 2
        y = (mod.AUTO_BUTTON[1] + mod.AUTO_BUTTON[3]) // 2
        self.tap(x, y)
        self.assertIs(self.panel.auto_page, True)

    def test_first_page_layout_zones_and_legacy_save_are_preserved(self):
        mod = self.module
        self.monitor.access.policy = Policy(("回图",))
        self.open_first()
        for i, (_, name) in enumerate(mod.ROWS):
            y = mod.ROW_TOP + i * mod.ROW_STEP + mod.ROW_HEIGHT // 2
            self.assertEqual(self.panel.hit(self.monitor, 60, y), name)
        self.assertEqual(self.panel.draft, {"回图"})
        self.assertEqual(self.panel.hit(self.monitor, 404, 28), "auto")
        self.assertEqual(self.panel.hit(self.monitor, 60, 260), "cancel")
        self.assertEqual(self.panel.hit(self.monitor, 300, 260), "save")

        self.tap(60, self.y_row("连线"))
        self.tap(60, self.y_row("待机使用"))
        self.tap(60, self.y_row("网页入口"))
        self.assertTrue(self.panel.standby and self.panel.web)
        self.assertIn("连线", self.panel.draft)
        self.assertEqual(self.monitor.saved_policy, [])
        self.assertEqual(self.monitor.saved_auto, [])

        self.tap(300, 260)
        expected = Policy(("回图",)).local(("回图", "连线"), True, True)
        self.assertEqual(self.monitor.saved_policy, [expected])
        self.assertEqual(self.monitor.saved_auto, [])
        self.assertEqual(self.monitor.auto_policy, AutoPolicy())
        self.assertIsNone(self.panel.draft)
        self.assertIs(self.panel.auto_page, False)
        self.panel.show(self.link, self.monitor)
        self.assertEqual(self.panel.last[0], "飞书已连接")

    def test_enter_auto_page_keeps_first_page_draft_and_show_dispatches(self):
        mod = self.module
        first = Policy(("回图", "喊话"))
        current_auto = AutoPolicy(capture=True, feishu=True)
        monitor = FakeMonitor(policy=first, auto_policy=current_auto)
        self.monitor = monitor
        self.open_first()
        self.tap(60, self.y_row("喊话"))
        self.tap(60, self.y_row("待机使用"))
        self.tap(60, self.y_row("网页入口"))
        saved_draft = set(self.panel.draft)
        self.assertEqual(saved_draft, {"回图"})
        self.assertTrue(self.panel.standby and self.panel.web)
        self.assertEqual(self.panel.hit(monitor, mod.AUTO_BUTTON[0], mod.AUTO_BUTTON[1]), "auto")
        self.enter_auto()
        self.assertEqual(self.panel.draft, saved_draft)
        self.assertTrue(self.panel.standby and self.panel.web)
        self.assertEqual(self.panel.auto_draft, current_auto)
        self.assertEqual(self.panel.last[0], "auto")
        self.assertEqual(self.panel.hit(monitor, 54, 26), "back")

    def test_auto_page_has_six_switches_and_scope_notice_on_every_row(self):
        mod = self.module
        self.open_first()
        self.enter_auto()
        texts = []

        class RecordingDraw:
            def __init__(self, *args, **kwargs):
                pass

            def rectangle(self, *args, **kwargs):
                pass

            def text(self, xy, text, **kwargs):
                texts.append(text)

        self.panel.last = None
        with patch.object(mod.ImageDraw, "Draw", RecordingDraw):
            self.panel.show(self.link, self.monitor)
        labels = [label for label, _ in mod.AUTO_ROWS]
        self.assertEqual(labels, ["事件抓拍", "自动发飞书", "自动传 MAP",
                                  "自动复拍", "复拍再传 MAP", "安全补采", "语音警告",
                                  "事件留证", "本地留图"])
        for label in labels:
            self.assertEqual(texts.count(label), 1)
        self.assertEqual(texts.count(mod.AUTO_SCOPE), len(mod.AUTO_ROWS))
        self.assertIn("保存后长期有效，重启仍保留", texts)
        for title in ("返回", "自动值守", "取消", "保存自动"):
            self.assertIn(title, texts)

        # The first page still draws its old six rows plus the new entry.
        self.tap(54, 26)
        texts.clear()
        self.panel.last = None
        with patch.object(mod.ImageDraw, "Draw", RecordingDraw):
            self.panel.show(self.link, self.monitor)
        for label, _ in mod.ROWS:
            self.assertIn(label, texts)
        self.assertIn("自动设置", texts)
        self.assertIn("保存授权", texts)

    def test_each_switch_toggles_draft_only_and_save_uses_auto_policy(self):
        mod = self.module
        self.open_first()
        first_draft = set(self.panel.draft)
        self.enter_auto()
        self.assertEqual(self.panel.auto_draft, AutoPolicy())
        for field in mod.AUTO_FIELDS:
            with self.subTest(field=field):
                before = getattr(self.panel.auto_draft, field)
                self.tap(60, self.y_auto(field))
                self.assertIs(getattr(self.panel.auto_draft, field), not before)
                self.assertIs(getattr(self.monitor.auto_policy, field), False)
                self.assertEqual(self.panel.draft, first_draft)
                self.assertEqual(self.monitor.saved_auto, [])
                self.assertEqual(self.monitor.saved_policy, [])
        all_on = AutoPolicy(
            capture=True, feishu=True, map=True, recapture=True,
            recapture_map=True, safe_recapture=True, voice=True,
            record=True, retain_images=True,
        )
        self.assertEqual(self.panel.auto_draft, all_on)
        # A second tap turns a grant off again; no save has happened yet.
        self.tap(60, self.y_auto("feishu"))
        self.assertIs(self.panel.auto_draft.feishu, False)
        self.tap(60, self.y_auto("feishu"))
        self.assertIs(self.panel.auto_draft.feishu, True)
        self.assertEqual(self.panel.auto_draft, all_on)
        self.assertEqual(self.monitor.saved_auto, [])

        self.tap(300, 260)
        self.assertEqual(self.monitor.saved_auto, [all_on])
        self.assertEqual(self.monitor.saved_policy, [])
        self.assertEqual(self.monitor.auto_policy, all_on)
        self.assertIsNone(self.panel.draft)
        self.assertIs(self.panel.auto_page, False)
        self.assertIsNone(self.panel.auto_draft)
        self.panel.show(self.link, self.monitor)
        self.assertEqual(self.panel.last[0], "飞书已连接")

    def test_standard_package_is_draft_only_until_local_save(self):
        mod = self.module
        self.open_first()
        self.enter_auto()
        self.tap(400, 24)
        self.assertEqual(self.panel.auto_draft, AutoPolicy.standard())
        self.assertEqual(self.monitor.saved_auto, [])
        self.assertEqual(self.monitor.auto_policy, AutoPolicy())
        self.assertTrue(self.panel.auto_draft.capture)
        self.assertTrue(self.panel.auto_draft.feishu)
        self.assertTrue(self.panel.auto_draft.map)
        self.assertTrue(self.panel.auto_draft.recapture)
        self.assertTrue(self.panel.auto_draft.recapture_map)
        self.assertTrue(self.panel.auto_draft.safe_recapture)
        self.assertTrue(self.panel.auto_draft.record)
        self.assertTrue(self.panel.auto_draft.retain_images)
        self.assertFalse(self.panel.auto_draft.voice)
        self.tap(300, 260)
        self.assertEqual(self.monitor.saved_auto, [AutoPolicy.standard()])

    def test_save_rebases_on_current_monitor_policy_and_keeps_pauses(self):
        mod = self.module
        current = AutoPolicy(capture=True, feishu=True, map=True,
                             recapture=True, recapture_map=True, voice=True,
                             feishu_paused=True, map_paused=True,
                             recapture_paused=True, voice_paused=True)
        monitor = FakeMonitor(auto_policy=current)
        self.monitor = monitor
        self.open_first()
        self.enter_auto()
        self.assertEqual(self.panel.auto_draft, current)
        self.tap(60, self.y_auto("feishu"))
        self.tap(60, self.y_auto("recapture"))
        self.tap(60, self.y_auto("recapture_map"))
        self.tap(60, self.y_auto("voice"))
        self.assertIs(self.panel.auto_draft.feishu_paused, False)
        self.assertIs(self.panel.auto_draft.recapture_paused, False)
        self.assertIs(self.panel.auto_draft.voice_paused, False)
        self.assertIs(self.panel.auto_draft.map_paused, True)
        # A phone pause arriving while the page is open changes only the
        # monitor's current policy; save must rebase the draft on it.
        monitor.auto_policy = current.remote_outgoing(False).remote_outgoing(True)
        current = monitor.auto_policy
        self.tap(300, 260)
        expected = current.local(feishu=False, recapture=False,
                                 recapture_map=False, voice=False)
        self.assertEqual(monitor.saved_auto, [expected])
        self.assertEqual(expected, AutoPolicy(
            capture=True, feishu=False, map=True, recapture=False,
            recapture_map=False, voice=False, map_paused=True))
        self.assertIs(expected.feishu_paused, False)
        self.assertEqual(monitor.saved_policy, [])

    def test_cancel_on_auto_discards_auto_draft_and_returns_to_first_page(self):
        mod = self.module
        current = AutoPolicy(capture=True, feishu=True, feishu_paused=True)
        monitor = FakeMonitor(policy=Policy(("回图",)), auto_policy=current)
        self.monitor = monitor
        self.open_first()
        self.tap(60, self.y_row("待机使用"))
        first_draft = set(self.panel.draft)
        self.assertTrue(self.panel.standby)
        self.enter_auto()
        self.tap(60, self.y_auto("map"))
        self.tap(60, self.y_auto("recapture_map"))
        self.tap(60, self.y_auto("voice"))
        self.assertTrue(self.panel.auto_draft.map)
        self.assertTrue(self.panel.auto_draft.voice)
        self.tap(60, 270)
        self.assertEqual(monitor.saved_auto, [])
        self.assertEqual(monitor.saved_policy, [])
        self.assertEqual(monitor.auto_policy, current)
        self.assertIs(self.panel.auto_page, False)
        self.assertIsNone(self.panel.auto_draft)
        self.assertEqual(self.panel.draft, first_draft)
        self.assertTrue(self.panel.standby)
        self.assertEqual(self.panel.last[0], "settings")

        # Re-entering loads the still-current monitor policy, not canceled draft.
        self.enter_auto()
        self.assertEqual(self.panel.auto_draft, current)
        self.assertIs(self.panel.auto_draft.map, False)
        self.assertIs(self.panel.auto_draft.voice, False)
        self.tap(54, 26)
        self.assertEqual(self.panel.draft, first_draft)
        # Cancel on the first page still closes settings entirely.
        self.tap(60, 270)
        self.assertIsNone(self.panel.draft)
        self.assertIs(self.panel.auto_page, False)
        self.assertIsNone(self.panel.auto_draft)
        self.assertEqual(monitor.saved_auto, [])

    def test_back_and_forward_preserve_both_page_drafts(self):
        mod = self.module
        monitor = FakeMonitor(policy=Policy(("回图", "喊话")),
                              auto_policy=AutoPolicy(capture=True))
        self.monitor = monitor
        self.open_first()
        self.tap(60, self.y_row("喊话"))
        self.tap(60, self.y_row("待机使用"))
        self.tap(60, self.y_row("网页入口"))
        first_state = (set(self.panel.draft), self.panel.standby, self.panel.web)
        self.assertEqual(first_state, ({"回图"}, True, True))
        self.enter_auto()
        self.tap(60, self.y_auto("feishu"))
        self.tap(60, self.y_auto("voice"))
        auto_state = self.panel.auto_draft
        self.assertEqual(auto_state, AutoPolicy(capture=True, feishu=True, voice=True))
        self.tap(54, 26)
        self.assertIs(self.panel.auto_page, False)
        self.assertEqual(self.panel.last[0], "settings")
        self.assertEqual(
            (set(self.panel.draft), self.panel.standby, self.panel.web), first_state)
        self.assertEqual(self.panel.auto_draft, auto_state)
        self.enter_auto()
        self.assertEqual(self.panel.auto_draft, auto_state)
        self.assertEqual(
            (set(self.panel.draft), self.panel.standby, self.panel.web), first_state)
        self.assertEqual(monitor.saved_policy, [])
        self.assertEqual(monitor.saved_auto, [])

    def test_reenter_loads_current_saved_auto_policy_and_preserves_state(self):
        mod = self.module
        current = AutoPolicy(capture=True, feishu=True, map=True,
                             feishu_paused=True, map_paused=True)
        monitor = FakeMonitor(auto_policy=current)
        self.monitor = monitor
        self.open_first()
        self.enter_auto()
        self.assertEqual(self.panel.auto_draft, current)
        self.tap(300, 260)
        expected = current.local(capture=True, feishu=True, map=True,
                                 recapture=False, recapture_map=False, voice=False)
        self.assertEqual(monitor.saved_auto, [current])
        self.assertEqual(expected, current)
        self.assertEqual(monitor.auto_policy, current)
        # Reopen after saving: current grants and pauses are shown as-is.
        self.open_first()
        self.enter_auto()
        self.assertEqual(self.panel.auto_draft, current)
        self.assertTrue(self.panel.auto_draft.feishu_paused)
        self.assertTrue(self.panel.auto_draft.map_paused)
        self.assertIs(self.panel.auto_draft.feishu_enabled, False)
        self.assertIs(self.panel.auto_draft.map_enabled, False)

    def test_watch_starting_discards_auto_draft_without_saving(self):
        mod = self.module
        current = AutoPolicy(capture=True)
        monitor = FakeMonitor(auto_policy=current)
        self.monitor = monitor
        self.open_first()
        self.enter_auto()
        self.tap(60, self.y_auto("voice"))
        self.assertIs(self.panel.auto_draft.voice, True)
        monitor.watch = True
        self.panel.touch(monitor, (460, 260, True), 20)
        self.panel.touch(monitor, (460, 260, False), 20.2)
        self.assertIsNone(self.panel.draft)
        self.assertIs(self.panel.auto_page, False)
        self.assertIsNone(self.panel.auto_draft)
        self.assertEqual(monitor.saved_auto, [])
        self.assertEqual(monitor.auto_policy, current)

    def test_missing_device_font_falls_back_for_all_panel_sizes(self):
        mod = self.module
        real_truetype = mod.ImageFont.truetype

        def without_device_font(path, size, *args, **kwargs):
            if path == "/maixapp/share/font/sans.ttf":
                raise OSError("missing device font")
            return real_truetype(path, size, *args, **kwargs)

        with patch.object(mod.ImageFont, "truetype", side_effect=without_device_font):
            panel = mod.Panel(self.screen, self.image)
        for size in (12, 16, 20, 24, 34):
            self.assertIn(size, panel.fonts)
            self.assertIsNotNone(panel.fonts[size])


if __name__ == "__main__":
    unittest.main()

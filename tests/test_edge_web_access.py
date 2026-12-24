"""Offline tests for the P2.4 web entry grant and access-file migrations."""
from contextlib import nullcontext
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from board.edge.permissions import Access, Policy
from board.edge.service import Monitor


CONFIG = dict(source_id="cam1", open_id="ou_test", chat_id="oc_test",
              tenant_key="test", app_id="cli_example", max_event_age_ms=60000)
ACCESS_1_KEYS = {"binding", "version", "allowed", "paused", "privacy"}
ACCESS_2_KEYS = ACCESS_1_KEYS | {"standby", "standby_paused"}
ACCESS_3_KEYS = ACCESS_2_KEYS | {"web", "web_paused"}


def read_as_v032(path, binding):
    """Model the shipped 0.3.2 loader, which only knows access files 1 and 2."""
    try:
        data = json.loads(path.read_text("utf8"))
        if (data.get("binding") != binding
                or data.get("version") not in ("edge-access-1", "edge-access-2")):
            raise ValueError
        if data["version"] == "edge-access-1":
            if data.keys() != ACCESS_1_KEYS:
                raise ValueError
            return Policy(tuple(data["allowed"]), tuple(data["paused"]), data["privacy"], legacy=True)
        if data.keys() != ACCESS_2_KEYS:
            raise ValueError
        return Policy(tuple(data["allowed"]), tuple(data["paused"]), data["privacy"],
                      data["standby"], data["standby_paused"])
    except (OSError, ValueError, TypeError, KeyError):
        return Policy(privacy=True)


class WebPolicyTests(unittest.TestCase):
    def test_defaults_are_off_and_old_positional_arguments_stay_valid(self):
        policy = Policy()
        self.assertFalse(policy.web)
        self.assertFalse(policy.web_paused)
        self.assertFalse(policy.web_enabled)
        self.assertFalse(policy.legacy)
        # 0.3.2 callers pass six positional fields; web stays off after them.
        old_style = Policy(("回图", "连线", "喊话", "现场回话"), (), False, True, False, False)
        self.assertTrue(old_style.enabled("连线"))
        self.assertTrue(old_style.standby_enabled("回图"))
        self.assertFalse(old_style.web or old_style.web_paused or old_style.web_enabled)
        self.assertTrue(Policy(web=True).web_enabled)
        self.assertFalse(Policy(web=True).enabled("回图"))

    def test_web_enabled_requires_privacy_clear_base_grant_and_no_pause(self):
        cases = (
            (dict(web=True), True),
            (dict(web=True, web_paused=True), False),
            (dict(web=True, privacy=True), False),
            (dict(web=True, privacy=True, web_paused=True), False),
            (dict(web=True, legacy=False), True),
        )
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(Policy(**kwargs).web_enabled, expected)

    def test_validation_rejects_non_bool_inconsistent_and_legacy_web(self):
        bad = (
            dict(web=1), dict(web="yes"), dict(web=None),
            dict(web_paused=1), dict(web=True, web_paused="no"), dict(web=True, web_paused=None),
            dict(web=False, web_paused=True),
            dict(legacy=True, web=True),
            dict(legacy=True, web_paused=True),
            dict(legacy=True, web=True, web_paused=True),
            dict(legacy=True, standby=True, web=True),
        )
        for kwargs in bad:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Policy(**kwargs)
        legacy = Policy(("回图",), (), False, False, False, True)
        self.assertFalse(legacy.web or legacy.web_paused or legacy.web_enabled)
        with self.assertRaises(PermissionError):
            legacy.remote_web(True)

    def test_local_filters_paused_and_standby_and_controls_web_pause(self):
        base = Policy(("回图", "连线", "喊话", "现场回话"),
                      ("回图", "连线", "喊话", "现场回话"),
                      False, True, True, False, True, True)
        kept = base.local(("回图", "喊话", "现场回话"), standby=None, web=None)
        self.assertEqual(kept.allowed, ("回图", "喊话", "现场回话"))
        self.assertEqual(kept.paused, ("回图", "喊话", "现场回话"))
        self.assertTrue(kept.standby and kept.standby_paused)
        self.assertTrue(kept.web and kept.web_paused)
        self.assertFalse(kept.legacy)
        self.assertFalse(kept.web_enabled)

        off = base.local(("回图",), standby=True, web=False)
        self.assertFalse(off.web)
        self.assertFalse(off.web_paused)
        self.assertTrue(off.standby and off.standby_paused)
        self.assertEqual(off.paused, ("回图",))

        no_standby = base.local(("回图",), standby=False, web=False)
        self.assertFalse(no_standby.standby)
        self.assertFalse(no_standby.standby_paused)
        self.assertFalse(no_standby.web_paused)

        old = Policy(("回图",), (), False, False, False, False, False, False)
        enabled = old.local(("回图",), False, True)
        self.assertTrue(enabled.web and enabled.web_enabled)
        self.assertFalse(enabled.web_paused)
        self.assertTrue(enabled.enabled("回图"))  # existing grants are kept
        self.assertFalse(enabled.enabled("连线"))  # web never grants media

        legacy = Policy(("回图",), (), False, False, False, True)
        upgraded = legacy.local(("回图", "连线"), False, True)
        self.assertFalse(upgraded.legacy)
        self.assertTrue(upgraded.web_enabled)
        # A positional third argument maps to web; the local list alone sets media.
        self.assertTrue(upgraded.enabled("连线"))
        self.assertFalse(Policy(web=True).enabled("连线"))

    def test_remote_web_pause_resume_only_widens_nothing(self):
        denied = (
            Policy(),
            Policy(("回图", "连线", "喊话", "现场回话"), (), False, True, False),
            Policy(privacy=True, web=True),
            Policy(web=True, privacy=True, web_paused=True),
            Policy(("回图",), (), False, False, False, True),
        )
        for policy in denied:
            for pause in (True, False):
                with self.subTest(policy=policy, pause=pause), self.assertRaises(PermissionError):
                    policy.remote_web(pause)

        granted = Policy(("回图", "喊话"), ("回图",), False, True, True, False, True, False)
        paused = granted.remote_web(True)
        self.assertTrue(paused.web)
        self.assertTrue(paused.web_paused)
        self.assertFalse(paused.web_enabled)
        self.assertEqual(paused.allowed, granted.allowed)
        self.assertEqual(paused.paused, granted.paused)
        self.assertEqual((paused.standby, paused.standby_paused), (True, True))
        self.assertFalse(paused.legacy)
        resumed = paused.remote_web(False)
        self.assertEqual(resumed, granted)
        self.assertTrue(granted.web_enabled)  # original policy is immutable
        self.assertEqual(granted.remote_web(False), granted)

    def test_remote_media_and_standby_controls_never_change_web_grant(self):
        policy = Policy(("回图", "连线", "喊话", "现场回话"), (), False, True, False, False, True, False)
        paused_media = policy.remote("连线", True)
        self.assertTrue(paused_media.web and paused_media.web_enabled)
        self.assertFalse(paused_media.web_paused)
        self.assertEqual(paused_media.remote("连线", False), policy)
        paused_standby = policy.remote_standby(True)
        self.assertTrue(paused_standby.web and paused_standby.web_enabled)
        self.assertEqual(paused_standby.standby_paused, True)
        self.assertEqual(policy.remote_web(True).paused, policy.paused)
        # Remote controls can neither add a missing base grant nor pass legacy.
        for operation in (lambda p: p.remote("回图", False),
                          lambda p: p.remote_standby(False),
                          lambda p: p.remote_web(False)):
            with self.subTest(operation=operation), self.assertRaises(PermissionError):
                operation(Policy())


class WebAccessStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.access = Access(self.home, CONFIG)
        self.binding = self.access.binding

    def write(self, data):
        self.access.path.write_text(json.dumps(data), encoding="utf8")
        self.access.path.chmod(0o600)

    def text(self):
        return json.loads(self.access.path.read_text("utf8"))

    def test_missing_file_is_off_by_default(self):
        self.assertFalse(self.access.path.exists())
        loaded = Access(self.home, CONFIG)
        self.assertEqual(loaded.policy, Policy())
        self.assertFalse(loaded.policy.web_enabled)
        with self.assertRaises(PermissionError):
            loaded.policy.remote_web(False)

    def test_v1_migration_keeps_web_off_and_legacy_save_format(self):
        self.write(dict(version="edge-access-1", binding=self.binding,
                        allowed=["回图", "连线", "喊话"], paused=["连线"], privacy=False))
        access = Access(self.home, CONFIG)
        policy = access.policy
        self.assertTrue(policy.legacy)
        self.assertTrue(access.migrated)
        self.assertEqual(policy.allowed, ("回图", "连线", "喊话"))
        self.assertEqual(policy.paused, ("连线", "喊话"))
        self.assertFalse(policy.standby or policy.standby_paused)
        self.assertFalse(policy.web or policy.web_paused or policy.web_enabled)
        for pause in (True, False):
            with self.assertRaises(PermissionError):
                policy.remote_web(pause)
        # Legacy persistence keeps edge-access-1 without new fields.
        self.assertTrue(access.save(policy))
        data = self.text()
        self.assertEqual(set(data), ACCESS_1_KEYS)
        self.assertEqual(data["version"], "edge-access-1")
        self.assertEqual(data["paused"], ["连线", "喊话"])
        reloaded = Access(self.home, CONFIG)
        self.assertTrue(reloaded.policy.legacy)
        self.assertFalse(reloaded.policy.web_enabled)
        # Only local confirmation writes v3 and may enable the web entry.
        self.assertTrue(reloaded.save(reloaded.policy.local(("回图", "喊话"), True, True)))
        data = self.text()
        self.assertEqual(set(data), ACCESS_3_KEYS)
        self.assertEqual(data["version"], "edge-access-3")
        self.assertTrue(data["web"])
        self.assertFalse(data["web_paused"])
        self.assertTrue(data["standby"])
        final = Access(self.home, CONFIG)
        self.assertFalse(final.policy.legacy)
        self.assertTrue(final.policy.web_enabled)
        self.assertTrue(final.policy.standby_enabled("回图"))
        self.assertFalse(final.policy.standby_enabled("喊话"))

    def test_v2_migration_keeps_fields_but_web_off_until_local_save(self):
        self.write(dict(version="edge-access-2", binding=self.binding,
                        allowed=["回图", "连线", "喊话", "现场回话"], paused=["喊话"],
                        privacy=False, standby=True, standby_paused=True))
        access = Access(self.home, CONFIG)
        policy = access.policy
        self.assertFalse(policy.legacy)
        self.assertEqual(policy.allowed, ("回图", "连线", "喊话", "现场回话"))
        self.assertEqual(policy.paused, ("喊话",))
        self.assertTrue(policy.standby and policy.standby_paused)
        self.assertFalse(policy.web or policy.web_paused or policy.web_enabled)
        for pause in (True, False):
            with self.assertRaises(PermissionError):
                policy.remote_web(pause)
        # Saving the migrated policy unchanged writes v3 with web still off.
        self.assertTrue(access.save(policy))
        data = self.text()
        self.assertEqual(set(data), ACCESS_3_KEYS)
        self.assertEqual(data["version"], "edge-access-3")
        self.assertFalse(data["web"])
        self.assertFalse(data["web_paused"])
        self.assertEqual(Access(self.home, CONFIG).policy, policy)
        # Local confirmation enables web; phone pause/resume keeps the base grant.
        local = policy.local(tuple(policy.allowed), True, True)
        self.assertTrue(local.web_enabled)
        self.assertTrue(access.save(local))
        self.assertEqual(self.text()["version"], "edge-access-3")
        granted = Access(self.home, CONFIG)
        self.assertTrue(granted.policy.web_enabled)
        self.assertTrue(granted.policy.enabled("回图"))
        self.assertTrue(granted.policy.standby and granted.policy.standby_paused)
        self.assertFalse(granted.policy.standby_enabled("回图"))
        paused = granted.policy.remote_web(True)
        self.assertTrue(paused.web)
        self.assertFalse(paused.web_enabled)
        self.assertTrue(granted.save(paused))
        self.assertTrue(Access(self.home, CONFIG).policy.web_paused)
        self.assertFalse(Access(self.home, CONFIG).policy.web_enabled)
        resumed = Access(self.home, CONFIG).policy.remote_web(False)
        self.assertTrue(granted.save(resumed))
        self.assertTrue(Access(self.home, CONFIG).policy.web_enabled)

    def test_v3_roundtrip_strict_keys_types_and_corruption_fail_closed(self):
        policy = Policy(("回图",), (), False, True, False, False, True, True)
        self.assertTrue(self.access.save(policy))
        data = self.text()
        self.assertEqual(set(data), ACCESS_3_KEYS)
        self.assertEqual(data["version"], "edge-access-3")
        self.assertEqual(data["web"], True)
        self.assertEqual(data["web_paused"], True)
        loaded = Access(self.home, CONFIG)
        self.assertEqual(loaded.policy, policy)
        self.assertFalse(loaded.policy.web_enabled)
        bad_files = (
            {k: v for k, v in data.items() if k != "web"},
            {k: v for k, v in data.items() if k != "web_paused"},
            dict(data, legacy=False),
            dict(data, extra=True),
            dict(data, binding="other"),
            dict(data, version="edge-access-4"),
            dict(data, version="edge-access-2"),
            dict(data, version="edge-access-1"),
            dict(data, web=1),
            dict(data, web="yes"),
            dict(data, web=None),
            dict(data, web_paused=1),
            dict(data, web_paused="no"),
            dict(data, web=False),
            dict(data, web=False, web_paused=True),
            dict(data, privacy=1),
            dict(data, standby="yes"),
            dict(data, standby_paused=1),
            dict(data, paused=["invalid"]),
            dict(data, paused=["喊话"]),
            dict(data, allowed=["现场回话"]),
            dict(data, allowed="回图"),
        )
        for bad in bad_files:
            with self.subTest(bad=bad):
                self.access.path.write_text(json.dumps(bad), encoding="utf8")
                locked = Access(self.home, CONFIG)
                self.assertTrue(locked.policy.privacy)
                self.assertFalse(locked.policy.web_enabled)
                self.assertFalse(locked.policy.enabled("回图"))
        for raw in ("{", "[]", "null"):
            with self.subTest(raw=raw):
                self.access.path.write_text(raw, encoding="utf8")
                locked = Access(self.home, CONFIG)
                self.assertTrue(locked.policy.privacy)
                self.assertFalse(locked.policy.web_enabled)

    def test_atomic_save_failures_lock_privacy_and_keep_previous_file(self):
        original = Policy(("回图",), (), False, True, False, False, True, False)
        self.assertTrue(self.access.save(original))
        before = self.access.path.read_bytes()
        replacement = original.local(("回图", "连线"), True, True)
        for target in ("os.replace", "os.fsync"):
            with self.subTest(target=target):
                self.assertTrue(self.access.save(original))
                with patch("board.edge.permissions." + target, side_effect=OSError("disk full")):
                    self.assertFalse(self.access.save(replacement))
                self.assertTrue(self.access.policy.privacy)
                self.assertFalse(self.access.policy.web_enabled)
                self.assertIn("保存失败", self.access.error)
                self.assertEqual(self.access.path.read_bytes(), before)
                self.assertEqual(sorted(p.name for p in self.home.iterdir()), ["access.json"])
                with self.assertRaises(PermissionError):
                    self.access.policy.remote_web(False)
                # Disk still holds the last committed grant; only memory is locked.
                on_disk = Access(self.home, CONFIG)
                self.assertEqual(on_disk.policy, original)
                self.assertFalse(on_disk.policy.privacy)

    def test_old_v032_reader_rejects_v3_and_fails_closed(self):
        self.write(dict(version="edge-access-2", binding=self.binding, allowed=["回图"],
                        paused=[], privacy=False, standby=False, standby_paused=False))
        old_v2 = read_as_v032(self.access.path, self.binding)
        self.assertFalse(old_v2.privacy)
        self.assertTrue(old_v2.enabled("回图"))
        access = Access(self.home, CONFIG)
        self.assertTrue(access.save(access.policy.local(("回图", "连线"), True, True)))
        self.assertEqual(self.text()["version"], "edge-access-3")
        old_v3 = read_as_v032(self.access.path, self.binding)
        self.assertTrue(old_v3.privacy)
        self.assertFalse(old_v3.web_enabled)
        self.assertFalse(old_v3.enabled("回图"))
        self.assertFalse(old_v3.enabled("连线"))
        # The new loader still reads the same file with the web grant intact.
        self.assertTrue(Access(self.home, CONFIG).policy.web_enabled)


class WebPanelTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = dict(CONFIG)

    def monitor(self):
        access = Access(self.home, self.config)
        monitor = Monitor("cam1", Mock(return_value=nullcontext()), Mock(), Mock(),
                          photo=Mock(), live_factory=Mock(), menu=Mock(), access=access)
        self.addCleanup(monitor.close)
        return monitor

    @unittest.skipUnless(find_spec("PIL"), "board display")
    def test_panel_web_switch_cancel_save_reload_and_status_badge(self):
        from board.edge.panel import Panel, ROWS, ROW_HEIGHT, ROW_STEP, ROW_TOP
        screen = Mock()
        screen.width.return_value, screen.height.return_value = 480, 320
        panel = Panel(screen, Mock())
        monitor = self.monitor()
        link = SimpleNamespace(connected=lambda: True, phase="", reason="", last_send=None, failed=False)

        def y_of(name):
            return ROW_TOP + [key for _, key in ROWS].index(name) * ROW_STEP + ROW_HEIGHT // 2

        def tap(x, y):
            panel.touch(monitor, (x, y, True), 10)
            panel.touch(monitor, (x, y, False), 10.2)
            panel.show(link, monitor)

        tap(50, 250)  # 授权设置
        self.assertFalse(panel.web)
        tap(60, y_of("网页入口"))
        self.assertTrue(panel.web)
        self.assertFalse(monitor.access.policy.web)  # draft only until save
        tap(300, 260)
        saved = Access(self.home, self.config)
        self.assertTrue(saved.policy.web)
        self.assertTrue(saved.policy.web_enabled)
        self.assertFalse(saved.policy.web_paused)
        self.assertFalse(saved.policy.enabled("回图"))
        self.assertFalse(saved.policy.enabled("连线"))
        self.assertEqual(json.loads(access_text(self.home))["version"], "edge-access-3")

        # Status line shows 网页 only while the saved grant is effective.
        panel.show(link, monitor)
        self.assertIn("网页", panel.last[-1])
        monitor.save_policy(monitor.access.policy.remote_web(True))
        self.assertTrue(monitor.access.policy.web and monitor.access.policy.web_paused)
        panel.show(link, monitor)
        self.assertNotIn("网页", panel.last[-1])
        monitor.save_policy(monitor.access.policy.remote_web(False))
        panel.show(link, monitor)
        self.assertIn("网页", panel.last[-1])

        # Reopening reads the saved base grant; cancel discards the draft.
        tap(50, 250)
        self.assertTrue(panel.web)
        tap(60, y_of("网页入口"))
        self.assertFalse(panel.web)
        tap(60, 260)  # 取消
        self.assertTrue(Access(self.home, self.config).policy.web)

        # Turning it off and saving clears both base grant and phone pause.
        tap(50, 250)
        tap(60, y_of("网页入口"))
        tap(300, 260)  # 保存授权
        final = Access(self.home, self.config)
        self.assertFalse(final.policy.web)
        self.assertFalse(final.policy.web_paused)
        self.assertFalse(final.policy.web_enabled)
        panel.show(link, monitor)
        self.assertNotIn("网页", panel.last[-1])


def access_text(home):
    return (home / "access.json").read_text("utf8")


if __name__ == "__main__":
    unittest.main()

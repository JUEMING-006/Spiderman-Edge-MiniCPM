"""Offline tests of the same private menu, local touch screen and reboot policy."""
from contextlib import nullcontext
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from board.edge.permissions import Access, FEATURES, Policy
from board.edge.service import Commands, Link, Monitor
from spiderman.notifications.feishu_output import Receipt
from spiderman.notifications.watch_card import private_control


def read_as_032(path, binding):
    """Model the shipped 0.3.2 loader: it only accepts edge-access-1 and -2."""
    try:
        data = json.loads(path.read_text("utf8"))
        if (data.get("binding") != binding
                or data.get("version") not in ("edge-access-1", "edge-access-2")):
            raise ValueError
        if data["version"] == "edge-access-1":
            if data.keys() != {"binding", "version", "allowed", "paused", "privacy"}:
                raise ValueError
            return Policy(tuple(data["allowed"]), tuple(data["paused"]), data["privacy"], legacy=True)
        if data.keys() != {"binding", "version", "allowed", "paused", "privacy",
                           "standby", "standby_paused"}:
            raise ValueError
        return Policy(tuple(data["allowed"]), tuple(data["paused"]), data["privacy"],
                      data["standby"], data["standby_paused"])
    except (OSError, ValueError, TypeError, KeyError):
        return Policy(privacy=True)


class EdgeAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = dict(source_id="synthetic", open_id="ou_test", chat_id="oc_test",
                           tenant_key="test", app_id="cli_example", max_event_age_ms=30000)
        self.access = Access(self.home, self.config)
        self.link = Link("oc_test")
        self.link.output = Mock(disconnects=0, reconnected_at=0)
        self.link.output.is_connected.return_value = True
        self.link.output.send_card.return_value = Receipt("accepted", "om_example")
        self.monitor = self.create(self.access)
        self.commands = Commands(self.config, ":memory:", 900)
        self.addCleanup(self.commands.db.close)

    def create(self, access):
        monitor = Monitor("synthetic", Mock(return_value=nullcontext()), Mock(), Mock(),
                          photo=Mock(), live_factory=Mock(), menu=self.link.send, access=access)
        self.addCleanup(monitor.close)
        return monitor

    def reload(self):
        return self.create(Access(self.home, self.config))

    def send_card(self):
        with patch("board.edge.service.secrets.token_urlsafe", return_value="fixture-only"):
            self.link.deliver_one(*self.link.outbox.get_nowait())
        return self.link.output.send_card.call_args.args[1]

    def sample(self):
        return json.loads(Path("examples/feishu/edge-action-v3.json").read_text("utf8"))

    def click(self, data):
        self.link.receive_button(data)
        self.link.poll(self.commands, self.monitor, 1100)

    def test_old_install_no_media_before_local_consent(self):
        m = self.monitor
        self.assertFalse(m.photos or m.video or m.private)
        self.assertFalse(self.access.path.exists())
        m.show_status()
        self.assertIn("权限设置", str(self.send_card()))
        m.command("恢复连线", 1100)
        self.assertFalse(m.video)
        m.watch = Mock(reference=True)
        for name in ("拍照", "查看现场"):
            m.command(name, 1200)
        m.live_factory.assert_not_called()
        self.assertIsNone(m.request)

    def test_restart_restores_grants_but_not_devices_or_previous_chat(self):
        self.monitor.save_policy(Policy(FEATURES))
        m = self.reload()
        self.assertTrue(m.photos and m.video and m.access.policy.enabled("喊话"))
        self.assertIsNone(m.live)
        self.assertIsNone(m.watch)
        self.assertIsNone(m.request)
        m.session.assert_not_called()
        raw = self.access.path.read_text("utf8")
        data = json.loads(raw)
        self.assertEqual(data["version"], "edge-access-3")
        self.assertEqual(set(data), {"binding", "version", "allowed", "paused", "privacy",
                                     "standby", "standby_paused", "web", "web_paused"})
        self.assertFalse(data["web"])
        self.assertFalse(data["web_paused"])
        for key in ("open_id", "chat_id", "app_id", "source_id", "tenant_key"):
            self.assertNotIn(self.config[key], raw)
            other = Access(self.home, dict(self.config, **{key: "another"}))
            self.assertEqual(other.policy, Policy(privacy=True))

    def test_bound_operator_controls_both_live_audio_directions(self):
        m = self.monitor
        m.save_policy(Policy(("回图",)))
        self.assertNotIn("喊话", m.access.policy.allowed)
        menus = []
        m.menu = menus.append
        m.command("开启现场音频", 1000)
        self.assertNotIn("喊话", m.access.policy.allowed)
        m.command("开启现场音频", 1001, from_card=True)
        opened = self.reload().access.policy
        self.assertEqual(opened.allowed, ("回图", "喊话", "现场回话"))
        self.assertTrue(opened.enabled("喊话") and opened.enabled("现场回话"))
        self.assertIn("暂停现场音频", menus[-1].actions)
        self.assertIn("关闭现场音频", menus[-1].actions)
        self.assertNotIn("暂停喊话", menus[-1].actions)
        self.assertNotIn("暂停现场回话", menus[-1].actions)
        m = self.reload()
        m.command("暂停现场音频", 1001)
        paused = self.reload().access.policy
        self.assertEqual(set(paused.paused), {"喊话", "现场回话"})
        self.assertFalse(paused.enabled("喊话") or paused.enabled("现场回话"))
        m = self.reload()
        m.command("恢复现场音频", 1002, from_card=True)
        self.assertTrue(self.reload().access.policy.enabled("喊话"))
        m = self.reload()
        m.command("关闭现场音频", 1003)
        closed = self.reload().access.policy
        self.assertNotIn("喊话", closed.allowed)
        self.assertNotIn("现场回话", closed.allowed)
        self.assertEqual(closed.paused, ())
        with self.assertRaises(PermissionError):
            Policy(privacy=True).operator_audio(True)
        with self.assertRaises(PermissionError):
            Policy(("喊话",), (), False, legacy=True).remote_audio(True)
        upgraded = Policy(("喊话",), (), False, legacy=True).operator_audio(True)
        self.assertFalse(upgraded.legacy)
        self.assertEqual(upgraded.allowed, ("喊话", "现场回话"))

    def test_corrupt_or_failed_write_blocks_media(self):
        self.monitor.save_policy(Policy(FEATURES))
        json_data = json.loads(self.access.path.read_text("utf8"))
        bad_files = (
            "{", "[]", json.dumps(dict(json_data, privacy=0)),
            json.dumps(dict(json_data, paused=["invalid"])),
            json.dumps(dict(json_data, allowed=["现场回话"])),
            json.dumps(dict(json_data, standby="yes")),
            json.dumps(dict(json_data, standby_paused=True)),
            json.dumps({k: v for k, v in json_data.items() if k != "web"}),
            json.dumps({k: v for k, v in json_data.items() if k != "web_paused"}),
            json.dumps(dict(json_data, web=1)),
            json.dumps(dict(json_data, web="yes")),
            json.dumps(dict(json_data, web=False, web_paused=True)),
            json.dumps(dict(json_data, legacy=False)),
            json.dumps(dict(json_data, extra=True)),
        )
        for bad in bad_files:
            self.access.path.write_text(bad, encoding="utf8")
            m = self.reload()
            self.assertTrue(m.private)
            self.assertFalse(m.photos or m.video or m.access.policy.web_enabled)
            m.command("开启值守", 1100)
            m.session.assert_not_called()
        self.monitor.command("设防", 1100)
        with patch("board.edge.permissions.os.replace", side_effect=OSError):
            self.monitor.local_privacy()
        self.assertIsNone(self.monitor.watch)
        self.assertIn("保存失败", self.monitor.status())
        self.assertFalse(self.monitor.photos)

    def test_card_roundtrip_persist_pause_then_resume(self):
        m = self.monitor
        m.save_policy(Policy(("回图",)))
        m.command("权限设置", 1000)
        card = self.send_card()
        data = self.sample()
        self.assertEqual(card["elements"][1]["actions"][0]["value"], data["event"]["action"]["value"])
        self.click(data)
        self.assertFalse(self.reload().photos)
        card = self.send_card()
        self.assertNotIn("恢复连线", str(card))
        self.assertIn("恢复回图", str(card))
        self.click(data)
        self.assertTrue(self.link.outbox.empty())
        data["header"]["event_id"] = "event_two"
        data["event"]["action"]["value"] = card["elements"][1]["actions"][0]["value"]
        self.click(data)
        self.assertTrue(self.reload().photos)

    def test_permissions_reject_legacy_foreign_forged_and_stale(self):
        m = self.monitor
        m.save_policy(Policy(("回图",)))
        m.permissions()
        self.send_card()
        with self.assertRaises(ValueError):
            private_control(self.sample(), now_ms=1100, **self.commands.binding)
        for field, value in (("version","edge-v1"), ("command","恢复连线"), ("code","wrong")):
            data = self.sample()
            data["event"]["action"]["value"][field] = value
            self.click(data)
        data = self.sample()
        data["event"]["operator"]["open_id"] = "ou_other"
        self.click(data)
        self.assertTrue(self.link.outbox.empty())
        m.save_policy(Policy(FEATURES))
        self.click(self.sample())
        self.assertTrue(m.photos)
        self.assertIn("未执行原操作", str(self.send_card()))

    def test_privacy_revokes_queued_photo_and_live_until_local_release(self):
        m = self.monitor
        m.save_policy(Policy(FEATURES))
        m.watch = Mock(reference=True, status="已设防")
        m.watch.people.stable = 0
        m.watch.feed.return_value = ()
        m.read.return_value = SimpleNamespace(frame=SimpleNamespace(source_id="synthetic", observed_at_ms=1210),
                                              boxes=(), jpeg=b"fixture", clear=True)
        m.command("拍照", 1200)
        m.step(lambda: 1250)
        allowed = m.photo.call_args.args[1]
        self.assertTrue(allowed())
        m.command("查看现场", 1300)
        m.live_factory.assert_called_once_with(m.send, purpose="video", flags="VPS")
        old = m.live
        m.local_privacy()
        old.stop.assert_called_once()
        self.assertFalse(allowed())
        self.assertIsNone(m.watch)
        m = self.reload()
        self.assertTrue(m.private)
        for text in ("恢复回图", "设防", "查看现场", "拍照"):
            m.command(text, 1400)
        self.assertFalse(m.photos or m.video)
        m.session.assert_not_called()
        m.local_privacy()
        self.assertFalse(m.private)
        self.assertTrue(m.photos)
        self.assertFalse(allowed())
        self.assertIsNone(m.live)

    def test_video_does_not_grant_speaker_and_can_be_stopped(self):
        m = self.monitor
        m.save_policy(Policy(("连线",)))
        m.watch = Mock(reference=True, status="已设防")
        m.command("查看现场", 1200)
        m.live_factory.assert_called_once_with(m.send, purpose="video", flags="V")
        session = m.live
        m.command("暂停连线", 1300)
        session.stop.assert_called_once()
        self.assertFalse(self.reload().video)
        self.assertIsNone(m.live)

    @unittest.skipUnless(find_spec("PIL"), "board display")
    def test_board_media_does_not_claim_calibration_before_reference(self):
        from board.edge.panel import Panel
        screen = Mock()
        screen.width.return_value, screen.height.return_value = 480, 320
        panel = Panel(screen, Mock())
        m = self.monitor
        m.save_policy(Policy(FEATURES, standby=True))
        m.watch = Mock(reference=None, reason="等待空景")
        m.live = Mock(purpose="video", flags="VPS")
        m.live.grant.active.return_value = True
        for purpose, expected in (("video", "查看中"), ("talk", "通话中")):
            m.live.purpose = purpose
            m.live.talk.direction = "site"
            panel.show(self.link, m)
            self.assertEqual(panel.last[1], "待校准 · " + expected)
            self.assertIn("正在采音", panel.last[2])
        m.watch.reference = (115, 0, 18)
        panel.show(self.link, m)
        self.assertEqual(panel.last[1], "已设防 · 通话中")

    @unittest.skipUnless(find_spec("PIL"), "board display")
    def test_screen_cancel_save_and_hold_for_privacy_release(self):
        from board.edge.panel import Panel, ROWS, ROW_HEIGHT, ROW_STEP, ROW_TOP
        screen = Mock()
        screen.width.return_value, screen.height.return_value = 480, 320
        panel = Panel(screen, Mock())
        m = self.monitor

        def y_of(name):
            return ROW_TOP + [key for _, key in ROWS].index(name) * ROW_STEP + ROW_HEIGHT // 2

        def tap(x, y):
            panel.touch(m, (x,y,True), 10)
            panel.touch(m, (x,y,False), 10.2)
            panel.show(self.link, m)

        tap(50,250)
        tap(60, y_of("回图"))
        tap(60,250)
        self.assertFalse(m.photos)
        tap(50,250)
        tap(60, y_of("回图"))
        tap(60, y_of("现场回话"))
        self.assertNotIn("现场回话", panel.draft)
        tap(300,260)
        self.assertTrue(self.reload().photos)
        self.assertFalse(m.video or m.access.policy.enabled("喊话"))
        self.assertNotIn("现场回话", self.reload().access.policy.allowed)
        tap(220,250)
        tap(220,250)
        self.assertTrue(self.reload().private)
        panel.touch(m, (220,250,True), 12)
        panel.touch(m, (220,250,True), 14.1)
        self.assertFalse(self.reload().private)

    @unittest.skipUnless(find_spec("PIL"), "board display")
    def test_screen_web_entry_toggle_cancel_save_and_status_badge(self):
        from board.edge.panel import Panel, ROWS, ROW_HEIGHT, ROW_STEP, ROW_TOP
        screen = Mock()
        screen.width.return_value, screen.height.return_value = 480, 320
        panel = Panel(screen, Mock())
        m = self.monitor

        def y_of(name):
            return ROW_TOP + [key for _, key in ROWS].index(name) * ROW_STEP + ROW_HEIGHT // 2

        def tap(x, y):
            panel.touch(m, (x, y, True), 10)
            panel.touch(m, (x, y, False), 10.2)
            panel.show(self.link, m)

        tap(50, 250)
        self.assertFalse(panel.web)
        self.assertFalse(m.access.policy.web)
        tap(60, y_of("现场回话"))
        self.assertNotIn("现场回话", panel.draft)
        tap(60, y_of("网页入口"))
        self.assertTrue(panel.web)
        self.assertFalse(m.access.policy.web)  # unsaved draft only
        tap(60, 260)
        self.assertFalse(self.reload().access.policy.web)

        tap(50, 250)
        self.assertFalse(panel.web)
        tap(60, y_of("网页入口"))
        tap(300, 260)
        saved = self.reload()
        self.assertTrue(saved.access.policy.web)
        self.assertTrue(saved.access.policy.web_enabled)
        self.assertFalse(saved.access.policy.web_paused)
        self.assertFalse(saved.photos or saved.video or saved.access.policy.enabled("喊话"))
        self.assertNotIn("现场回话", saved.access.policy.allowed)
        data = json.loads(self.access.path.read_text("utf8"))
        self.assertEqual(data["version"], "edge-access-3")
        self.assertTrue(data["web"])
        self.assertFalse(data["web_paused"])
        panel.show(self.link, saved)
        self.assertIn("网页", panel.last[-1])

    def test_old_files_do_not_widen_web_entry_and_v2_to_v3_migration(self):
        path = self.access.path
        path.write_text(json.dumps(dict(
            version="edge-access-1", binding=self.access.binding,
            allowed=["回图", "连线", "喊话"], paused=["连线"], privacy=False)), encoding="utf8")
        path.chmod(0o600)
        v1 = Access(self.home, self.config)
        self.assertTrue(v1.migrated)
        self.assertFalse(v1.policy.web or v1.policy.web_paused or v1.policy.web_enabled)
        self.assertFalse(v1.policy.standby)
        with self.assertRaises(PermissionError):
            v1.policy.remote_web(False)
        path.write_text(json.dumps(dict(
            version="edge-access-2", binding=self.access.binding,
            allowed=list(FEATURES), paused=["喊话"], privacy=False,
            standby=True, standby_paused=True)), encoding="utf8")
        path.chmod(0o600)
        v2 = Access(self.home, self.config)
        self.assertFalse(v2.migrated)
        self.assertEqual(v2.policy.allowed, FEATURES)
        self.assertEqual(v2.policy.paused, ("喊话",))
        self.assertTrue(v2.policy.standby and v2.policy.standby_paused)
        self.assertFalse(v2.policy.web or v2.policy.web_paused or v2.policy.web_enabled)
        for pause in (True, False):
            with self.assertRaises(PermissionError):
                v2.policy.remote_web(pause)
        self.assertTrue(v2.save(v2.policy))
        data = json.loads(path.read_text("utf8"))
        self.assertEqual(data["version"], "edge-access-3")
        self.assertFalse(data["web"])
        self.assertFalse(data["web_paused"])
        self.assertEqual(Access(self.home, self.config).policy, v2.policy)
        # Only local confirmation enables web; the phone then pauses/resumes it.
        local = v2.policy.local(tuple(v2.policy.allowed), True, True)
        self.assertTrue(local.web_enabled)
        self.assertTrue(v2.save(local))
        data = json.loads(path.read_text("utf8"))
        self.assertEqual(data["version"], "edge-access-3")
        self.assertTrue(data["web"])
        self.assertFalse(data["web_paused"])
        self.assertTrue(self.reload().access.policy.web_enabled)
        paused = self.reload().access.policy.remote_web(True)
        self.assertTrue(paused.web)
        self.assertFalse(paused.web_enabled)
        self.assertTrue(v2.save(paused))
        self.assertFalse(self.reload().access.policy.web_enabled)
        resumed = self.reload().access.policy.remote_web(False)
        self.assertTrue(v2.save(resumed))
        self.assertTrue(self.reload().access.policy.web_enabled)
        self.assertEqual(self.reload().access.policy.allowed, FEATURES)
        self.assertEqual(self.reload().access.policy.paused, ("喊话",))

    def test_remote_web_rejects_missing_grant_privacy_and_legacy(self):
        for policy in (Policy(), Policy(FEATURES), Policy(web=False, privacy=False),
                       Policy(web=True, privacy=True), Policy(web=True, privacy=True, web_paused=True),
                       Policy(("回图",), (), False, False, False, True)):
            for pause in (True, False):
                with self.subTest(policy=policy, pause=pause), self.assertRaises(PermissionError):
                    policy.remote_web(pause)
        base = Policy(("回图",), (), False, True, False, False, True, False)
        paused = base.remote_web(True)
        self.assertEqual((paused.web, paused.web_paused, paused.web_enabled), (True, True, False))
        self.assertEqual((paused.allowed, paused.paused), (base.allowed, base.paused))
        self.assertEqual(paused.remote_web(False), base)
        self.assertFalse(Policy().local(("回图",), False, False).web_enabled)
        self.assertTrue(Policy().local(("回图",), False, True).web_enabled)
        off = paused.local(("回图",), True, False)
        self.assertEqual((off.web, off.web_paused), (False, False))

    def test_legacy_save_keeps_old_shape_and_v032_reader_locks_on_v3(self):
        path = self.access.path
        path.write_text(json.dumps(dict(
            version="edge-access-1", binding=self.access.binding,
            allowed=["回图", "连线", "喊话"], paused=["连线"], privacy=False)), encoding="utf8")
        path.chmod(0o600)
        legacy = Access(self.home, self.config)
        self.assertTrue(legacy.migrated)
        self.assertFalse(legacy.policy.web_enabled)
        self.assertTrue(legacy.save(legacy.policy))
        data = json.loads(path.read_text("utf8"))
        self.assertEqual(data["version"], "edge-access-1")
        self.assertEqual(set(data), {"binding", "version", "allowed", "paused", "privacy"})
        for field in ("standby", "standby_paused", "web", "web_paused", "legacy"):
            self.assertNotIn(field, data)
        old_v1 = read_as_032(path, self.access.binding)
        self.assertTrue(old_v1.legacy)
        self.assertFalse(old_v1.privacy)
        self.assertTrue(legacy.save(legacy.policy.local(("回图", "连线"), False, True)))
        data = json.loads(path.read_text("utf8"))
        self.assertEqual(data["version"], "edge-access-3")
        self.assertTrue(data["web"])
        old_v3 = read_as_032(path, self.access.binding)
        self.assertTrue(old_v3.privacy)
        self.assertFalse(old_v3.web_enabled)
        self.assertFalse(old_v3.enabled("回图") or old_v3.enabled("连线"))

    def test_busy_marker_error_survives_menu_refresh(self):
        self.monitor.session.side_effect = FileExistsError()
        self.monitor.command("开启值守", 1000)
        self.monitor.command("状态", 1100)
        self.assertIn("占用标记", str(self.send_card()))
        self.assertIsNone(self.monitor.watch)

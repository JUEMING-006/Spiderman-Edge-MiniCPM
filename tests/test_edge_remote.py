"""Offline tests for 0.3.2 standby photo, media sessions, pure voice and access-2."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import threading
import time
import unittest
from unittest.mock import Mock

from board.edge.permissions import Access, Policy, FEATURES
from board.edge.service import Commands, Monitor, PHOTO_BUDGET_MS, REFRESH_MENU


CONFIG = dict(source_id="cam1", open_id="ou_test", chat_id="oc_test",
              tenant_key="test", app_id="cli_example", max_event_age_ms=60000)


def message(text, at=1000, chat="oc_test", actor="ou_test", event="delivery"):
    return dict(schema="2.0",
                header=dict(app_id="cli_example", tenant_key="test", event_id=event,
                            event_type="im.message.receive_v1", create_time=at),
                event=dict(sender=dict(sender_type="user", tenant_key="test",
                                       sender_id=dict(open_id=actor)),
                           message=dict(message_type="text", message_id="fixture-" + str(at) + event,
                                        chat_id=chat, chat_type="p2p", create_time=at,
                                        content=json.dumps({"text": text}))))


class FakeCamera:
    def __init__(self):
        self.opens = self.closes = 0
        self.release_error = False

    @contextmanager
    def cm(self):
        self.opens += 1
        try:
            yield "cam"
        finally:
            self.closes += 1
            if self.release_error:
                raise OSError("camera release failed")


class FakeLease:
    def __init__(self):
        self.enters = self.exits = 0

    @contextmanager
    def cm(self):
        self.enters += 1
        try:
            yield
        finally:
            self.exits += 1


class FakeLive:
    def __init__(self, notify, *, purpose="video", flags="V", used=False):
        self.notify = notify
        self.purpose = purpose
        self.flags = flags
        self.grant = SimpleNamespace(used=used, active=lambda: self.grant.used,
                                     deadline=time.monotonic() + 120)
        self.closed = threading.Event()
        self.published = []
        self.pressed = False
        self.started_thread = False
        self.stopped = False
        self.thread = SimpleNamespace(start=self._start, is_alive=lambda: False,
                                      join=lambda timeout=None: None)

    def _start(self):
        self.started_thread = True

    def publish(self, jpeg):
        if not self.closed.is_set() and self.purpose == "video":
            self.published.append(jpeg)

    def stop(self):
        self.stopped = True
        self.closed.set()

    def update_flags(self, flags):
        self.flags = flags


def sample(observed=1050, source="cam1", clear=True, boxes=(), jpeg=b"\xff\xd8img\xff\xd9", **extra):
    values = dict(frame=SimpleNamespace(source_id=source, observed_at_ms=observed,
                                        task_id="t" + str(observed), evidence_id="e" + str(observed)),
                  boxes=boxes, jpeg=jpeg, clear=clear, people_available=True,
                  person_candidate=False, hazards=())
    values.update(extra)
    return SimpleNamespace(**values)


class StandbyPhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.access = Access(self.home, CONFIG)
        self.camera, self.lease = FakeCamera(), FakeLease()
        self.sent, self.photos, self.lives = [], Mock(), []
        self.read = Mock(return_value=sample())
        self.monitor = Monitor("cam1", self.camera.cm, self.read, self.sent.append,
                               photo=self.photos, live_factory=self._factory, menu=None,
                               access=self.access, lease=self.lease.cm)
        self.addCleanup(self.monitor.close)
        self.monitor.save_policy(Policy(("回图",), (), False, True, False))

    def _factory(self, notify, *, purpose="video", flags="V"):
        live = FakeLive(notify, purpose=purpose, flags=flags)
        self.lives.append(live)
        return live

    def test_upgrade_preserves_calibration_gate_across_remote_changes_and_restart(self):
        self.access.path.write_text(json.dumps(dict(
            version="edge-access-1", binding=self.access.binding,
            allowed=["回图", "连线", "喊话"], paused=[], privacy=False)), encoding="utf8")
        self.access.path.chmod(0o600)
        m = self.monitor
        menus = []
        m.menu = menus.append
        for restart in (False, True):
            m.access = Access(self.home, CONFIG)
            m.apply_grants()
            m.command("开启值守", 1000)
            self.assertIsNone(m.watch.reference)
            media = ("拍照", "查看现场", "语音喊话", "双向对讲")
            self.assertTrue(set(media).isdisjoint(menus[-1].actions))
            for cmd in media:
                m.command(cmd, 1100)
                self.assertIsNone(m.request)
                self.assertIsNone(m.live)
            self.assertFalse(self.lives)
            self.photos.assert_not_called()
            if not restart:
                m.command("暂停回图", 1200)
                m.command("恢复回图", 1300)
                m.command("关闭值守", 1400)
                m.local_privacy()
                m.local_privacy()

        m.watch.reference = (115, 0, 18)
        m.command("状态", 1500)
        self.assertIn("拍照", menus[-1].actions)
        self.assertIn("看现场", menus[-1].actions)
        self.assertNotIn("语音喊话", menus[-1].actions)
        m.command("语音喊话", 1600)
        self.assertIsNone(m.live)
        m.command("查看现场", 1700)
        self.assertEqual(m.live.flags, "VP")
        m.command("关闭值守", 1800)
        m.save_policy(m.access.policy.local(("回图", "连线", "喊话"), True))
        m.access = Access(self.home, CONFIG)
        m.apply_grants()
        m.command("语音喊话", 1900)
        self.assertEqual(m.live.purpose, "speak")

    def test_standby_scope_covers_pending_calibration_until_paused(self):
        m = self.monitor
        menus = []
        m.menu = menus.append
        m.save_policy(Policy(FEATURES, standby=True))
        m.command("开启值守", 1000)
        media = {"拍照", "查看现场", "语音喊话", "双向对讲"}
        self.assertTrue({"拍照", "看现场"}.issubset(menus[-1].actions))
        self.assertIn("更多", menus[-1].actions)
        m.command("更多", 1050)
        self.assertTrue(media.isdisjoint(menus[-1].actions))
        m.command("查看现场", 1100)
        m.command("拍照", 1200)
        self.assertEqual(m.request, 1200)
        self.assertNotIn("已设防", m.status())
        m.command("暂停待机", 1300)
        self.assertIsNone(m.request)
        self.assertTrue(self.lives[-1].stopped)
        self.assertIsNotNone(m.watch)
        m.command("状态", 1400)
        self.assertTrue(media.isdisjoint(menus[-1].actions))
        m.command("语音喊话", 1500)
        self.assertIsNone(m.live)
        self.assertIn("已暂停", self.sent[-1])
        m.command("恢复待机", 1600)
        m.command("双向对讲", 1700)
        self.assertEqual(m.live.purpose, "talk")
        m.command("暂停待机", 1800)
        self.assertTrue(self.lives[-1].stopped)
        m.watch.reference = (115, 0, 18)
        m.command("状态", 1900)
        self.assertTrue({"拍照", "看现场"}.issubset(menus[-1].actions))
        m.command("更多", 1950)
        self.assertTrue(media.isdisjoint(menus[-1].actions))

    def test_standby_photo_checks_age_after_camera_warmup_and_inference(self):
        now = 1000
        def capture(cam, source):
            nonlocal now
            now = 2040
            return sample(observed=1900)

        self.read.side_effect = capture
        self.monitor.command("拍照", now)
        self.monitor.step(lambda: now)
        self.photos.assert_called_once()
        self.assertEqual(self.monitor.last_photo["request_to_frame_ms"], 900)
        self.assertEqual(self.monitor.last_photo["process_ms"], 140)
        self.assertEqual(self.camera.closes, 1)

    def test_photo_rejects_expired_frame_after_slow_read_and_clock_rollback(self):
        for sent, completed in [(1000, 3050), (7000, 7010)]:
            with self.subTest(sent=sent):
                now = sent + 60
                def capture(cam, source):
                    nonlocal now
                    now = completed
                    return sample(observed=sent + 50)

                self.read.side_effect = capture
                self.monitor.command("拍照", sent)
                self.monitor.step(lambda: now)
                self.photos.assert_not_called()
                self.assertIn("画面过期或时钟不符", self.sent[-1])
                self.assertIsNone(self.monitor.request)
                self.assertEqual(self.camera.opens, self.camera.closes)

    def test_standby_photo_opens_captures_closes_then_sends(self):
        order = []
        self.photos.side_effect = lambda jpeg, permitted: order.append(
            ("photo", self.camera.opens, self.camera.closes, permitted()))
        self.monitor.command("拍照", 1000)
        self.assertEqual(self.monitor.request, 1000)
        self.assertEqual(self.camera.opens, 0)  # capture happens on the main loop
        self.monitor.step(lambda: 1100)
        self.assertEqual(self.photos.call_count, 1)
        jpeg, permitted = self.photos.call_args.args
        self.assertTrue(permitted())
        self.assertEqual(jpeg, b"\xff\xd8img\xff\xd9")
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(order, [("photo", 1, 1, True)])  # camera closed before hand-off
        self.assertIsNone(self.monitor.request)
        self.assertEqual(self.lease.enters, 1)
        self.assertEqual(self.lease.exits, 1)
        self.assertEqual(self.monitor.status(), "未设防 · 相机关闭")
        self.assertIsNotNone(self.monitor.last_photo["request_to_frame_ms"])
        # 5 second request interval remains
        self.monitor.command("拍照", 2000)
        self.assertIsNone(self.monitor.request)
        self.assertIn("请稍后", self.sent[-1])

    def test_person_candidate_stale_and_wrong_source_refuse_without_retry(self):
        self.monitor.command("拍照", 1000)
        self.read.return_value = sample(clear=False)
        self.monitor.step(lambda: 1100)
        self.photos.assert_not_called()
        self.assertIsNone(self.monitor.request)
        self.assertEqual(self.camera.closes, 1)
        self.assertIn("未发送图片", self.sent[-1])
        # next allowed request at >= 6000
        self.monitor.command("拍照", 6000)
        self.assertEqual(self.monitor.request, 6000)
        self.read.return_value = sample(observed=5950)  # older than request
        self.monitor.step(lambda: 6100)
        self.assertEqual(self.monitor.request, 6000)  # waits for a newer frame
        self.read.return_value = sample(observed=6050, source="other")
        self.monitor.step(lambda: 6100)
        self.photos.assert_not_called()
        self.assertIsNone(self.monitor.request)
        self.assertIn("无法确认画面来源", self.sent[-1])
        self.monitor.command("拍照", 12000)
        self.read.return_value = sample(observed=12050)  # captured after request but stale by check time
        self.monitor.step(lambda: 14500)
        self.photos.assert_not_called()
        self.assertIsNone(self.monitor.request)
        self.assertIn("画面过期", self.sent[-1])

    def test_photo_timeout_releases_camera_and_sends_nothing(self):
        self.monitor.command("拍照", 1000)
        self.monitor.step(lambda: 1000 + PHOTO_BUDGET_MS + 1)
        self.photos.assert_not_called()
        self.assertEqual(self.camera.opens, 0)
        self.assertIsNone(self.monitor.request)
        self.assertIn("拍照超时", self.sent[-1])

    def test_release_failure_blocks_photo_and_future_camera_opens(self):
        self.camera.release_error = True
        self.monitor.command("拍照", 1000)
        self.monitor.step(lambda: 1100)
        self.photos.assert_not_called()
        self.assertTrue(self.monitor.fault)
        self.assertIn("相机释放异常", self.sent[-1])
        self.assertIn("相机释放异常", self.monitor.status())
        self.monitor.command("拍照", 12000)
        self.monitor.step(lambda: 12100)
        self.assertEqual(self.camera.opens, 1)

    def test_standby_photo_requires_local_standby_grant_and_blocks_privacy(self):
        self.monitor.save_policy(Policy(("回图",), (), False, False, False))
        self.monitor.command("拍照", 1000)
        self.assertIsNone(self.monitor.request)
        self.assertIn("需在设备上首次允许待机使用", self.sent[-1])
        self.monitor.save_policy(Policy(("回图",), (), False, True, False))
        self.monitor.local_privacy()
        self.monitor.command("拍照", 12000)
        self.assertIsNone(self.monitor.request)
        self.assertEqual(self.camera.opens, 0)
        self.assertEqual(self.monitor.menu_epoch > 0, True)

    def test_pause_photo_cancels_pending_and_blocks_queued_upload(self):
        queued = []
        self.photos.side_effect = lambda jpeg, permitted: queued.append(permitted)
        self.monitor.command("拍照", 1000)
        self.monitor.step(lambda: 1100)
        self.assertEqual(len(queued), 1)
        self.assertTrue(queued[0]())
        self.monitor.save_policy(self.access.policy.remote("回图", True))
        self.assertFalse(queued[0]())
        self.monitor.command("拍照", 12000)
        self.assertIsNone(self.monitor.request)


class MediaSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.access = Access(Path(self.tmp.name), CONFIG)
        self.camera, self.lease = FakeCamera(), FakeLease()
        self.sent, self.photos, self.lives = [], Mock(), []
        self.read = Mock(return_value=sample(observed=1250))
        self.monitor = Monitor("cam1", self.camera.cm, self.read, self.sent.append,
                               photo=self.photos, live_factory=self._factory, menu=None,
                               access=self.access, lease=self.lease.cm)
        self.addCleanup(self.monitor.close)

    def _factory(self, notify, *, purpose="video", flags="V"):
        live = FakeLive(notify, purpose=purpose, flags=flags)
        self.lives.append(live)
        return live

    def test_standby_video_waits_for_claim_before_camera_then_releases(self):
        self.monitor.save_policy(Policy(("连线",), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        self.assertEqual(len(self.lives), 1)
        live = self.lives[0]
        self.assertEqual((live.purpose, live.flags), ("video", "V"))
        self.assertTrue(live.started_thread)
        self.assertEqual(self.camera.opens, 0)
        self.assertEqual(self.lease.enters, 1)
        self.monitor.step(lambda: 1100)  # invite waiting, no client
        self.assertEqual(self.camera.opens, 0)
        self.read.assert_not_called()
        # authenticated client claimed
        live.grant.used = True
        self.read.return_value = sample(observed=1250)
        self.monitor.step(lambda: 1300)
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(live.published, [b"\xff\xd8img\xff\xd9"])
        self.assertIn("只看视频", self.monitor.status())
        self.monitor.command("结束查看", 1400)
        self.assertTrue(live.stopped)
        self.assertIsNone(self.monitor.live)
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(self.lease.exits, 1)
        self.assertEqual(self.monitor.status(), "未设防 · 相机关闭")

    def test_photo_during_video_keeps_video_and_does_not_reopen_camera(self):
        self.monitor.session_for = lambda profile: self.camera.cm()
        self.monitor.save_policy(Policy(("回图", "连线"), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        live = self.lives[0]
        live.grant.used = True
        self.read.return_value = sample(observed=1050)
        self.monitor.step(lambda: 1100)
        self.assertEqual(self.camera.opens, 1)
        self.monitor.command("拍照", 1200)
        now = 1201
        def capture(cam, source):
            nonlocal now
            now = 1300
            return sample(observed=1250)
        self.read.side_effect = capture
        self.monitor.step(lambda: now)
        self.assertEqual(self.photos.call_count, 1)
        self.assertEqual(self.camera.opens, 1)
        self.assertFalse(live.stopped)
        self.assertEqual(len(live.published), 2)

    def test_arm_during_video_reuses_camera_and_disarm_stops_all(self):
        self.monitor.save_policy(Policy(("连线",), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        live = self.lives[0]
        live.grant.used = True
        self.monitor.step(lambda: 1100)
        self.assertEqual(self.camera.opens, 1)
        self.monitor.command("开启值守", 1200)
        self.assertIsNotNone(self.monitor.watch)
        self.assertEqual(self.camera.opens, 1)
        self.assertFalse(live.stopped)
        self.assertIsNone(self.monitor.watch.reference)
        self.assertNotIn("已设防", self.monitor.status())
        self.monitor.command("撤防", 1300)
        self.assertTrue(live.stopped)
        self.assertIsNone(self.monitor.watch)
        self.assertIsNone(self.monitor.live)
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(self.lease.exits, 1)

    def test_pausing_video_permission_ends_video_and_releases_camera(self):
        self.monitor.save_policy(Policy(("连线",), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        live = self.lives[0]
        live.grant.used = True
        self.monitor.step(lambda: 1100)
        self.monitor.command("暂停连线", 1200)
        self.assertTrue(live.stopped)
        self.assertIsNone(self.monitor.live)
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(self.lease.exits, 1)
        self.assertFalse(self.access.policy.enabled("连线"))
        self.assertFalse(self.access.policy.standby_enabled("连线"))

    def test_pausing_voice_keeps_video_but_removes_conversation_flags(self):
        self.monitor.save_policy(Policy(("连线", "喊话", "现场回话"), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        live = self.lives[0]
        self.assertEqual((live.purpose, live.flags), ("video", "VPS"))
        live.grant.used = True
        self.monitor.step(lambda: 1100)
        self.monitor.command("暂停现场回话", 1200)
        self.assertFalse(live.stopped)
        self.assertEqual(live.flags, "VP")
        self.assertIsNotNone(self.monitor.live)
        self.monitor.command("暂停喊话", 1300)
        self.assertEqual(live.flags, "V")
        self.assertFalse(live.stopped)
        self.monitor.command("暂停连线", 1400)
        self.assertTrue(live.stopped)
        self.assertEqual(self.camera.closes, 1)

    def test_invite_expiry_releases_lease_without_opening_camera(self):
        self.monitor.save_policy(Policy(("连线",), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        live = self.lives[0]
        live.closed.set()
        self.monitor.step(lambda: 1100)
        self.assertIsNone(self.monitor.live)
        self.assertEqual(self.camera.opens, 0)
        self.assertEqual(self.lease.enters, 1)
        self.assertEqual(self.lease.exits, 1)

    def test_second_media_request_is_refused_not_upgraded(self):
        self.monitor.save_policy(Policy(("连线", "喊话"), (), False, True, False))
        self.monitor.command("查看现场", 1000)
        self.monitor.command("语音喊话", 1100)
        self.assertEqual(len(self.lives), 1)
        self.assertIn("已有现场会话", self.sent[-1])
        self.monitor.command("双向对讲", 1200)
        self.assertEqual(len(self.lives), 1)

    def test_pure_speak_never_opens_camera_and_photo_during_voice_keeps_call(self):
        self.monitor.save_policy(Policy(("回图", "喊话"), (), False, True, False))
        self.monitor.command("语音喊话", 1000)
        self.assertEqual(len(self.lives), 1)
        live = self.lives[0]
        self.assertEqual((live.purpose, live.flags), ("speak", "P"))
        self.assertTrue(live.started_thread)
        self.assertEqual(self.camera.opens, 0)
        self.assertEqual(self.lease.enters, 1)
        self.monitor.step(lambda: 1100)
        self.read.assert_not_called()
        self.assertEqual(self.camera.opens, 0)
        self.monitor.command("拍照", 1200)
        self.read.return_value = sample(observed=1250)
        self.monitor.step(lambda: 1300)
        self.assertEqual(self.photos.call_count, 1)
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(self.camera.closes, 1)
        self.assertFalse(live.stopped)
        self.assertEqual(self.lease.enters, 1)  # shared marker was not re-acquired
        self.assertIn("语音连接中", self.monitor.status())
        self.monitor.command("结束通话", 1400)
        self.assertTrue(live.stopped)
        self.assertEqual(self.lease.exits, 1)

    def test_talk_requires_both_voice_grants_and_revocation_stops_audio(self):
        self.monitor.save_policy(Policy(("连线",), (), False, True, False))
        self.monitor.command("语音喊话", 1000)
        self.assertEqual(len(self.lives), 0)
        self.assertEqual(self.lease.enters, 0)
        self.assertIn("喊话", self.sent[-1])
        self.monitor.save_policy(Policy(("喊话", "现场回话"), (), False, True, False))
        self.monitor.command("双向对讲", 2000)
        self.assertEqual(len(self.lives), 1)
        live = self.lives[0]
        self.assertEqual((live.purpose, live.flags), ("talk", "PS"))
        self.assertEqual(self.camera.opens, 0)
        self.monitor.command("暂停现场回话", 2100)
        self.assertTrue(live.stopped)
        self.assertEqual(self.lease.exits, 1)

    def test_busy_marker_error_refuses_pure_voice_before_creating_thread(self):
        self.monitor.save_policy(Policy(("喊话",), (), False, True, False))

        @contextmanager
        def occupied():
            raise FileExistsError("busy")
        self.monitor.lease = occupied
        self.monitor.command("语音喊话", 1000)
        self.assertEqual(len(self.lives), 0)
        self.assertIn("占用标记", self.sent[-1])


class MenuAndOrderingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.access = Access(Path(self.tmp.name), CONFIG)
        self.menus, self.sent = [], []
        self.monitor = Monitor("cam1", None, Mock(), self.sent.append, photo=Mock(),
                               live_factory=lambda *a, **k: FakeLive(*a, **k), menu=self.menus.append,
                               access=self.access)
        self.addCleanup(self.monitor.close)
        self.monitor.save_policy(Policy(("回图", "连线", "喊话", "现场回话"), (), False, True, False))

    def test_edge_v3_menu_actions_and_privacy_minimal(self):
        self.monitor.show_status()
        menu = self.menus[-1]
        self.assertEqual(menu.version, "edge-v3")
        self.assertEqual(menu.actions, ("看现场", "拍照", "权限设置",
                                        "开启值守", "更多"))
        self.assertNotIn("状态", menu.actions)
        self.monitor.command("更多", 1100)
        self.assertTrue({"异常", "收起"}.issubset(self.menus[-1].actions))
        for removed in ("查看现场", "安卓直连", "语音喊话", "双向对讲", "现场演示",
                        "网页喊话", "拍照", "权限设置", "开启值守", "关闭值守", "全部停止"):
            self.assertNotIn(removed, self.menus[-1].actions)
        self.assertNotIn("状态", self.menus[-1].actions)
        self.monitor.command("收起", 1150)
        self.assertEqual(self.menus[-1].actions, menu.actions)
        self.assertIn("更新　", menu.summary)
        self.assertIn("授权　拍照·视频·喊话·现场回话", menu.summary)
        self.assertIn("可用　待机", menu.summary)
        self.assertIn("自动值守　关", menu.summary)
        self.assertNotIn("事件抓拍关", menu.summary)
        card = menu.card("code")
        self.assertEqual(card["elements"][0]["text"]["tag"], "lark_md")
        self.assertIn("**未设防 · 相机关闭**", card["elements"][0]["text"]["content"])
        self.assertIn("**授权**　拍照·视频·喊话·现场回话", card["elements"][0]["text"]["content"])
        self.assertEqual(card["elements"][-1]["tag"], "note")
        self.assertEqual(card["elements"][-1]["elements"][0]["content"],
                         "菜单有效 15 分钟 · 失效后发「状态」刷新")
        self.assertEqual(card["elements"][1]["actions"][0]["value"]["version"], "edge-v3")
        self.monitor.local_privacy()
        self.monitor.show_status()
        menu = self.menus[-1]
        self.assertEqual(menu.actions, ("状态",))
        self.assertIn("隐私模式", menu.summary)
        self.assertIn("请在设备上解除隐私模式", menu.summary)

    def test_old_card_start_rejected_but_stop_actions_always_allowed(self):
        self.monitor.show_status()
        from board.edge.service import Menu, SentMenu
        actions = ("拍照", "全部停止", "结束查看", "结束通话", "关闭值守", "状态")
        sent = Menu("fixture", actions, 7, "edge-v3")
        item = SentMenu(sent, "om_x", "code", 1, time.monotonic() + 900)
        commands = Commands(CONFIG, ":memory:", 900)
        self.addCleanup(commands.db.close)
        payload = json.loads(Path("examples/feishu/edge-action-v3.json").read_text("utf8"))
        payload["event"]["action"]["value"]["command"] = "拍照"
        payload["event"]["action"]["value"]["code"] = "code"
        payload["event"]["context"]["open_message_id"] = "om_x"
        payload["header"]["event_id"] = "evt_menu_old"
        self.assertEqual(commands.take(payload, 1200, sent=item, epoch=sent.epoch + 99), REFRESH_MENU)
        for index, command in enumerate(("全部停止", "结束查看", "结束通话", "关闭值守")):
            payload["event"]["action"]["value"]["command"] = command
            payload["header"]["event_id"] = "evt_" + command
            payload["header"]["create_time"] = str(1300 + index)
            self.assertEqual(commands.take(payload, 1400 + index, sent=item, epoch=sent.epoch + 99), command)

    def test_control_ordering_rejects_delayed_starts(self):
        commands = Commands(CONFIG, ":memory:", 900)
        self.addCleanup(commands.db.close)
        self.assertEqual(commands.take(message("开启值守", 1000), 1100), "开启值守")
        self.assertEqual(commands.take(message("全部停止", 2000), 2100), "全部停止")
        self.assertIsNone(commands.take(message("查看现场", 1500), 2200))
        self.assertIsNone(commands.take(message("拍照", 1500), 2200))
        self.assertEqual(commands.take(message("查看现场", 2300), 2400), "查看现场")
        self.assertEqual(commands.take(message("暂停回图", 3000), 3100), "权限设置")


class AccessMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.access = Access(self.home, CONFIG)
        self.binding = self.access.binding

    def write(self, data):
        self.access.path.write_text(json.dumps(data), encoding="utf8")
        self.access.path.chmod(0o600)

    def test_v1_migration_keeps_paused_scope_and_turns_standby_off(self):
        self.write(dict(version="edge-access-1", binding=self.binding,
                        allowed=["回图", "连线", "喊话"], paused=["连线"], privacy=False))
        migrated = Access(self.home, CONFIG)
        self.assertTrue(migrated.migrated)
        self.assertEqual(migrated.policy.allowed, ("回图", "连线", "喊话"))
        self.assertIn("喊话", migrated.policy.paused)
        self.assertFalse(migrated.policy.standby)
        self.assertFalse(migrated.policy.enabled("喊话"))
        self.assertFalse(migrated.policy.standby_enabled("回图"))
        # save writes edge-access-3 with explicit standby and web fields
        self.assertTrue(migrated.save(migrated.policy.local(("回图", "喊话"), True)))
        data = json.loads(self.access.path.read_text("utf8"))
        self.assertEqual(data["version"], "edge-access-3")
        self.assertFalse(data["web"])
        self.assertFalse(data["web_paused"])
        self.assertEqual(data["allowed"], ["回图", "喊话"])
        self.assertTrue(data["standby"])
        self.assertIn("喊话", data["paused"])
        reloaded = Access(self.home, CONFIG)
        self.assertFalse(reloaded.migrated)
        self.assertTrue(reloaded.policy.standby_enabled("回图"))
        # The old implied 喊话 pause survives local saving until the phone resumes it.
        self.assertFalse(reloaded.policy.standby_enabled("喊话"))
        resumed = reloaded.policy.remote("喊话", False)
        self.assertTrue(resumed.standby_enabled("喊话"))

    def test_policy_independence_and_validation(self):
        self.assertTrue(Policy(("喊话",)).enabled("喊话"))  # pure voice no longer requires video
        self.assertFalse(Policy(("连线",)).enabled("喊话"))
        with self.assertRaises(ValueError):
            Policy(("现场回话",))
        with self.assertRaises(ValueError):
            Policy(("回图",), (), False, False, True)
        policy = Policy(("回图",), (), False, True, False)
        paused = policy.remote_standby(True)
        self.assertFalse(paused.standby_enabled("回图"))
        revoked = paused.local(("回图",), False)
        self.assertFalse(revoked.standby)
        self.assertFalse(revoked.standby_paused)
        with self.assertRaises(PermissionError):
            revoked.remote_standby(False)
        self.assertTrue(policy.remote("回图", False).enabled("回图"))
        self.assertTrue(paused.remote("回图", True).enabled("回图") is False)

    def test_corrupt_wrong_binding_and_unknown_version_fail_closed(self):
        self.write(dict(version="edge-access-1", binding="other", allowed=["回图"],
                        paused=[], privacy=False))
        self.assertTrue(Access(self.home, CONFIG).policy.privacy)
        self.write(dict(version="edge-access-4", binding=self.binding, allowed=[],
                        paused=[], privacy=False))
        self.assertTrue(Access(self.home, CONFIG).policy.privacy)
        self.write(dict(version="edge-access-2", binding=self.binding, allowed=["回图"],
                        paused=[], privacy=False, standby=False, standby_paused=False))
        ok = Access(self.home, CONFIG)
        self.assertFalse(ok.policy.privacy)
        self.assertTrue(ok.policy.enabled("回图"))
        self.assertFalse(ok.policy.web_enabled)


if __name__ == "__main__":
    unittest.main()

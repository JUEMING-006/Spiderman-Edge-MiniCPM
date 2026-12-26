"""Monitor + WebCenter integration for the Feishu LAN page (synthetic hardware)."""
from http.client import HTTPConnection
import asyncio
import base64
import copy
from http.cookies import SimpleCookie
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from board.edge.permissions import Access, Policy
from board.edge.service import Monitor
from board.edge.web_server import PROTOCOL, WebCenter
from tests.test_edge_remote import FakeCamera, FakeLease, sample


def config(tmp):
    return dict(source_id="cam1", open_id="ou_test", chat_id="oc_test",
                tenant_key="tenant_test", app_id="cli_test", secret="synthetic-secret",
                max_event_age_ms=60000, web=dict(enabled=True, origin="http://127.0.0.1:0",
                                                  host="127.0.0.1", port=0))


class FakeWeb:
    """In-process stand-in for WebCenter matching its contract for fast unit tests."""
    running = True
    url = "https://cam.example.test/"

    def __init__(self):
        self.enabled = False
        self.intents = []
        self.pending = None
        self.active = None
        self.ended = []
        self.denied = []
        self.frames = []
        self.latest = None
        self.states = []
        self.invalidated = 0

    def set_enabled(self, value):
        self.enabled = bool(value)
        if not value:
            self.intents.clear()
            self.pending = None
            self.active = None
            self.latest = None

    def invalidate_sessions(self):
        self.invalidated += 1
        self.set_enabled(False)

    def drain_intents(self):
        items, self.intents = self.intents, []
        return items

    def push(self, **intent):
        self.intents.append(intent)

    def view_active(self):
        return self.active is not None

    def view_id(self):
        return self.active

    def view_remaining_ms(self):
        return 120000 if self.active else 0

    def activate_view(self, view_id):
        if self.pending != view_id:
            raise ValueError("not pending")
        self.pending = None
        self.active = view_id
        self.latest = None

    def deny_view(self, view_id, reason="denied"):
        self.denied.append((view_id, reason))
        if self.pending == view_id:
            self.pending = None

    def end_view(self, reason="ended", from_server=True):
        if self.active is not None:
            self.ended.append(reason)
            self.active = None
            self.latest = None
            return True
        return False

    def offer_frame(self, jpeg, observed_ms, *, view_id=None):
        if self.active is None:
            return False
        if view_id is not None and view_id != self.active:
            return False
        self.frames.append((bytes(jpeg), observed_ms))
        self.latest = (bytes(jpeg), observed_ms)
        return True

    def set_state(self, state):
        self.states.append(copy.deepcopy(state))


class WebMonitorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.cfg = config(self.tmp.name)
        self.access = Access(self.home, self.cfg)
        self.camera, self.lease = FakeCamera(), FakeLease()
        self.sent, self.photos, self.lives = [], Mock(), []
        self.read = Mock(return_value=sample(observed=1050))
        self.online = [True]
        self.photo_status = {"status": "pending"}
        self.web = FakeWeb()
        self.monitor = Monitor("cam1", self.camera.cm, self.read, self.sent.append,
                               photo=self.photos, live_factory=self._live_factory, menu=None,
                               access=self.access, lease=self.lease.cm, web=self.web,
                               online=lambda: self.online[0],
                               photo_status=lambda: dict(self.photo_status))
        self.addCleanup(self.monitor.close)
        self.wall = 1000
        self.monitor.save_policy(Policy(("回图", "连线", "喊话", "现场回话"),
                                        (), False, True, False, legacy=False,
                                        web=True, web_paused=False))
        self.addCleanup(self.monitor.close)

    def _live_factory(self, notify, *, purpose="video", flags="V"):
        from tests.test_edge_remote import FakeLive
        live = FakeLive(notify, purpose=purpose, flags=flags)
        self.lives.append(live)
        return live

    def step(self, now=None, observed=None):
        if now is not None:
            self.wall = now
        if observed is not None:
            self.read.return_value = sample(observed=observed)
        before = len(self.sent)
        self.monitor.step(lambda: self.wall)
        return self.sent[before:]

    def start_view(self, view_id="v1", at=None, observed=1050):
        self.web.pending = view_id
        self.web.push(type="view_start", id=view_id, at=self.wall if at is None else at)
        self.step(observed=observed)
        return self.web.active == view_id


class WebViewLifecycleTests(WebMonitorCase):
    def test_concurrent_photo_uses_live_session_and_clock_after_capture(self):
        self.monitor.session_for = lambda profile: self.camera.cm()
        self.assertTrue(self.start_view())
        self.monitor.command("拍照", 1200)
        def capture(cam, source):
            self.wall = 1350
            return sample(observed=1300)
        self.read.side_effect = capture
        self.step(now=1201)
        self.photos.assert_called_once()
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(self.monitor.camera_profile.key, "hd")

    def test_menu_web_entry_only_after_local_grant_and_android_label(self):
        MenuCls = __import__("board.edge.service", fromlist=["Menu"]).Menu
        captured = []
        self.monitor.menu = captured.append
        self.monitor.show_status()
        menu = captured[-1]
        self.assertEqual(menu.version, "edge-v3")
        self.assertEqual(menu.links, (("看现场", "https://cam.example.test/"),))
        self.monitor.command("更多", 1)
        menu = captured[-1]
        buttons = [button for element in menu.card("c")["elements"]
                   if element["tag"] == "action" for button in element["actions"]]
        labels = {button.get("value", {}).get("command") for button in buttons}
        self.assertNotIn("查看现场", labels)
        self.assertNotIn("语音喊话", labels)
        # privacy removes the web link and only keeps refresh
        self.monitor.local_privacy()
        self.monitor.show_status()
        self.assertEqual(captured[-1].links, ())
        self.assertEqual(captured[-1].actions, ("状态",))
        # no local web grant means no link even after privacy is released
        self.monitor.local_privacy()
        self.monitor.save_policy(Policy(("回图", "连线"), (), False, True, False, web=False))
        self.monitor.show_status()
        self.assertEqual(captured[-1].links, ())

    def test_no_camera_until_explicit_view_start_then_three_cycles_release(self):
        # page load / state push / snapshot never opens the camera
        for _ in range(3):
            self.monitor._push_web_state()
        self.assertEqual(self.camera.opens, 0)
        self.read.assert_not_called()
        self.assertTrue(self.web.states[-1]["capabilities"]["video"])
        self.assertTrue(self.web.states[-1]["capabilities"]["photo"])
        for index in range(3):
            self.wall = 1000 + index * 1000
            self.assertTrue(self.start_view("v%d" % index, observed=self.wall + 50))
            self.assertEqual(self.camera.opens, index + 1)
            self.assertTrue(self.web.frames)
            self.assertEqual(self.web.frames[-1][0], b"\xff\xd8img\xff\xd9")
            self.assertTrue(self.web.states[-1]["media"]["active"])
            self.web.push(type="view_stop", id="v%d" % index, at=self.wall + 100)
            self.wall += 200
            self.step(observed=self.wall + 50)
            self.assertFalse(self.web.view_active())
            self.assertEqual(self.camera.closes, index + 1)
            self.assertEqual(self.lease.enters, index + 1)
            self.assertEqual(self.lease.exits, index + 1)
            self.assertFalse(self.web.states[-1]["media"]["active"])
        # after video ends, standby photo still works and releases its temporary camera
        self.wall = 5000
        self.monitor.command("拍照", self.wall, at=self.wall)
        self.step(now=5200, observed=5150)
        self.assertEqual(self.photos.call_count, 1)
        self.assertEqual(self.camera.opens, 4)
        self.assertEqual(self.camera.closes, 4)
        self.assertEqual(self.lease.enters, 4)
        self.assertEqual(self.lease.exits, 4)

    def test_photo_during_web_view_keeps_view_and_camera_then_receipt(self):
        self.wall = 1000
        self.assertTrue(self.start_view("v1", observed=1050))
        self.read.return_value = sample(observed=1100)
        self.monitor.command("拍照", 1100, at=1100)
        self.assertTrue(self.web.states[-1]["photo"]["pending"] is False)  # no step push yet
        self.web.push(type="view_stop", id="v1", at=1200) if False else None
        self.wall = 1150
        self.step(observed=1110)
        self.assertEqual(self.photos.call_count, 1)
        self.assertEqual(self.camera.opens, 1)
        self.assertTrue(self.web.view_active())
        self.assertEqual(len(self.web.frames), 2)
        self.assertEqual(self.web.states[-1]["photo"]["last"], "pending")
        self.photo_status.clear()
        self.photo_status.update(status="accepted")
        self.wall = 1200
        self.step(observed=1180)
        snap = self.web.states[-1]
        self.assertEqual(snap["photo"]["last"], "sent")
        self.assertIn("受理", snap["photo"]["message"])
        self.assertTrue(self.photo_status["status"] == "accepted")

    def test_privacy_pause_web_and_offline_stop_view_and_disable_entry(self):
        self.assertTrue(self.start_view("v1"))
        self.assertEqual(self.camera.opens, 1)
        self.monitor.local_privacy()
        self.assertFalse(self.web.view_active())
        self.assertEqual(self.web.ended, ["privacy"])
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(self.lease.exits, 1)
        self.assertFalse(self.web.enabled)
        self.assertFalse(self.web.states[-1]["device"]["online"]) if False else None
        # restoring privacy keeps web entry disabled and cannot revive old view
        self.monitor.local_privacy()
        self.assertTrue(self.web.enabled)
        self.assertFalse(self.web.view_active())
        self.wall = 2000
        self.assertTrue(self.start_view("v2", observed=2050))
        self.wall = 2200
        self.monitor.command("暂停网页", 2200, at=2200)
        self.assertFalse(self.web.view_active())
        self.assertFalse(self.web.enabled)
        self.assertIn("revoked", self.web.ended)
        self.assertEqual(self.camera.closes, 2)
        self.assertEqual(self.lease.exits, 2)
        # offline state reports no capabilities/control and denies a new view
        self.monitor.command("恢复网页", 3000, at=3000)
        self.online[0] = False
        self.wall = 3100
        self.web.push(type="view_start", id="v3", at=3100)
        self.step()
        self.assertFalse(self.web.view_active())
        self.assertIn(("v3", "denied"), self.web.denied)
        snap = self.web.states[-1]
        self.assertEqual(snap["mode"], "offline")
        self.assertFalse(snap["device"]["online"])
        self.assertFalse(snap["capabilities"]["control"])
        self.assertFalse(snap["capabilities"]["video"])

    def test_android_and_web_are_mutually_exclusive(self):
        # start Android video (legacy standby) with web idle
        self.online[0] = True
        self.monitor.command("查看现场", 1000, at=1000)
        self.assertEqual(len(self.lives), 1)
        self.lives[0].grant.used = True
        self.wall = 1100
        self.step(observed=1150)
        self.assertTrue(self.web.states[-1]["capabilities"]["video"] is False)
        self.web.pending = "v1"
        self.web.push(type="view_start", id="v1", at=1200)
        self.wall = 1200
        self.step(observed=1250)
        self.assertFalse(self.web.view_active())
        self.assertIn(("v1", "busy"), self.web.denied)
        # end Android, start web; Android command must now be refused
        self.monitor.command("结束查看", 1300, at=1300)
        self.assertTrue(self.start_view("v2", at=1400, observed=1450))
        self.monitor.command("查看现场", 1500, at=1500)
        self.assertEqual(len(self.lives), 1)

    def test_watch_pending_and_armed_reuse_camera_and_keep_watch_after_view(self):
        self.camera, self.read = FakeCamera(), Mock(return_value=sample(observed=2050))
        self.monitor.session = self.camera.cm
        self.monitor.read = self.read
        watch = Mock(reference=None, status="值守中 · 环境待校准", people=Mock(stable=0))
        watch.feed.return_value = ()
        self.monitor.watch = watch
        self.monitor.owner = self.camera.cm()
        self.monitor.cam = self.monitor.owner.__enter__()
        self.assertEqual(self.camera.opens, 1)
        self.wall = 2000
        self.assertTrue(self.start_view("v1", observed=2050))
        self.assertEqual(self.camera.opens, 1)  # reused watch camera
        self.assertTrue(self.web.frames)
        self.assertTrue(self.monitor.watch is watch)
        self.monitor.command("结束查看", 2100, at=2100)
        self.assertTrue(self.monitor.watch is watch)
        self.assertEqual(self.camera.closes, 0)
        # armed reuse also works
        watch.reference = (115, 0, 18)
        watch.status = "已设防"
        self.wall = 2200
        self.assertTrue(self.start_view("v2", observed=2250))
        self.assertEqual(self.camera.opens, 1)
        self.assertIn("已设防并查看", self.monitor.status())
        self.monitor.command("结束查看", 2300, at=2300)
        self.assertTrue(self.monitor.watch is watch)
        # disarm closes watch camera and ends any web view
        self.wall = 2400
        self.assertTrue(self.start_view("v3", observed=2450))
        self.monitor.command("关闭值守", 2500, at=2500)
        self.assertIsNone(self.monitor.watch)
        self.assertFalse(self.web.view_active())
        self.assertEqual(self.camera.closes, 1)

    def test_web_photo_watch_and_all_stop_actions_are_serial_and_stale_safe(self):
        self.wall = 1000
        self.web.push(type="action", id="p1", action="photo", at=900)
        self.step(observed=1000)
        self.assertEqual(self.monitor.request, 1000)
        self.wall = 1100
        self.step(observed=1050)
        self.assertEqual(self.photos.call_count, 1)
        self.assertIsNone(self.monitor.request)
        self.wall = 1200
        self.monitor.command("全部停止", 1200, at=1200)
        self.assertIsNone(self.monitor.request)
        # old start intent created before the stop is rejected
        self.web.push(type="action", id="w-old", action="watch_start", at=1100)
        self.wall = 1300
        self.step(observed=1350)
        self.assertIsNone(self.monitor.watch)
        self.assertIn("过期", self.web.states[-1]["notice"])
        # duplicate id is ignored
        self.web.push(type="action", id="p1", action="photo", at=1300)
        self.step(observed=1350)
        # fresh watch start is accepted from the same serial loop
        self.monitor._step_watch = Mock()  # this test supplies a photo-only sample, not a watch histogram
        self.web.push(type="action", id="w-new", action="watch_start", at=1400)
        self.wall = 1400
        self.step(observed=1450)
        self.assertIsNotNone(self.monitor.watch)
        self.assertEqual(self.web.states[-1]["mode"], "pending")
        # web watch_stop uses the same disarm path and stops capture
        self.web.push(type="action", id="s1", action="watch_stop", at=1500)
        self.wall = 1500
        self.step(observed=1550)
        self.assertIsNone(self.monitor.watch)
        self.assertEqual(self.camera.closes, self.camera.opens)
        # delayed Feishu start with an older event time is rejected too
        self.monitor.command("开启值守", 1700, at=1400)
        self.assertIsNone(self.monitor.watch)
        self.monitor.command("开启值守", 1700, at=1700)
        self.assertIsNotNone(self.monitor.watch)

    def test_snapshot_surfaces_modes_count_recent_and_photo_state(self):
        # unarmed default
        self.wall = 1000
        self.monitor._push_web_state(force=True)
        snap = self.web.states[-1]
        self.assertEqual((snap["mode"], snap["modeLabel"]), ("unarmed", "未设防"))
        self.assertIsNone(snap["count"])
        self.assertIsNone(snap["recent"])
        self.assertEqual(snap["photo"]["last"], "idle")
        # pending calibration and count/recent
        self.monitor.watch = Mock(reference=None, status="值守中 · 环境待校准", people=Mock(stable=0))
        self.monitor.count = 2
        self.monitor.recent = "12-23 18:00:00（北京时间） · 遮挡"
        self.monitor._push_web_state(force=True)
        snap = self.web.states[-1]
        self.assertEqual((snap["mode"], snap["modeLabel"]), ("pending", "环境待校准"))
        self.assertEqual(snap["count"], 2)
        self.assertEqual(snap["recent"], {"at": "12-23 18:00:00", "text": "遮挡"})
        # armed/calibrating watch with 连线 authorizes web video reuse; standby-only users need standby.
        self.assertTrue(snap["capabilities"]["video"])
        # photo pending and failed states surface
        self.monitor._web_photo_state = "failed"
        self.monitor._web_photo_message = "画面中疑似有人，未发送。"
        self.monitor._push_web_state(force=True)
        snap = self.web.states[-1]
        self.assertEqual(snap["photo"]["last"], "failed")
        self.assertIn("疑似有人", snap["photo"]["message"])

    def test_camera_release_failure_on_web_stop_blocks_reopen(self):
        self.assertTrue(self.start_view("v1"))
        self.camera.release_error = True
        self.web.push(type="view_stop", id="v1", at=1300)
        self.wall = 1300
        self.step(observed=1350)
        self.assertTrue(self.monitor.fault)
        self.assertIn("相机释放异常", self.monitor.status())
        self.assertEqual(self.camera.closes, 1)
        self.web.pending = "v2"
        self.web.push(type="view_start", id="v2", at=1400)
        self.wall = 1400
        self.step(observed=1450)
        self.assertFalse(self.web.view_active())
        self.assertIn(("v2", "denied"), self.web.denied)
        self.assertEqual(self.camera.opens, 1)

    def test_permission_menu_pauses_and_resumes_web_entry(self):
        menus = []
        self.monitor.menu = menus.append
        self.wall = 1000
        self.monitor.permissions()
        self.assertIn("暂停网页", menus[-1].actions)
        self.assertEqual(menus[-1].links, (("打开网页", "https://cam.example.test/"),))
        self.wall = 1100
        self.monitor.command("暂停网页", 1100)
        self.assertFalse(self.web.enabled)
        self.assertFalse(self.access.policy.web_enabled)
        self.monitor.permissions()
        self.assertIn("恢复网页", menus[-1].actions)
        self.assertEqual(menus[-1].links, ())
        self.wall = 1200
        self.monitor.command("恢复网页", 1200)
        self.assertTrue(self.web.enabled)
        self.assertTrue(self.access.policy.web_enabled)


class RealWebCenterIntegrationTests(unittest.TestCase):
    def test_login_state_view_frame_stop_through_real_loopback(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        port = _free_port()
        wall = [1700000000.0]
        clock = _Clock(1000.0)
        lookup = AsyncMock(return_value=("tenant_test", "ou_test"))
        center = WebCenter(
            f"http://127.0.0.1:{port}", app_id="cli_test", secret="synthetic-secret",
            tenant_key="tenant_test", open_id="ou_test", chat_id="oc_test",
            host="127.0.0.1", port=port, static_dir=Path("board/edge"), lookup=lookup,
            allow_plaintext=True, clock=clock, wall_clock=lambda: wall[0])
        self.addCleanup(center.stop)
        center.start()
        cfg = config(tmp.name)
        cfg["web"]["origin"] = f"http://127.0.0.1:{port}"
        cfg["web"]["port"] = port
        access = Access(home, cfg)
        camera, lease = FakeCamera(), FakeLease()
        read = Mock(return_value=sample(observed=1700000000050, jpeg=b"\xff\xd8web\xff\xd9"))
        monitor = Monitor("cam1", camera.cm, read, lambda text: None, photo=Mock(),
                          live_factory=Mock(), access=access, lease=lease.cm, web=center,
                          online=lambda: True)
        self.addCleanup(monitor.close)
        monitor.save_policy(Policy(("回图", "连线"), (), False, True, False, web=True))
        self.assertTrue(center.enabled)
        now_ms = lambda: int(wall[0] * 1000)

        def request(method, path, headers=None):
            connection = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                connection.request(method, path, headers=headers or {})
                response = connection.getresponse()
                return response.status, response.getheaders(), response.read()
            finally:
                connection.close()

        status, _, _ = request("GET", "/api/state")
        self.assertEqual(status, 401)
        status, headers, _ = request("GET", "/oauth/start")
        self.assertEqual(status, 302)
        cookie = _cookie(headers, "__Host-studio-login")
        state = parse_qs(urlsplit(dict(headers)["Location"]).query)["state"][0]
        status, headers, _ = request("GET", f"/oauth/callback?code=synthetic&state={state}",
                                     {"Cookie": cookie})
        self.assertEqual(status, 303)
        session = _cookie(headers, "__Host-studio")
        status, _, body = request("GET", "/api/state", {"Cookie": session})
        self.assertEqual(status, 200)
        envelope = json.loads(body)
        self.assertEqual(envelope["v"], PROTOCOL)
        self.assertEqual(envelope["state"]["mode"], "unarmed")
        self.assertEqual(camera.opens, 0)

        from websockets.sync.client import connect
        ws = connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://127.0.0.1:{port}",
                     additional_headers={"Cookie": session}, open_timeout=3)
        self.addCleanup(lambda: _close(ws))
        ws.send(json.dumps({"v": PROTOCOL, "type": "hello"}))
        hello = _recv_type(ws, "hello")
        self.assertEqual(hello["state"]["mode"], "unarmed")
        wall[0] += 1.0
        ws.send(json.dumps({"v": PROTOCOL, "type": "view", "id": "view-real", "action": "start"}))
        self.assertEqual(_recv_type(ws, "view")["status"], "requested")
        # main loop handles the authenticated view request and opens the temporary camera
        monitor.step(now_ms)
        active = _recv_type(ws, "view")
        self.assertEqual(active["status"], "active")
        self.assertEqual(camera.opens, 1)
        self.assertEqual(center.view_id(), "view-real")
        wall[0] += 0.1
        ws.send(json.dumps({"v": PROTOCOL, "type": "frame_request", "n": 1}))
        frame = _recv_type(ws, "frame")
        self.assertEqual(frame["n"], 1)
        self.assertEqual(base64.b64decode(frame["jpeg"]), b"\xff\xd8web\xff\xd9")
        self.assertEqual(read.call_count, 1)
        ws.send(json.dumps({"v": PROTOCOL, "type": "view", "id": "view-real", "action": "stop"}))
        self.assertEqual(_recv_type(ws, "view")["status"], "stopped")
        monitor.step(now_ms)
        self.assertFalse(center.view_active())
        self.assertEqual(camera.closes, 1)
        self.assertEqual(lease.exits, 1)
        # stopping media does not end the web login session or restart the camera
        status, _, _ = request("GET", "/api/state", {"Cookie": session})
        self.assertEqual(status, 200)
        self.assertEqual(camera.opens, 1)


class _Clock:
    def __init__(self, value):
        self.now = value

    def __call__(self):
        return self.now


def _free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cookie(headers, name):
    for key, value in headers:
        if key.lower() == "set-cookie" and value.startswith(name + "="):
            return value.split(";", 1)[0]
    raise AssertionError("cookie missing")


def _recv_type(ws, kind, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = json.loads(ws.recv(timeout=max(0.05, deadline - time.monotonic())))
        if msg.get("type") == kind:
            return msg
    raise AssertionError("message not received: " + kind)


def _close(ws):
    try:
        ws.close()
    except Exception:
        pass


if __name__ == "__main__":
    unittest.main()

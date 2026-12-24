import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
import unittest

from spiderman.app.heartbeat import Monitor
from spiderman.app.intercom import Grant, Intercom
from spiderman.mocks.intercom import Meter
from spiderman.notifications.watch_card import watch_card


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.grant = Grant(clock=lambda: self.now)
        self.talk = Intercom(self.grant, Meter())

    def test_card_link_requires_grant_no_credentials_or_reuse(self):
        def card(origin):
            return watch_card("模拟", "测试", "R1234abcd", viewer=(origin, self.grant))
        for url in ("http://example.org", "https://user:pass@example.org", "https://example.org/?key=test"):
            with self.assertRaises(ValueError):
                card(url)
        link = card("https://example.org")["elements"][1]["actions"][-1]["url"]
        self.assertEqual(link.split("#")[0], "https://example.org/")
        with self.assertRaises(PermissionError):
            self.grant.claim("invalid")
        self.grant.claim(link.split("#")[1])
        with self.assertRaises(PermissionError):
            self.grant.claim(self.grant.token)
        with self.assertRaises(ValueError):
            card("https://example.org")

    def test_half_duplex_release_timeout_revoke_and_no_replay(self):
        self.assertIsNone(self.talk.start("phone"))
        self.grant.claim(self.grant.token)
        turn = self.talk.start("phone")
        self.assertTrue(self.talk.feed(turn, "phone", bytes(640)))
        self.assertTrue(self.talk.speaker.playing)
        self.assertIsNone(self.talk.start("site"))
        self.talk.stop()
        self.assertFalse(self.talk.speaker.playing)
        self.assertFalse(self.talk.feed(turn, "phone", bytes(640)))
        other = self.talk.start("site")
        self.assertTrue(self.talk.feed(other, "site", bytes(640)))
        self.assertFalse(self.talk.feed(other, "phone", bytes(640)))
        self.now += .61
        self.talk.tick()
        self.assertIsNone(self.talk.direction)
        new = self.talk.start("phone")
        self.assertFalse(self.talk.feed(turn, "phone", bytes(640)))
        self.assertFalse(self.talk.feed(new, "phone", bytes(3201)))
        self.assertTrue(self.talk.feed(new, "phone", bytes(640)))
        self.grant.revoke()
        self.talk.tick()
        self.assertFalse(self.talk.speaker.playing)
        self.assertIsNone(self.talk.start("phone"))

    def test_expiry_and_speech_limit(self):
        self.grant.claim(self.grant.token)
        turn = self.talk.start("phone")
        for step in range(20):
            self.now = step*.5
            self.assertTrue(self.talk.feed(turn, "phone", bytes(640)))
        self.now = 10
        self.assertFalse(self.talk.feed(turn, "phone", bytes(640)))
        self.now = 120
        self.assertIsNone(self.talk.start("site"))


class HeartbeatTests(unittest.TestCase):
    def test_stall_and_loss_are_separate_and_only_reported_once(self):
        m = Monitor()
        event = json.loads(Path("examples/pineacam/heartbeat-v1.json").read_text())
        self.assertIsNone(m.accept(event, 12000))
        for t in (22000, 32000):
            self.assertIsNone(m.accept(dict(event, sent=t), t))
        self.assertEqual(m.tick(41750), "画面中断")
        self.assertIsNone(m.tick(61999))
        self.assertEqual(m.tick(62000), "心跳失联")
        self.assertIsNone(m.tick(82000))
        self.assertIn("历史", m.accept(dict(event, sent=83000), 83000))
        self.assertEqual(m.frame, 11750)
        self.assertIn("画面恢复", m.accept(dict(event, sent=93000, frame=92500), 93000))
        for bad in (dict(event, sent=93000), dict(event, sent=103000, frame=104000),
                    dict(event, sent=103000, jpeg="data"), dict(event, sent=103000, version="wrong")):
            with self.assertRaises(ValueError):
                m.accept(bad, 103000)


@unittest.skipUnless(find_spec("aiohttp") and find_spec("aiortc") and find_spec("PIL"), "optional media")
class WebTests(unittest.IsolatedAsyncioTestCase):
    async def test_loopback_heartbeat_only_accepts_authenticated_timestamps(self):
        from aiohttp.test_utils import TestClient, TestServer
        from spiderman.app.heartbeat import application, now_ms
        async with TestClient(TestServer(application("local-test"))) as client:
            body = dict(version="heartbeat-v1", sent=now_ms(), frame=None)
            self.assertEqual((await client.post("/heartbeat", json=body)).status, 403)
            for expected in (204, 400):
                resp = await client.post("/heartbeat", json=body, headers={"Authorization": "Bearer local-test"})
                self.assertEqual(resp.status, expected)

    async def test_webrtc_frame_and_live_speech_without_camera_or_mic(self):
        from aiortc import RTCPeerConnection, RTCConfiguration, RTCSessionDescription
        from aiohttp.test_utils import TestClient, TestServer
        from spiderman.app.media_demo import Demo
        demo = Demo()
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.addAsyncCleanup(pc.close)
        pc.addTransceiver("video", direction="recvonly")
        control = pc.createDataChannel("intercom-v1")
        queue = asyncio.Queue()
        control.on("message", queue.put_nowait)
        async with TestClient(TestServer(demo.application())) as client, asyncio.timeout(15):
            self.assertEqual((await client.post("/offer")).status, 403)
            await pc.setLocalDescription(await pc.createOffer())
            auth = {"Authorization": "Bearer "+demo.grant.token}
            resp = await client.post("/offer", headers=auth, json={"sdp": pc.localDescription.sdp})
            self.assertEqual(resp.status, 200)
            self.assertEqual((await client.post("/offer", headers=auth)).status, 403)
            await pc.setRemoteDescription(RTCSessionDescription(**await resp.json()))
            track = pc.getReceivers()[0].track
            first = await track.recv()
            self.assertEqual((first.width, first.height), (640, 480))
            self.assertGreater((await track.recv()).pts, first.pts)
            control.send("talk")
            self.assertEqual(await queue.get(), "talk:1")
            control.send((1).to_bytes(4, "big")+bytes(640))
            self.assertEqual(await queue.get(), "samples:320")
            control.send("release")
            self.assertEqual(await queue.get(), "idle")
            self.assertFalse(demo.talk.speaker.playing)
            control.send("simulate-reply")
            self.assertEqual(await queue.get(), "reply")
            self.assertEqual(len(await queue.get()), 640)
            demo.grant.revoke()
            await asyncio.sleep(.3)
            self.assertEqual(demo.peer.connectionState, "closed")

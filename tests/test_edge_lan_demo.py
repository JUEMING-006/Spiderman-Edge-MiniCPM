"""Real loopback HTTP and synthetic frames. No network device or Feishu account."""
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import time
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from board.edge.permissions import Access, Policy
from board.edge.recording import RecordingArtifact, RecordingController
from board.edge.lan_demo import LanDemo
from board.edge.lan_voice import AUDIO_TRANSPORT, H5Signer, pcm
from board.edge.service import Commands, Link, Monitor
from board.edge.command_agent import AgentAction
from spiderman.notifications.feishu_output import Receipt
from tests.test_edge_remote import CONFIG, FakeCamera, FakeLease, message, sample


class FakeRecordingBackend:
    def __init__(self, folder):
        self.path = Path(folder) / "recording.mp4"
        self.started = []
        self.cancelled = 0
        self.finished = 0
        self.cleaned = 0

    def start(self, *, duration_ms):
        self.started.append(duration_ms)

    def finish(self):
        self.finished += 1
        self.path.write_bytes(b"\x00\x00\x00\x18ftypmp42synthetic-recording")
        return RecordingArtifact(
            path=self.path, duration_ms=3000, size_bytes=self.path.stat().st_size,
            has_video=True, has_audio=True,
        )

    def cancel(self):
        self.cancelled += 1
        self.path.unlink(missing_ok=True)

    def cleanup(self, path):
        if Path(path) != self.path:
            raise ValueError("foreign recording path")
        self.cleaned += 1
        self.path.unlink(missing_ok=True)


class DemoTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wifi = patch("board.edge.live.wifi_address", return_value="127.0.0.1")
        wifi.start()
        self.addCleanup(wifi.stop)
        # Keep browser checks and concurrent test runs on separate loopback ports.
        port = patch("board.edge.lan_demo.VOICE_PORT", 0)
        port.start()
        self.addCleanup(port.stop)
        self.cam, self.lease = FakeCamera(), FakeLease()
        self.link = Link(CONFIG["chat_id"])
        self.link.output = Mock(disconnects=0, reconnected_at=0)
        self.link.output.send_text.return_value = Receipt("accepted", "om_pin")
        self.link.output.send_card.return_value = Receipt("accepted", "om_card")
        self.commands = Commands(CONFIG, ":memory:", 1)
        self.addCleanup(self.commands.db.close)
        self.m = Monitor("cam1", self.cam.cm, Mock(return_value=sample()), self.link.send,
                         photo=Mock(), live_factory=Mock(), lease=self.lease.cm,
                         access=Access(Path(tmp.name), CONFIG))
        self.addCleanup(self.m.close)
        self.policy = Policy(allowed=("连线",), standby=True, web=True)
        self.m.save_policy(self.policy)

    def start(self, action="现场演示"):
        self.link.receive(message(action))
        self.link.poll(self.commands, self.m, 1100)
        self.demo = self.m.live
        self.link.deliver_one(*self.link.outbox.get_nowait())
        card = self.link.output.send_card.call_args.args[1]
        self.assertIn(self.demo.view_url, str(card))
        self.assertEqual(self.demo.view_url, self.demo.url + "#" + self.demo.pin)
        self.assertNotIn(self.demo.pin, str(card).replace(self.demo.view_url, ""))
        self.link.output.send_text.assert_not_called()

    def http(self, op="", key="", origin=None, after="0", turn="1", body=None):
        c = HTTPConnection(self.demo.host, timeout=2)
        try:
            c.request("POST" if op else "GET", self.demo.path+op, body=body, headers={
                "Origin": origin or self.demo.origin, "X-Viewer": key, "X-After": after, "X-Turn": turn})
            r = c.getresponse()
            return r.status, r.read(), r.headers
        finally:
            c.close()

    def viewing(self, action="现场演示"):
        self.start(action)
        self.assertEqual(self.http()[0], 200)
        pin = self.demo.pin
        self.assertEqual(self.http("claim", pin, "http://invalid.example")[0], 403)
        status, key, _ = self.http("claim", pin)
        self.assertEqual(status, 200)
        self.assertEqual(self.http("claim", pin)[0], 403)
        self.assertEqual(self.http("frame", "bad")[0], 403)
        self.m.step(lambda: 1100)
        self.assertEqual(self.cam.opens, 0)
        self.key = key.decode()
        self.assertEqual(self.http("frame", self.key)[0], 204)
        self.m.step(lambda: 1200)
        self.assertEqual(self.cam.opens, 1)

    def released(self):
        self.m.step(lambda: 1300)
        self.assertIsNone(self.m.live)
        self.assertIsNone(self.demo.jpeg)
        self.assertEqual(self.cam.closes, 1)
        self.assertEqual(self.lease.exits, 1)
        self.m.live_factory.assert_not_called()
        self.m.photo.assert_not_called()

    def test_view_stop_and_single_use(self):
        self.viewing()
        status, data, headers = self.http("frame", self.key)
        self.assertEqual((status, data), (200, sample().jpeg))
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(self.http("frame", self.key, after=headers["X-Frame"])[0], 204)
        self.assertEqual(self.demo.request("frame", "127.0.0.2", self.key, "")[0], 403)
        self.m.command("开启值守", 1201)
        self.m.command("拍照", 1202)
        self.assertIsNone(self.m.watch)
        self.assertIsNone(self.m.request)
        self.assertEqual(self.http("stop", self.key)[0], 204)
        self.released()

    def test_silent_disconnection(self):
        self.viewing()
        self.demo.last_pull -= 5
        self.released()

    def test_unclaimed_invitation_expires(self):
        self.start()
        self.demo.deadline = time.monotonic()-1
        self.m.step(lambda: 1200)
        self.assertIsNone(self.m.live)
        self.assertEqual(self.cam.opens, 0)

    def test_claimed_view_has_no_fixed_wall_clock_limit(self):
        self.viewing()
        self.demo.deadline = time.monotonic()-1
        self.m.step(lambda: 1300)
        self.assertIs(self.m.live, self.demo)
        status, data, headers = self.http("frame", self.key)
        self.assertEqual((status, data), (200, sample().jpeg))
        self.assertEqual(headers["X-View-Mode"], "heartbeat")
        self.assertEqual(self.http("stop", self.key)[0], 204)
        self.released()

    def test_live_quality_switch_waits_for_new_frame_and_rejects_late_old_frame(self):
        self.m.session_for = lambda profile: self.cam.cm()
        self.viewing()
        self.assertEqual(self.http("quality", "bad", body=b"fhd")[0], 403)
        self.assertEqual(self.http("quality", self.key, body=b"8k")[0], 422)
        self.assertEqual(self.http("quality", self.key, body=b"fhd")[0], 200)
        self.assertEqual(self.http("frame", self.key)[0], 204)
        self.demo.publish(b"late HD", "hd")
        self.assertEqual(self.http("frame", self.key)[0], 204)
        self.m.step(lambda: 1250)
        self.assertEqual(self.m.camera_profile.key, "fhd")
        status, _, headers = self.http("frame", self.key)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Quality"], "fhd")
        self.assertEqual(self.http("stop", self.key)[0], 204)
        self.m.step(lambda: 1300)
        self.assertIsNone(self.m.live)
        self.assertEqual((self.cam.opens, self.cam.closes), (2, 2))

    def test_live_camera_failure_does_not_claim_a_busy_marker(self):
        self.m.send = Mock()
        self.m._open_camera = Mock(side_effect=OSError("unsupported"))
        self.m._start_demo()
        demo = self.m.live
        self.demo = demo
        status, key, _ = self.http("claim", demo.pin)
        self.assertEqual(status, 200)
        self.assertEqual(self.http("frame", key.decode())[0], 204)
        self.m.step(lambda: 1100)
        messages = [call.args[0] for call in self.m.send.call_args_list
                    if call.args and isinstance(call.args[0], str)]
        self.assertTrue(
            any("相机启动失败，请检查设备。" in message for message in messages),
            messages,
        )
        self.assertFalse(any("占用" in message for message in messages))

    def test_watch_locks_hd_and_does_not_reopen_the_camera(self):
        self.m.command("开启值守", 1000)
        self.m._start_demo()
        self.demo = self.m.live
        status, key, headers = self.http("claim", self.demo.pin)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Quality-Locked"], "1")
        token = key.decode()
        self.assertEqual(self.http("frame", token)[0], 204)
        self.assertEqual(self.http("quality", token, body=b"fhd")[0], 409)
        self.assertEqual(self.demo.quality, "hd")
        self.assertEqual(self.cam.opens, 1)

    def test_live_fhd_can_deliver_a_large_bounded_frame(self):
        self.viewing()
        self.assertEqual(self.http("quality", self.key, body=b"fhd")[0], 200)
        data = b"x" * (1024 * 1024 + 1)
        self.demo.publish(data, "fhd")
        status, received, headers = self.http("frame", self.key)
        self.assertEqual((status, len(received)), (200, len(data)))
        self.assertEqual(headers["X-Quality"], "fhd")
        self.demo.publish(b"x" * (2 * 1024 * 1024 + 1), "fhd")
        self.assertEqual(self.http("frame", self.key, after=headers["X-Frame"])[0], 204)

    def test_person_frames_keep_live_view_running(self):
        self.viewing()
        before = self.demo.seq
        self.m.read.return_value = sample(person_candidate=True)
        self.m.step(lambda: 1250)
        self.assertIs(self.m.live, self.demo)
        self.assertGreater(self.demo.seq, before)
        status, data, _ = self.http("frame", self.key)
        self.assertEqual(status, 200)
        self.assertEqual(data, sample(person_candidate=True).jpeg)
        self.m.read.return_value = sample(person_candidate=True, people_available=False)
        self.m.step(lambda: 1300)
        self.assertIs(self.m.live, self.demo)

    def test_revoke(self):
        self.viewing()
        self.m.save_policy(self.policy.remote_web(True))
        self.released()

    def test_three_bad_codes_stop_without_camera(self):
        self.start()
        for _ in range(3):
            self.assertEqual(self.http("claim", "wrong")[0], 403)
        self.m.step(lambda: 1200)
        self.assertIsNone(self.m.live)
        self.assertEqual(self.cam.opens, 0)

    def test_grants_and_original_chat_required(self):
        self.link.receive(message("现场演示", actor="ou_other"))
        self.link.poll(self.commands, self.m, 1100)
        self.assertIsNone(self.m.live)
        for policy in (Policy(allowed=("连线",), standby=True), Policy(web=True, standby=True),
                       Policy(allowed=("连线",), web=True)):
            self.m.save_policy(policy)
            self.m.command("现场演示", 1200)
            self.assertIsNone(self.m.live)

    @patch("tools.install_edge.h5_sdk", return_value=b"fixture")
    def test_default_release_excludes_plaintext_page(self, sdk):
        from tools.install_edge import package
        for opt in (False, True):
            with ZipFile(BytesIO(package(lan_demo=opt))) as z:
                self.assertEqual("lan_demo.html" in z.namelist(), opt)
                self.assertEqual("lan_recording.js" in z.namelist(), opt)
                self.assertEqual("lan_voice.js" in z.namelist(), opt)
                self.assertEqual("h5-sdk.js" in z.namelist(), opt)
        sdk.assert_called_once()

    def test_video_never_enables_recording(self):
        self.m.signer = Mock()
        self.m.command("网页喊话", 1000)
        self.assertIsNone(self.m.live)
        self.link.outbox.get_nowait()
        self.viewing()
        self.assertEqual(self.http("config", self.key)[0], 404)
        self.assertEqual(self.http("talk", self.key)[0], 404)
        self.m.signer.sign.assert_not_called()

    def test_video_page_loads_feishu_web_meta_sdk_before_claim(self):
        original = Path.read_bytes
        with patch.object(Path, "read_bytes",
                          lambda p: b"fixture-sdk" if p.name == "h5-sdk.js" else original(p)):
            self.start()
        status, page, headers = self.http()
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertLess(page.index(b'name="showBottomNavBar"'), page.index(b'src="h5-sdk.js"'))
        c = HTTPConnection(self.demo.host, timeout=2)
        try:
            c.request("GET", self.demo.path + "h5-sdk.js")
            response = c.getresponse()
            self.assertEqual((response.status, response.read()), (200, b"fixture-sdk"))
        finally:
            c.close()

    def test_quick_view_opens_one_page_with_authorized_voice_toggle(self):
        self.m.signer = Mock()
        self.m.save_policy(Policy(allowed=("连线", "喊话"), standby=True, web=True))
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda p: b"fixture" if p.name == "h5-sdk.js" else original(p)):
            self.m.command("看现场", 1000)
        demo = self.m.live
        self.assertIsNotNone(demo)
        self.assertIs(demo.signer, self.m.signer)
        self.assertIn("松果 CAM · 看现场", str(demo.card()))
        self.assertIn(demo.view_url, str(demo.card()))
        self.assertIn("无需输入验证码", str(demo.card()))
        script = Path("board/edge/lan_voice.js").read_text("utf-8")
        for text in ("听现场", "停止听现场", "开始说话", "暂停说话",
                     "listenButton.onclick", "speakButton.onclick",
                     "X-Full-Duplex", AUDIO_TRANSPORT):
            self.assertIn(text, script)
        self.assertIn("queue.push(part.slice())", script)
        self.assertIn("pcmFromFrame", script)
        self.assertIn("pump(speakTurn)", script)
        self.assertNotIn("按住说话", script)
        self.assertNotIn("松开停止", script)
        page = Path("board/edge/lan_demo.html").read_text("utf-8")
        self.assertIn("location.hash.slice(1)", page)
        self.assertIn("begin(directCode)", page)
        self.assertIn('id="warn"', page)
        self.assertIn('fetch("alarm"', page)
        self.assertIn('id="volDown"', page)
        self.assertIn('fetch("volume"', page)
        self.assertIn('<meta name="showBottomNavBar" content="false" lk-config>', page)
        self.assertIn('<meta name="navBgColor" content="F4F1E9,F4F1E9" lk-config>', page)
        self.assertIn('id="voiceSlot"', page)
        self.assertIn('id="recordSlot"', page)
        self.assertIn('id="recordStart"', page)
        self.assertIn("window.prepareRecording", page)
        self.assertIn('id="listenButton"', page)
        self.assertIn('id="speakButton"', page)
        self.assertIn('data-quality="sd"', page)
        self.assertIn('data-quality="hd"', page)
        self.assertIn('data-quality="fhd"', page)
        self.assertIn('fetch("quality"', page)
        self.assertIn("min-height:100dvh", page)
        self.assertIn("@media(max-height:720px)", page)
        self.assertLess(page.index('name="showBottomNavBar"'), page.index('src="h5-sdk.js"'))
        self.assertEqual(demo.server.daemon_threads, True)
        self.assertEqual(demo.server.RequestHandlerClass.protocol_version, "HTTP/1.1")

    @patch("board.edge.live.Audio")
    def test_speaker_only_while_pressed(self, audio):
        import threading
        received = threading.Event()
        audio.return_value.write.side_effect = lambda b: received.set()
        self.m.save_policy(Policy(allowed=("连线","喊话"), standby=True, web=True))
        self.m.signer = H5Signer({"app_id":"app_fixture","secret":"local_only"}, lambda _: "fake_ticket")
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda p: b"fixture" if p.name=="h5-sdk.js" else original(p)):
            self.viewing("网页喊话")
        c = HTTPConnection(self.demo.host, timeout=2)
        try:
            c.request("GET", self.demo.path+"h5-sdk.js")
            self.assertEqual(c.getresponse().read(), b"fixture")
        finally:
            c.close()
        status, data, _ = self.http("config", self.key)
        self.assertEqual(status, 200)
        self.assertIn(b"signature", data)
        self.assertNotIn(b"fake_ticket", data)
        self.assertNotIn(b"local_only", data)
        self.assertEqual(self.http("talk", "invalid")[0], 403)
        self.assertEqual(self.http("pcm", self.key, after="1", body=bytes(2048))[0], 409)
        audio.assert_not_called()
        self.assertEqual(self.http("talk", self.key)[0], 204)
        self.assertEqual(self.http("pcm", self.key, after="1", body=bytes(2048))[0], 204)
        self.assertTrue(received.wait(1))
        self.assertEqual(self.http("pcm", self.key, after="1", body=bytes(2048))[0], 409)
        self.assertEqual(self.http("mute", self.key)[0], 204)
        self.assertEqual(self.http("pcm", self.key, after="2", body=bytes(2048))[0], 409)
        self.assertEqual(self.http("talk", self.key)[0], 409)
        self.assertEqual(self.http("talk", self.key, turn="2")[0], 204)
        self.m.command("暂停喊话", 1600)
        self.released()
        audio.return_value.write.assert_called_once_with(bytes(2048))
        audio.return_value.read.assert_not_called()
        audio.return_value.stop.assert_called()

    def test_mute_join_does_not_block_video_publication_or_frame_requests(self):
        self.viewing("现场演示")
        entered, release, published = (threading.Event(), threading.Event(),
                                       threading.Event())

        class SlowSpeaker:
            active = True

            def stop(self):
                entered.set()
                release.wait(2)

        self.demo.signer = object()
        self.demo.signed = b"{}"
        self.demo.speaker = SlowSpeaker()
        self.demo.audio_direction = "phone"
        self.demo.audio_turn = 1
        result = []
        worker = threading.Thread(
            target=lambda: result.append(self.demo.request(
                "mute", "127.0.0.1", self.key, "0", "1")))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.demo.publish(sample().jpeg)
            publisher = threading.Thread(
                target=lambda: (self.demo.publish(b"next"), published.set()))
            publisher.start()
            self.assertTrue(published.wait(0.3),
                            "audio join held the shared page lock")
            publisher.join(1)
            self.assertEqual(self.http("frame", self.key)[0], 200)
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(result, [(204,)])
        self.assertIsNone(self.demo.speaker)

    def test_rejected_post_closes_unread_body_before_http_reuse(self):
        self.viewing("现场演示")
        c = HTTPConnection(self.demo.host, timeout=2)
        try:
            c.request("POST", self.demo.path + "claim", body=b"ABCD", headers={
                "Origin": "http://invalid.example",
                "X-Viewer": "",
                "X-After": "0",
                "X-Turn": "",
            })
            response = c.getresponse()
            self.assertEqual(response.status, 403)
            self.assertEqual(response.getheader("Connection"), "close")
            response.read()
        finally:
            c.close()

    @patch("board.edge.live.Audio")
    def test_half_duplex_listen_and_speak_are_mutually_exclusive(self, audio):
        def microphone_frame():
            time.sleep(0.01)
            return bytes(1920)

        audio.return_value.read.side_effect = microphone_frame
        self.m.save_policy(Policy(("连线", "喊话", "现场回话"),
                                  standby=True, web=True))
        self.m.signer = H5Signer({"app_id": "app_fixture", "secret": "local_only"},
                                 lambda _: "fake_ticket")
        original = Path.read_bytes
        with patch.object(Path, "read_bytes",
                          lambda p: b"fixture" if p.name == "h5-sdk.js" else original(p)):
            self.viewing("网页喊话")
        status, _, headers = self.http("config", self.key)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Audio-Transport"], AUDIO_TRANSPORT)
        self.assertEqual(headers["X-Audio-Mode"], "half-duplex")
        self.assertEqual(headers["X-Full-Duplex"], "0")
        self.assertEqual((headers["X-Speak"], headers["X-Listen"]), ("1", "1"))

        self.assertEqual(self.http("listen", self.key, turn="1")[0], 204)
        self.assertTrue(self.demo.listening)
        self.assertFalse(self.demo.speaking)
        deadline = time.monotonic() + 1
        while True:
            status, chunk, headers = self.http("ear", self.key, turn="1", after="0")
            if status == 200 or time.monotonic() >= deadline:
                break
            self.assertEqual(status, 204)
            time.sleep(0.01)
        self.assertEqual((status, chunk), (200, bytes(7680)))
        self.assertGreaterEqual(int(headers["X-Audio"]), 1)

        # Starting the other direction invalidates the first turn and stops it.
        self.assertEqual(self.http("talk", self.key, turn="1")[0], 409)
        self.assertEqual(self.http("talk", self.key, turn="2")[0], 204)
        self.assertFalse(self.demo.listening)
        self.assertTrue(self.demo.speaking)
        self.assertEqual(self.http("ear", self.key, turn="2", after="1")[0], 409)
        self.assertEqual(self.http("pcm", self.key, turn="2", after="1",
                                   body=bytes(2048))[0], 204)

        self.assertEqual(self.http("listen", self.key, turn="3")[0], 204)
        self.assertFalse(self.demo.speaking)
        self.assertTrue(self.demo.listening)
        deadline = time.monotonic() + 1
        while True:
            status = self.http("ear", self.key, turn="3", after="0")[0]
            if status == 200 or time.monotonic() >= deadline:
                break
            self.assertEqual(status, 204)
            time.sleep(0.01)
        self.assertEqual(status, 200)
        self.assertEqual(self.http("mute", self.key, turn="3")[0], 204)
        self.assertFalse(self.demo.listening)
        self.assertFalse(self.demo.speaking)
        audio.return_value.read.assert_called()
        audio.return_value.write.assert_called_with(bytes(2048))
        audio.return_value.stop.assert_called()

    @patch("board.edge.live.Audio")
    def test_phone_audio_only_advertises_only_its_available_direction(self, audio):
        audio.return_value.write.side_effect = lambda data: None
        self.m.save_policy(Policy(("连线", "喊话"), standby=True, web=True))
        self.m.signer = H5Signer({"app_id": "app_fixture", "secret": "local_only"},
                                 lambda _: "fake_ticket")
        original = Path.read_bytes
        with patch.object(Path, "read_bytes",
                          lambda p: b"fixture" if p.name == "h5-sdk.js" else original(p)):
            self.viewing("网页喊话")
        status, _, headers = self.http("config", self.key)
        self.assertEqual(status, 200)
        self.assertEqual((headers["X-Speak"], headers["X-Listen"]), ("1", "0"))
        self.assertEqual(self.http("listen", self.key)[0], 403)
        self.assertEqual(self.http("talk", self.key, turn="2")[0], 204)

    def test_closing_unified_audio_permission_ends_live_session(self):
        self.m.signer = H5Signer({"app_id": "app_fixture", "secret": "local_only"},
                                 lambda _: "fake_ticket")
        self.m.save_policy(Policy(("连线", "喊话", "现场回话"),
                                  standby=True, web=True))
        original = Path.read_bytes
        with patch.object(Path, "read_bytes",
                          lambda p: b"fixture" if p.name == "h5-sdk.js" else original(p)):
            self.viewing("网页喊话")
        self.m.command("关闭现场音频", 1201)
        self.released()
        policy = self.m.access.policy
        self.assertNotIn("喊话", policy.allowed)
        self.assertNotIn("现场回话", policy.allowed)

    def test_android_pcm(self):
        import wave
        buf = BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(bytes(2000))
        self.assertEqual(pcm(buf.getvalue()), bytes(2000))
        for value in (b"",b"x",b"RIFFbad",bytes(9000)):
            with self.assertRaises(ValueError):
                pcm(value)

    def test_manual_warning_from_live_page_plays_once_and_has_cooldown(self):
        self.m.save_policy(Policy(allowed=("连线", "喊话"), standby=True, web=True))
        self.viewing("现场演示")
        audio = Mock()
        self.m.announcer = SimpleNamespace(audio=audio, stop=Mock(), wait_idle=Mock(), busy=None)
        self.assertEqual(self.http("alarm", self.key)[0], 204)
        with patch("board.edge.service.time.sleep", return_value=None):
            self.m._drain_manual_alarm()
            self.m._manual_warning_thread.join(2)
        self.assertGreater(audio.write.call_count, 10)
        audio.stop.assert_called_once()
        self.assertFalse(self.demo.take_alarm())
        self.assertEqual(self.http("alarm", self.key)[0], 429)

    def test_manual_warning_is_not_exposed_without_voice_grant(self):
        self.viewing("现场演示")
        self.assertFalse(self.demo.alarm_enabled)
        self.assertEqual(self.http("alarm", self.key)[0], 404)

    def test_volume_controls_are_bounded_authenticated_and_drain_to_audio(self):
        self.m.save_policy(Policy(allowed=("连线", "喊话"), standby=True, web=True))
        self.viewing("现场演示")
        audio = Mock()
        self.m.announcer = SimpleNamespace(audio=audio, stop=Mock(), wait_idle=Mock(), busy=None)
        status, data, headers = self.http("volume", self.key, body=b"75")
        self.assertEqual((status, data), (200, b"75"))
        self.assertEqual(headers["X-Volume"], "75")
        self.m._drain_manual_alarm()
        audio.set_volume.assert_called_once_with(75)
        for bad in (b"5", b"101", b"abc"):
            self.assertEqual(self.http("volume", self.key, body=bad)[0], 422)
        for bad in (b"", b"1234"):
            self.assertEqual(self.http("volume", self.key, body=bad)[0], 403)
        self.assertEqual(self.http("volume", "invalid", body=b"80")[0], 403)

    def test_status_card_has_direct_view_link_and_promotes_without_new_card(self):
        self.m.signer = Mock()
        self.m.save_policy(Policy(allowed=("连线", "喊话"), standby=True, web=True))
        menus = []
        self.m.menu = menus.append
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", lambda p: b"fixture" if p.name == "h5-sdk.js" else original(p)):
            self.m.show_status()
        menu = menus[-1]
        self.assertNotIn("看现场", menu.actions)
        self.assertEqual(len(menu.links), 1)
        self.assertEqual(menu.links[0][0], "看现场")
        pending = self.m._pending_demo
        self.assertIsNotNone(pending)
        self.assertEqual(menu.links[0][1], pending.view_url)
        self.demo = pending
        status, key, _ = self.http("claim", pending.pin)
        self.assertEqual(status, 200)
        self.key = key.decode()
        self.m.step(lambda: 1000)
        self.assertIs(self.m.live, pending)
        self.assertIsNone(self.m._pending_demo)
        self.assertEqual(self.cam.opens, 0)
        self.assertEqual(self.http("frame", self.key)[0], 204)
        self.m.step(lambda: 1100)
        self.assertEqual(self.cam.opens, 1)

    def _open_menu_view(self):
        self.m.menu = self.link.send
        self.m.signer = Mock()
        self.link.output.update_card.return_value = Receipt("accepted", "om_card")
        self.m.show_status()
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.demo = self.m._pending_demo
        self.assertIsNotNone(self.demo)
        self.assertTrue(self.link.outbox.empty())
        status, key, _ = self.http("claim", self.demo.pin)
        self.assertEqual(status, 200)
        self.key = key.decode()
        self.m.step(lambda: 1000)

    def _pending_voice_test(self):
        from tests.test_edge_o5_integration import FakeOfficial
        self.m.official_voice = FakeOfficial()
        self.m.signer = Mock()
        self.m.menu = Mock()
        self.m.show_status()
        self.demo = self.m._pending_demo
        self.assertIsNotNone(self.demo)
        return self.demo.pin

    def test_unused_menu_invite_survives_voice_without_blocking_button(self):
        pin = self._pending_voice_test()
        deadline = self.demo.deadline
        self.assertTrue(self.m.pet_voice_view()["can_toggle"])
        self.assertTrue(self.m.pet_voice_toggle())
        self.m.step(lambda: 1000)
        self.assertEqual("active", self.m.pet_voice_view()["state"])
        self.assertEqual(409, self.http("claim", pin)[0])
        self.assertIsNone(self.demo.viewer)
        self.assertFalse(self.demo.used)
        self.assertTrue(self.m.pet_voice_toggle())
        self.m.step(lambda: 1100)
        self.assertEqual(deadline, self.demo.deadline)
        self.assertEqual(200, self.http("claim", pin)[0])
        self.assertFalse(self.m.pet_voice_toggle())
        self.assertEqual(0, self.cam.opens)

    def test_viewer_winning_race_between_tap_and_start_keeps_page(self):
        pin = self._pending_voice_test()
        self.assertTrue(self.m.pet_voice_toggle())
        self.assertEqual(200, self.http("claim", pin)[0])
        self.m.step(lambda: 1000)
        self.assertEqual(0, self.m.official_voice.starts)
        self.assertIs(self.m.live, self.demo)

    def test_failed_voice_start_does_not_freeze_invitation(self):
        pin = self._pending_voice_test()
        self.m.official_voice.start = lambda: False
        self.assertTrue(self.m.pet_voice_toggle())
        self.m.step(lambda: 1000)
        self.assertEqual(200, self.http("claim", pin)[0])

    def test_direct_view_folds_and_ends_on_original_menu_only(self):
        self._open_menu_view()
        self.link.deliver_one(*self.link.outbox.get_nowait())
        mid, body = self.link.output.update_card.call_args.args
        self.assertEqual(mid, "om_card")
        self.assertEqual(self.link.sent_menu.menu.actions, ("结束查看",))
        self.assertEqual(body["elements"][1]["actions"][0]["text"]["content"], "结束")
        self.assertNotIn("url", str(body))
        self.assertNotIn("授权", str(body))
        self.assertEqual(self.http("frame", self.key)[0], 204)
        self.m.step(lambda: 1100)
        self.assertEqual(self.cam.opens, 1)
        self.demo.stop()
        self.m.step(lambda: 1200)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertIsNone(self.m.live)
        self.assertIsNone(self.m.owner)
        self.assertIsNone(self.m._pending_demo)
        mid, body = self.link.output.update_card.call_args.args
        self.assertEqual(mid, "om_card")
        self.assertIn("现场连接已结束", str(body))
        self.assertEqual(body["elements"][1]["actions"][0]["text"]["content"], "菜单")
        self.assertNotIn("url", str(body))
        self.assertEqual(self.link.sent_menu.menu.actions, ("状态",))
        callback = json.loads(Path("examples/feishu/edge-action-v3.json").read_text("utf8"))
        callback["event"]["context"]["open_message_id"] = mid
        callback["event"]["action"]["value"] = body["elements"][1]["actions"][0]["value"]
        self.assertEqual(self.link.receive_button(callback)["type"], "info")
        self.link.poll(self.commands, self.m, 1300)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertIn("看现场", str(self.link.output.update_card.call_args.args[1]))
        self.assertEqual(self.link.output.update_card.call_count, 3)
        self.link.output.send_card.assert_called_once()
        self.link.output.send_text.assert_not_called()
        self.assertTrue(self.link.outbox.empty())

    def test_view_disconnected_before_first_frame_only_folds_the_original(self):
        self.m.menu = self.link.send
        self.m.signer = Mock()
        self.link.output.update_card.return_value = Receipt("accepted", "om_card")
        self.m.show_status()
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.demo = self.m._pending_demo
        self.assertEqual(self.http()[0], 200)
        self.m.step(lambda: 900)
        self.assertTrue(self.link.outbox.empty())
        status, key, _ = self.http("claim", self.demo.pin)
        self.assertEqual(status, 200)
        self.assertEqual(self.http("stop", key.decode())[0], 204)
        self.m.step(lambda: 1000)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertEqual(self.link.sent_menu.menu.view_phase, "ended")
        self.assertEqual(self.cam.opens, 0)
        self.link.output.send_card.assert_called_once()

    def test_direct_view_late_close_does_not_replace_another_page(self):
        self._open_menu_view()
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.m.command("更多", 1100, from_card=True)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        current = self.link.sent_menu
        self.demo.stop()
        self.m.step(lambda: 1200)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertIs(self.link.sent_menu, current)
        self.assertEqual(self.link.output.update_card.call_count, 2)
        self.link.output.send_card.assert_called_once()

    def test_direct_view_failed_or_unknown_patch_never_sends_duplicate_menu(self):
        self._open_menu_view()
        self.link.output.update_card.side_effect = [Receipt("unknown"), Receipt("failed")]
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.m.command("结束查看", 1100, from_card=True)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertEqual(self.link.output.update_card.call_count, 2)
        self.link.output.send_card.assert_called_once()
        self.link.output.send_text.assert_not_called()
        self.assertTrue(self.link.outbox.empty())

    def test_new_command_sends_new_status_card_and_card_action_patches_existing(self):
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, reconnected_at=0)
        link.output.is_connected.return_value = True
        link.output.send_card.side_effect = [Receipt("accepted", "om_1"),
                                             Receipt("accepted", "om_2")]
        link.output.update_card.return_value = Receipt("accepted", "om_2")
        link.output.send_text.return_value = Receipt("accepted", "om_text")
        from board.edge.service import Menu
        start = time.monotonic()
        link.deliver_one(0, start, Menu("第一次", ("状态",), 1, "edge-v3"))
        self.assertEqual(link.output.send_card.call_count, 1)
        self.assertEqual(link.status_message_id, "om_1")
        # A new chat command must produce a new card, not silently edit an old one.
        link.deliver_one(0, start, Menu("第二次", ("状态",), 2, "edge-v3"))
        self.assertEqual(link.output.send_card.call_count, 2)
        self.assertEqual(link.status_message_id, "om_2")
        link.output.update_card.assert_not_called()
        # A button action on the card updates that same card in place.
        link.deliver_one(0, start, Menu("第三次", ("状态",), 2, "edge-v3", patch=True))
        self.assertEqual(link.output.send_card.call_count, 2)
        link.output.update_card.assert_called_once()
        self.assertEqual(link.output.update_card.call_args.args[0], "om_2")
        card = link.output.update_card.call_args.args[1]
        self.assertEqual(card["config"], {"update_multi": True, "enable_forward": False})
        self.assertEqual(link.sent_menu.menu.summary, "第三次")

    def test_natural_language_agent_actions_reuse_authorized_commands_and_volume(self):
        self.assertFalse(self.m.is_builtin_command("帮我看看现场情况"))
        self.assertTrue(self.m.is_builtin_command("状态"))
        self.assertTrue(self.m.is_builtin_command("确认巡检 123456"))
        audio = Mock()
        audio.volume_level.return_value = 50
        self.m.announcer = SimpleNamespace(audio=audio, stop=Mock(), wait_idle=Mock(), busy=None)
        self.m.run_agent_action(AgentAction("adjust_volume", {"direction": "up"}), 1000)
        audio.set_volume.assert_called_once_with(60)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertIn("音量已调整为 60", self.link.output.send_text.call_args.args[1])
        self.m.run_agent_action(AgentAction("unknown", {}), 1000)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertIn("没太理解", self.link.output.send_text.call_args.args[1])

    def test_link_routes_unknown_chat_text_to_agent_worker_then_runs_tool(self):
        self.link.agent = Mock()
        self.link.agent.plan.return_value = AgentAction("adjust_volume", {"direction": "up"})
        audio = Mock()
        audio.volume_level.return_value = 50
        self.m.announcer = SimpleNamespace(audio=audio, stop=Mock(), wait_idle=Mock(), busy=None)
        self.link.receive(message("帮我听一下现在声音够不够大", at=1500))
        self.link.poll(self.commands, self.m, 1500)
        for _ in range(200):
            if not self.link.agent_results.empty():
                break
            time.sleep(0.005)
        self.assertFalse(self.link.agent_results.empty())
        self.link.poll(self.commands, self.m, 1600)
        audio.set_volume.assert_called_once_with(60)
        self.link.agent.plan.assert_called_once()

    def recording_view(self, allowed=("回图", "连线", "喊话", "现场回话")):
        self.m.save_policy(Policy(
            allowed, standby=True, web=True))
        backend = FakeRecordingBackend(Path(self.m.access.path).parent)
        self.uploads = []

        def upload(chat_id, artifact, *, still_fresh):
            self.assertTrue(still_fresh())
            self.uploads.append((chat_id, Path(artifact.path)))
            return Receipt("accepted", "om_recording")

        self.m.recording = RecordingController(backend, upload)
        self.m.recording_chat = CONFIG["chat_id"]
        self.viewing()
        self.assertEqual(self.http("frame", self.key)[0], 200)
        self.m.step(lambda: 1300)
        return backend

    def test_recording_start_timeout_uploads_once_and_releases_resources(self):
        backend = self.recording_view()
        status, data, _ = self.http("record/status", self.key)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["available"])
        self.assertEqual(self.http("record/start", self.key, body=b"15")[0], 202)
        self.m.step(lambda: 1400)
        self.assertEqual(backend.started, [15000])
        self.assertEqual(self.m.recording.view()["state"], "recording")
        self.assertIsNone(self.m.owner)
        opens = self.cam.opens
        self.m.step(lambda: 16400)
        worker = self.m._recording_worker
        self.assertIsNotNone(worker)
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.cam.opens, opens)
        self.m.step(lambda: 16401)
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(self.uploads[0][0], CONFIG["chat_id"])
        self.assertFalse(backend.path.exists())
        status, data, _ = self.http("record/status", self.key)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["state"], "complete")

    def test_recording_stop_sends_finished_video_and_cancel_never_uploads(self):
        backend = self.recording_view()
        self.assertEqual(self.http("record/start", self.key, body=b"30")[0], 202)
        self.m.step(lambda: 1400)
        self.assertEqual(self.http("record/stop", self.key)[0], 202)
        self.m.step(lambda: 2001)
        worker = self.m._recording_worker
        self.assertIsNotNone(worker)
        worker.join(2)
        self.m.step(lambda: 2100)
        self.assertEqual(len(self.uploads), 1)
        self.assertFalse(backend.path.exists())

        self.assertEqual(self.http("record/start", self.key, body=b"15")[0], 202)
        self.m.step(lambda: 2200)
        self.assertEqual(self.http("record/cancel", self.key)[0], 202)
        self.m.step(lambda: 2300)
        worker = self.m._recording_worker
        worker.join(2)
        self.m.step(lambda: 2400)
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(self.m.recording.view()["state"], "cancelled")
        self.assertEqual(backend.cancelled, 1)

    def test_recording_page_disconnect_cancels_and_deletes_partial_file(self):
        backend = self.recording_view()
        self.assertEqual(self.http("record/start", self.key, body=b"60")[0], 202)
        self.m.step(lambda: 1400)
        self.assertEqual(self.http("stop", self.key)[0], 204)
        self.m.step(lambda: 1600)
        worker = self.m._recording_worker
        self.assertIsNotNone(worker)
        worker.join(2)
        self.m.step(lambda: 1700)
        self.assertEqual(self.uploads, [])
        self.assertEqual(backend.cancelled, 1)
        self.assertFalse(backend.path.exists())
        self.assertIsNone(self.m.live)

    def test_all_stop_releases_recording_without_upload(self):
        backend = self.recording_view()
        self.assertEqual(self.http("record/start", self.key, body=b"60")[0], 202)
        self.m.step(lambda: 1400)
        self.m.command("全部停止", 1500)
        self.assertEqual(backend.cancelled, 1)
        self.assertEqual(self.uploads, [])
        self.assertFalse(backend.path.exists())

    def test_recording_revocation_cancels_before_upload(self):
        backend = self.recording_view()
        self.assertEqual(self.http("record/start", self.key, body=b"30")[0], 202)
        self.m.step(lambda: 1400)
        self.m.save_policy(Policy(
            ("回图", "连线", "喊话"), standby=True, web=True))
        self.m.step(lambda: 1500)
        worker = self.m._recording_worker
        self.assertIsNotNone(worker)
        worker.join(2)
        self.m.step(lambda: 1600)
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.m.recording.view()["state"], "cancelled")
        self.assertFalse(backend.path.exists())

    def test_recording_requires_existing_media_audio_and_web_grants(self):
        backend = self.recording_view(("回图", "连线", "喊话"))
        status, data, _ = self.http("record/status", self.key)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(data)["available"])
        self.assertEqual(self.http("record/start", self.key, body=b"15")[0], 409)
        self.assertEqual(backend.started, [])

    def test_link_uploads_recording_only_to_bound_chat_with_dynamic_authority(self):
        folder = Path(self.m.access.path).parent
        path = folder / "recording.mp4"
        data = b"\x00\x00\x00\x18ftypmp42synthetic-recording"
        path.write_bytes(data)
        artifact = RecordingArtifact(
            path=path, duration_ms=14900, size_bytes=len(data),
            has_video=True, has_audio=True)
        self.link.output.is_connected.return_value = True
        self.link.output.send_video.return_value = Receipt("accepted", "om_video")
        allowed = [True]
        receipt = self.link.video(
            CONFIG["chat_id"], artifact, still_fresh=lambda: allowed[0])
        self.assertEqual(receipt.status, "accepted")
        args = self.link.output.send_video.call_args
        self.assertEqual(args.args, (CONFIG["chat_id"], data))
        self.assertEqual(args.kwargs["duration_seconds"], 15)
        self.assertTrue(args.kwargs["still_fresh"]())
        allowed[0] = False
        self.assertFalse(args.kwargs["still_fresh"]())

        allowed[0] = True
        self.assertEqual(
            self.link.video("oc_other", artifact, still_fresh=lambda: True).status,
            "failed")
        self.assertEqual(self.link.output.send_video.call_count, 1)

    def test_lan_demo_stop_request_is_nonblocking_until_finish(self):
        class Audio:
            def __init__(self, events, name):
                self.events = events
                self.name = name
                self.calls = 0

            def stop(self):
                self.calls += 1
                self.events.append(self.name)

        events = []
        demo = LanDemo()
        speaker = Audio(events, "speaker")
        listener = Audio(events, "listener")
        demo.speaker = speaker
        demo.listener = listener

        self.assertTrue(demo.request_stop())

        self.assertTrue(demo.closed.is_set())
        self.assertIsNone(demo.speaker)
        self.assertIsNone(demo.listener)
        self.assertEqual([], events)

        self.assertTrue(demo.finish_stop())
        self.assertEqual(["speaker", "listener"], events)
        self.assertEqual((1, 1), (speaker.calls, listener.calls))

    def test_lan_demo_finish_stop_retains_failed_audio_for_retry(self):
        class Audio:
            def __init__(self):
                self.calls = 0
                self.fail = True

            def stop(self):
                self.calls += 1
                if self.fail:
                    raise OSError("synthetic audio stop failure")

        demo = LanDemo()
        speaker = Audio()
        demo.speaker = speaker
        self.assertTrue(demo.request_stop())

        self.assertFalse(demo.finish_stop())
        self.assertIn(speaker, demo._stopping_audio)

        speaker.fail = False
        self.assertTrue(demo.finish_stop())
        self.assertEqual(2, speaker.calls)
        self.assertEqual([], demo._stopping_audio)

    def test_monitor_close_releases_camera_before_lan_demo_audio_join(self):
        events = []

        class CameraOwner:
            def __exit__(self, *_args):
                events.append("camera.exit")

        class Speaker:
            def stop(self):
                events.append("speaker.stop")

        demo = LanDemo()
        demo.speaker = Speaker()
        self.m.live = demo
        self.m.owner = CameraOwner()
        self.m.cam = object()

        self.m.close()

        self.assertEqual(["camera.exit", "speaker.stop"], events)
        self.assertIsNone(self.m.live)
        self.assertIsNone(self.m._closing_live)

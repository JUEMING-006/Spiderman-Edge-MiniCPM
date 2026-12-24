"""Loopback-only synthetic checks of the actual Android socket and board transport."""
import asyncio
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from board.edge.live import Live
from board.edge.detectors import Detectors
from board.edge.service import Link, Monitor


class EdgeLiveTests(unittest.TestCase):
    def test_video_drops_silent_phone_even_while_camera_still_publishes(self):
        live = Live(Mock(), Mock())
        live.grant.claim(live.grant.token)
        self.addCleanup(live.stop)
        now = live.grant.clock()
        live.grant.clock = lambda: now
        live.claimed_at = live.last_rx = now - 8
        self.assertTrue(live.valid())  # first frame may take up to 12 seconds
        live.latest = (now, b"frame")
        live.first_frame_at = now
        self.assertTrue(live.valid())  # warmup does not consume the phone timeout
        now += 4
        live.last_rx = now  # Android requests another frame after rendering
        now += 4
        live.latest = (now, b"next")
        self.assertTrue(live.valid())
        now += 1.1
        live.latest = (now, b"fresh")
        self.assertFalse(live.valid())

    def test_no_video_request_after_connect_expires_even_during_watch(self):
        live = Live(Mock(), Mock())
        live.grant.claim(live.grant.token)
        self.addCleanup(live.stop)
        live.claimed_at = live.last_rx = live.grant.clock() - 13
        live.publish(b"fresh")
        self.assertFalse(live.valid())

    def test_video_only_session_rejects_speaker_and_does_not_read_mic(self):
        async def exercise():
            audio = Mock()
            live = Live(Mock(), audio)
            live.grant.claim(live.grant.token)
            live.publish(b"fixture")
            reader, writer = asyncio.StreamReader(), Mock(drain=AsyncMock())
            for data in (b"T", b"P" + (1).to_bytes(4, "big") + b"ab", b"N", b"E"):
                reader.feed_data(len(data).to_bytes(4, "big") + data)
            await asyncio.wait_for(live.stream(reader, writer), 1)
            self.assertEqual([c.args[0][4:] for c in writer.write.call_args_list], [b"B", b"Vfixture"])
            audio.write.assert_not_called()
            audio.read.assert_not_called()
            live.stop()

        asyncio.run(exercise())

    def test_local_grant_only_allows_fresh_clear_photo(self):
        sample = SimpleNamespace(frame=SimpleNamespace(source_id="test", observed_at_ms=1000), jpeg=b"fixture",
                                 boxes=(), clear=True)
        send, photo = Mock(), Mock()
        monitor = Monitor("test", None, lambda *_: sample, send, photo=photo)
        monitor.watch = Mock(reference=True, status="已设防")
        monitor.watch.people.stable = 0
        monitor.watch.feed.return_value = ()
        monitor.command("拍照", 900)
        monitor.step(lambda: 1000)
        photo.assert_not_called()
        monitor.toggle_photos()
        monitor.command("拍照", 1000)
        monitor.step(lambda: 1050)
        photo.assert_not_called()
        sample.frame.observed_at_ms = 1100
        monitor.step(lambda: 1150)
        sent, allowed = photo.call_args.args
        self.assertEqual(sent, b"fixture")
        self.assertTrue(allowed())
        monitor.toggle_photos()
        monitor.toggle_photos()
        self.assertFalse(allowed())
        for t in (6100, 11500):
            monitor.command("拍照", t)
            sample.frame.observed_at_ms = t + 1
            sample.clear = False
            monitor.step(lambda: t + 10)
        self.assertEqual(photo.call_count, 1)

    def test_live_link_disabled_until_local_consent_and_closed_on_disarm(self):
        live = Mock()
        live.thread.is_alive.return_value = False
        factory = Mock(return_value=live)
        monitor = Monitor("test", None, None, Mock(), live_factory=factory)
        monitor.watch = Mock(reference=True)
        monitor.command("查看现场", 1000)
        factory.assert_not_called()
        monitor.toggle_video()
        monitor.command("查看现场", 1500)
        live.thread.start.assert_called_once()
        monitor.command("撤防", 2000)
        live.stop.assert_called_once()
        self.assertIsNone(monitor.live)

    def test_people_count_and_hazard_labels_and_private_candidates(self):
        detectors = Detectors.__new__(Detectors)
        detectors.errors = []
        detectors.people, detectors.world = Mock(), Mock()
        person = Mock(class_id=0, score=.78, x=5, y=10, w=42, h=78)
        detectors.people.detect.return_value = [person, person]
        detectors.world.detect.return_value = [Mock(class_id=i, score=.80) for i in (0, 1, 3)]
        boxes, flags, clear = detectors.detect(object())
        self.assertEqual(len(boxes), 2)
        self.assertEqual(flags, {"fire", "smoke"})
        self.assertFalse(clear)
        person.score = .30
        boxes, flags, clear = detectors.detect(object())
        self.assertEqual(len(boxes), 0)
        self.assertFalse(clear)
        detectors.people.detect.side_effect = ValueError
        self.assertFalse(detectors.detect(object())[2])
        self.assertFalse(detectors.detect(object())[2])

    def test_photo_stops_at_revocation_expiration_or_connection_change(self):
        link = Link("oc_example")
        link.output = output = Mock(disconnects=0)
        output.is_connected.return_value = True
        grant = threading.Event()
        grant.set()
        link.photo(b"fixture", grant.is_set)
        item = link.outbox.get_nowait()
        link.deliver_one(*item)
        allowed = output.send_photo.call_args.kwargs["still_fresh"]
        self.assertTrue(allowed())
        grant.clear()
        self.assertFalse(allowed())
        output.disconnects = 1
        link.deliver_one(*item)
        link.deliver_one(1, time.monotonic()-31, item[2])
        self.assertEqual(output.send_photo.call_count, 1)

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("openssl","javac","java")),
                         "JDK and openssl needed for Android transport verification")
    def test_android_pin_and_one_time_bidirectional_session(self):
        # The test never contacts Feishu and contains no private camera or audio.
        harness = """
package cn.spiderman.edgewatch;
public class Test {
  public static void main(String[] args) throws Exception {
    String ticket = new java.io.BufferedReader(new java.io.InputStreamReader(System.in)).readLine();
    String lan = ticket.replace("127.0.0.1", "192.168.1.7");
    if(!lan.equals(Session.ticket("【松果独立值守】" + lan))) throw new AssertionError();
    for (String invalid: new String[]{null, lan + lan, "prefix " + lan, lan + " trailing",
            lan.replace("192.168.1.7", "8.8.8.8"), lan.replace("192.168.1.7", "10.0.0.260"),
            lan.replace("192.168.1.7", "172.32.1.7"), lan.replace("192.168.1.7", "10..0.1"),
            lan.replace(lan.split("[|]")[2]+"|", "65536|")}) {
      if(Session.ticket(invalid)!=null) throw new AssertionError("invalid shared text accepted");
    }
    try(Session bad=new Session()){
      try {
        bad.connect(ticket.replaceFirst("[a-f0-9]{64}", "0".repeat(64)));
        throw new AssertionError("wrong pin accepted");
      } catch(javax.net.ssl.SSLException expected) {}
    }
    try(Session s=new Session()){
      s.connect(ticket);
      if (!new String(s.read(),"US-ASCII").equals("Vfixture")) throw new AssertionError();
      s.send(new byte[]{'T'});
      byte[] ack=s.read();
      if(ack[0]!='A') throw new AssertionError();
      s.send(new byte[]{'P',ack[1],ack[2],ack[3],ack[4],1,2});
      s.send(new byte[]{'X'});
      if(s.read()[0]!='I') throw new AssertionError();
      if(s.read()[0]!='H') throw new AssertionError();
      if(s.read()[0]!='S') throw new AssertionError();
      s.send(new byte[]{'E'});
    }
  }
}
"""
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "Test.java"
            path.write_text(harness, "utf-8")
            subprocess.run(["javac","-encoding","UTF-8","-d",tmp,"android/Session.java",str(path)], check=True,
                           capture_output=True, timeout=30)
            audio = Mock()
            ticket = []
            audio.read.return_value = b"ab"
            ready = threading.Event()
            class FixtureLive(Live):
                async def stream(self, reader, writer):
                    # The real camera publishes after claim. JVM startup and
                    # the rejected pin must not age a preloaded frame.
                    self.publish(b"fixture")
                    await super().stream(reader, writer)

            live = FixtureLive(lambda msg: (ticket.append(msg), ready.set()), audio, speaker=True)

            def serve():
                # Match the board's selector loop when running TLS tests on Windows.
                asyncio.run(live.serve("127.0.0.1"), loop_factory=asyncio.SelectorEventLoop)
            t = threading.Thread(target=serve, daemon=True)
            live.started = time.monotonic()
            t.start()
            try:
                self.assertTrue(ready.wait(4))
                def pressed():
                    live.pressed = True
                audio.stop.side_effect = pressed
                process = subprocess.run(["java","-cp",tmp,"cn.spiderman.edgewatch.Test"],
                                         input=ticket[0]+"\n", text=True, capture_output=True, timeout=8)
                self.assertEqual(process.returncode, 0, process.stderr[-600:])
                audio.write.assert_called_once_with(b"\x01\x02")
                self.assertTrue(live.closed.wait(2))
                t.join(6)  # Allow the Windows event loop to finish TLS teardown.
                self.assertFalse(t.is_alive())
                self.assertIsNone(live.latest)
            finally:
                live.stop()

    def test_world_prompt_labels_match_feature_and_detector_contract(self):
        import ast
        from tools.edge_world import LABELS
        from board.edge import detectors
        tree = ast.parse(Path("board/edge/features.py").read_text("utf-8"))
        features_labels = next(
            ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "LABELS")
        self.assertEqual(LABELS.encode("ascii"), features_labels)
        self.assertEqual(tuple(LABELS.splitlines()), detectors.WORLD_LABELS)

    def test_fire_color_gate_rejects_plain_screen_and_accepts_warm_flame(self):
        from PIL import Image
        from board.edge.camera_watch import (
            FIRE_CORE_MIN, FIRE_STRONG_CORE, FIRE_STRONG_WARM, FIRE_WARM_MIN,
            fire_color_metrics,
        )
        plain = Image.new("RGB", (640, 480), (120, 120, 120))
        warm, core = fire_color_metrics(plain)
        self.assertLess(warm, FIRE_WARM_MIN)
        self.assertLess(core, FIRE_CORE_MIN)
        self.assertFalse(warm >= FIRE_STRONG_WARM and core >= FIRE_STRONG_CORE)
        flame = Image.new("RGB", (640, 480), (20, 20, 20))
        pixels = flame.load()
        for y in range(80, 320):
            for x in range(160, 480):
                pixels[x, y] = (245, 180, 40)
        for y in range(140, 260):
            for x in range(240, 400):
                pixels[x, y] = (255, 240, 180)
        warm, core = fire_color_metrics(flame)
        self.assertGreaterEqual(warm, FIRE_WARM_MIN)
        self.assertGreaterEqual(core, FIRE_CORE_MIN)
        self.assertTrue(warm >= FIRE_STRONG_WARM and core >= FIRE_STRONG_CORE)

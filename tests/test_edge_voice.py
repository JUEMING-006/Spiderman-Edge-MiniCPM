"""Pure-audio Live transport checks. No camera, phone or real audio device."""
import asyncio
import struct
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from board.edge.lan_voice import Listener, Speaker, pcm
from board.edge.live import Live
from spiderman.app.intercom import Grant


PIN = "a" * 64
TOKEN = "A" * 43


class LiveVoiceTests(unittest.TestCase):
    @staticmethod
    def _riff(*chunks):
        body = b"WAVE"
        for name, declared, payload in chunks:
            body += name + struct.pack("<I", declared) + payload
            if len(payload) & 1:
                body += b"\x00"
        return b"RIFF" + struct.pack("<I", len(body)) + body

    def test_ticket_and_hello_bind_purpose_and_flags(self):
        speak = Live(Mock(), Mock(), purpose="speak", flags="P")
        ticket = speak.ticket("10.0.0.5", 45678, PIN)
        parts = ticket.split("|")
        self.assertEqual(parts[:2], ["EDGE2", "10.0.0.5"])
        self.assertEqual(parts[5:7], ["speak", "P"])
        self.assertEqual(len(parts[7]), 13)
        with self.assertRaises(ValueError):
            speak.hello(b"EDGE1 " + speak.grant.token.encode())
        with self.assertRaises(PermissionError):
            speak.hello(b"EDGE2 talk " + speak.grant.token.encode())
        with self.assertRaises(PermissionError):
            speak.hello(b"EDGE2 video " + speak.grant.token.encode())
        self.assertEqual(speak.hello(b"EDGE2 speak " + speak.grant.token.encode()), speak.grant.token)
        talk = Live(Mock(), Mock(), purpose="talk", flags="PS")
        self.assertEqual(talk.ticket("10.0.0.5", 1, PIN).split("|")[5:7], ["talk", "PS"])
        video = Live(Mock(), Mock())
        parts = video.ticket("10.0.0.5", 1, PIN).split("|")
        self.assertEqual(parts[:2], ["EDGE2", "10.0.0.5"])
        self.assertEqual(parts[5:7], ["video", "V"])
        # The legacy hello still opens a video grant for old clients.
        self.assertEqual(video.hello(b"EDGE1 " + video.grant.token.encode()), video.grant.token)
        # legacy hello cannot open a pure audio session
        with self.assertRaises(ValueError):
            talk.hello(b"EDGE1 " + talk.grant.token.encode())

    def test_speak_is_heartbeat_and_phone_playback_without_frames_or_mic(self):
        async def exercise():
            audio = Mock()
            live = Live(Mock(), audio, purpose="speak", flags="P")
            self.assertFalse(live.video_allowed)
            self.assertTrue(live.phone_allowed)
            self.assertFalse(live.site_allowed)
            live.grant.claim(live.grant.token)
            live.last_rx = live.grant.clock()
            reader, writer = asyncio.StreamReader(), Mock(drain=AsyncMock())
            packets = [b"N", b"T", b"P" + (1).to_bytes(4, "big") + b"ab", b"X", b"E"]
            for data in packets:
                reader.feed_data(len(data).to_bytes(4, "big") + data)
            await asyncio.wait_for(live.stream(reader, writer), 1)
            out = [c.args[0][4:] for c in writer.write.call_args_list]
            self.assertEqual(out[0], b"K")
            self.assertTrue(out[1].startswith(b"A"))
            self.assertEqual(out[2], b"I")
            self.assertTrue(all(not p.startswith(b"V") for p in out))
            audio.write.assert_called_once_with(b"ab")
            audio.read.assert_not_called()
            live.stop()

        asyncio.run(exercise())

    def test_talk_allows_site_hold_only_when_site_flag_sent(self):
        async def exercise():
            audio = Mock()
            audio.read.return_value = b"ab"
            live = Live(Mock(), audio, purpose="talk", flags="PS")
            live.grant.claim(live.grant.token)
            live.last_rx = live.grant.clock()
            reader, writer = asyncio.StreamReader(), Mock(drain=AsyncMock())
            task = asyncio.create_task(live.stream(reader, writer))
            await asyncio.sleep(.02)
            live.pressed = True
            await asyncio.sleep(.08)
            live.pressed = False
            await asyncio.sleep(.05)
            end = b"E"
            reader.feed_data(len(end).to_bytes(4, "big") + end)
            await asyncio.wait_for(task, 1)
            out = [c.args[0][4:] for c in writer.write.call_args_list]
            self.assertIn(b"H", out)
            self.assertTrue(any(p.startswith(b"S") and p[1:] == b"ab" for p in out))
            self.assertIn(b"I", out)
            audio.write.assert_not_called()
            audio.read.assert_called()
            audio.stop.assert_called()
            live.stop()

        asyncio.run(exercise())

    def test_pure_audio_ignores_site_press_when_reply_not_granted(self):
        async def exercise():
            audio = Mock()
            live = Live(Mock(), audio, purpose="speak", flags="P")
            live.grant.claim(live.grant.token)
            live.last_rx = live.grant.clock()
            reader, writer = asyncio.StreamReader(), Mock(drain=AsyncMock())
            task = asyncio.create_task(live.stream(reader, writer))
            await asyncio.sleep(.02)
            live.pressed = True
            await asyncio.sleep(.05)
            live.pressed = False
            await asyncio.sleep(.03)
            end = b"E"
            reader.feed_data(len(end).to_bytes(4, "big") + end)
            await asyncio.wait_for(task, 1)
            out = [c.args[0][4:] for c in writer.write.call_args_list]
            self.assertFalse(any(p.startswith((b"H", b"S", b"V")) for p in out))
            audio.read.assert_not_called()
            live.stop()

        asyncio.run(exercise())

    def test_grant_deadline_blocks_audio(self):
        class Clock:
            now = 0.0

            def __call__(self):
                return self.now

        live = Live(Mock(), Mock(), purpose="speak", flags="P")
        clock = Clock()
        live.grant = Grant(clock=clock)
        live.grant.claim(live.grant.token)
        clock.now = 121.0
        self.assertFalse(live.valid())

    def test_speaker_waits_for_a_slow_microphone_permission_prompt(self):
        import threading

        class Clock:
            now = 0.0

            def __call__(self):
                return self.now

        clock = Clock()
        audio = Mock()
        written = threading.Event()
        audio.write.side_effect = lambda data: written.set()
        with patch("board.edge.lan_voice.time.monotonic", clock):
            speaker = Speaker(audio, lambda: True)
            try:
                self.assertTrue(speaker.command("talk", 1, 0, b""))
                clock.now = 3.0
                self.assertTrue(speaker.command("pcm", 1, 1, b"\x01\x02" * 64))
                self.assertTrue(written.wait(1))
                self.assertEqual(audio.write.call_args.args[0], b"\x01\x02" * 64)
                audio.prebuffer.assert_called_once_with()
            finally:
                speaker.stop()

    def test_pcm_accepts_chunked_wav_and_streaming_data_size(self):
        fmt = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
        payload = b"\x01\x02" * 64
        wav = self._riff(
            (b"JUNK", 4, b"skip"),
            (b"fmt ", len(fmt), fmt),
            (b"data", len(payload), payload),
        )
        self.assertEqual(pcm(wav), payload)
        streaming = self._riff(
            (b"fmt ", len(fmt), fmt),
            (b"data", 0xFFFFFFFF, payload),
        )
        self.assertEqual(pcm(streaming), payload)
        stereo = struct.pack("<HHIIHH", 1, 2, 16000, 64000, 4, 16)
        with self.assertRaises(ValueError):
            pcm(self._riff((b"fmt ", len(stereo), stereo),
                           (b"data", len(payload), payload)))
        with self.assertRaises(ValueError):
            pcm(b"\x01\x02" * 4097)

    def test_speaker_drops_oldest_frames_when_the_dac_falls_behind(self):
        import threading

        class BlockingAudio:
            def __init__(self):
                self.first = threading.Event()
                self.release = threading.Event()
                self.written = []

            def prebuffer(self):
                pass

            def write(self, data):
                self.written.append(data)
                self.first.set()
                self.release.wait(1)

            def stop(self):
                self.release.set()

        audio = BlockingAudio()
        speaker = Speaker(audio, lambda: True)
        try:
            self.assertTrue(speaker.command("talk", 1, 0, b""))
            self.assertTrue(speaker.command("pcm", 1, 1, bytes([1]) * 8192))
            self.assertTrue(audio.first.wait(1))
            for sequence in range(2, 15):
                self.assertTrue(speaker.command(
                    "pcm", 1, sequence, bytes([sequence]) * 8192))
            with speaker.condition:
                queued = [frame[1][0] for frame in speaker.frames]
                buffered = speaker.buffered
            self.assertLessEqual(buffered, Speaker.MAX_BUFFERED_BYTES)
            self.assertEqual(queued, list(range(4, 15)))
            self.assertEqual(audio.written[0], bytes([1]) * 8192)
        finally:
            audio.release.set()
            speaker.stop()

    def test_speaker_expires_when_no_microphone_frame_ever_arrives(self):
        class Clock:
            now = 0.0

            def __call__(self):
                return self.now

        clock = Clock()
        audio = Mock()
        with patch("board.edge.lan_voice.time.monotonic", clock):
            speaker = Speaker(audio, lambda: True)
            try:
                self.assertTrue(speaker.command("talk", 1, 0, b""))
                clock.now = Speaker.START_GRACE + 0.1
                self.assertFalse(speaker.command("pcm", 1, 1, b"\x01\x02" * 64))
            finally:
                speaker.stop()
        audio.write.assert_not_called()

    def test_speaker_keeps_the_same_gap_budget_while_waiting_for_the_next_batch(self):
        import threading

        class Clock:
            now = 0.0

            def __call__(self):
                return self.now

        clock = Clock()
        audio = Mock()
        written = threading.Event()
        audio.write.side_effect = lambda data: written.set()
        with patch("board.edge.lan_voice.time.monotonic", clock):
            speaker = Speaker(audio, lambda: True)
            try:
                self.assertTrue(speaker.command("talk", 1, 0, b""))
                self.assertTrue(speaker.command("pcm", 1, 1, b"\x01\x02" * 64))
                self.assertTrue(written.wait(1))
                clock.now = 0.65
                threading.Event().wait(0.08)
                self.assertTrue(speaker.active)
                self.assertTrue(speaker.command("pcm", 1, 2, b"\x03\x04" * 64))
                clock.now = 2.16
                deadline = time.monotonic() + 1
                while speaker.active and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                self.assertFalse(speaker.active)
            finally:
                speaker.stop()

    def test_speaker_frame_count_eviction_updates_byte_accounting(self):
        import threading

        class BlockingAudio:
            def __init__(self):
                self.first = threading.Event()
                self.release = threading.Event()

            def prebuffer(self):
                pass

            def write(self, data):
                self.first.set()
                self.release.wait(1)

            def stop(self):
                self.release.set()

        audio = BlockingAudio()
        speaker = Speaker(audio, lambda: True)
        try:
            self.assertTrue(speaker.command("talk", 1, 0, b""))
            self.assertTrue(speaker.command("pcm", 1, 1, b"\x01\x00"))
            self.assertTrue(audio.first.wait(1))
            for sequence in range(2, 72):
                self.assertTrue(speaker.command(
                    "pcm", 1, sequence, bytes([sequence, 0])))
            with speaker.condition:
                self.assertEqual(len(speaker.frames), 64)
                self.assertEqual(speaker.buffered, 128)
                self.assertEqual(speaker.frames[0][1][0], 8)
        finally:
            audio.release.set()
            speaker.stop()

    def test_listener_aggregates_continuous_frames_and_releases_microphone_on_stop(self):
        audio = Mock()
        audio.read.return_value = bytes(1920)
        listener = Listener(audio, lambda: True)
        self.assertTrue(listener.start(1))
        try:
            deadline = time.monotonic() + 1
            result = None
            while result is None and time.monotonic() < deadline:
                result = listener.read(0, timeout=0.05)
            self.assertIsNotNone(result)
            self.assertGreaterEqual(result[0], 1)
            self.assertEqual(len(result[1]), Listener.FRAME_BYTES)
            self.assertEqual(result[1], bytes(Listener.FRAME_BYTES))
        finally:
            listener.stop()
        self.assertFalse(listener.active)
        audio.stop.assert_called()

    def test_listener_queue_is_ordered_and_skips_frames_already_seen(self):
        listener = Listener(Mock(), lambda: True)
        stamp = time.monotonic()
        with listener.condition:
            listener.frames.extend(((1, b"aa", stamp), (2, b"bb", stamp),
                                    (3, b"cc", stamp)))
        self.assertEqual(listener.read(1, timeout=0), (2, b"bb"))
        self.assertEqual(listener.read(2, timeout=0), (3, b"cc"))
        self.assertIsNone(listener.read(3, timeout=0))

    def test_listener_drops_frames_older_than_the_latency_budget(self):
        listener = Listener(Mock(), lambda: True)
        with listener.condition:
            listener.frames.append((1, b"aa", time.monotonic() - Listener.MAX_AGE - 0.1))
        self.assertIsNone(listener.read(0, timeout=0))
        with listener.condition:
            self.assertEqual(len(listener.frames), 0)

    def test_listener_failure_is_bounded_and_visible(self):
        import threading

        audio = Mock()
        audio.read.return_value = b"x"
        listener = Listener(audio, lambda: True)
        self.assertTrue(listener.start(1))
        deadline = time.monotonic() + 1
        while not listener.closed and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        self.assertTrue(listener.closed)
        self.assertTrue(listener.failed)
        self.assertIsNone(listener.read(0, timeout=0))
        audio.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()

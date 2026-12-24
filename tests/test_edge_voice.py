"""Pure-audio Live transport checks. No camera, phone or real audio device."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from board.edge.live import Live
from spiderman.app.intercom import Grant


PIN = "a" * 64
TOKEN = "A" * 43


class LiveVoiceTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

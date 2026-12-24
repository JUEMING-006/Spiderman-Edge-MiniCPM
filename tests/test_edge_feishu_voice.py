"""Offline tests for Feishu voice-message playback on the board."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock
import wave
import threading

from board.edge.feishu_voice import decode_voice
from board.edge.permissions import Access, Policy
from board.edge.service import Commands, Link, Monitor


CONFIG = dict(source_id="cam1", open_id="ou_fixture", chat_id="oc_fixture",
              tenant_key="fixture-tenant", app_id="cli_fixture", max_event_age_ms=60000)


def wav(frames=320):
    buf = BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(b"\x01\x02" * frames)
    return buf.getvalue()


class VoiceDecodeTests(unittest.TestCase):
    def test_wav_decodes_to_exact_pcm_and_rejects_wrong_duration_or_container(self):
        pcm = decode_voice(wav(), 20)
        self.assertEqual(len(pcm), 640)
        for data, duration in ((b"", 20), (b"RIFFbad", 20), (wav(), 500),
                               (wav(frames=16001), 500)):
            with self.assertRaises(ValueError):
                decode_voice(data, duration)


class AudioClaimTests(unittest.TestCase):
    def setUp(self):
        self.payload = json.loads(Path("examples/feishu/private-audio.json").read_text("utf-8"))
        self.commands = Commands(CONFIG, ":memory:", 900)
        self.addCleanup(self.commands.db.close)

    def test_valid_voice_message_is_claimed_once_and_expires(self):
        item = self.commands.take_audio(self.payload, 1200)
        self.assertIsNotNone(item)
        self.assertEqual(item[1:5], ("om_fixture", 1000, "file_fixture", 500))
        self.assertIsNone(self.commands.take_audio(self.payload, 1300))
        self.assertIsNone(self.commands.take_audio(self.payload, 40000))

    def test_wrong_sender_chat_or_non_audio_is_ignored(self):
        wrong = json.loads(json.dumps(self.payload))
        wrong["event"]["sender"]["sender_id"]["open_id"] = "ou_other"
        self.assertIsNone(self.commands.take_audio(wrong, 1200))
        text = json.loads(json.dumps(self.payload))
        text["event"]["message"]["message_type"] = "text"
        self.assertIsNone(self.commands.take_audio(text, 1200))
        self.assertIsNotNone(self.commands.take_audio(self.payload, 1200))


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.access = Access(Path(tmp.name), CONFIG)
        self.audio = Mock()
        announcer = SimpleNamespace(audio=self.audio, stop=Mock(), wait_idle=Mock(), busy=None)
        self.m = Monitor("cam1", None, Mock(), lambda _: None, live_factory=Mock(),
                         access=self.access, announcer=announcer, wall_clock=lambda: 10000)
        self.m.save_policy(Policy(("喊话",), (), False, True, False))

    def test_authorized_message_plays_once_in_chunks_and_restores_audio(self):
        self.assertEqual(self.m.play_voice_message(b"\0\0" * 1920, 9000, 30000), "played")
        self.assertEqual(self.audio.write.call_count, 3)
        self.assertEqual([len(call.args[0]) for call in self.audio.write.call_args_list],
                         [4096, 4096, 3840])
        streamed = b"".join(call.args[0] for call in self.audio.write.call_args_list)
        self.assertEqual(streamed[:4096], bytes(4096))
        self.assertEqual(streamed[4096:4096 + 3840], b"\0\0" * 1920)
        self.assertEqual(streamed[-4096:], bytes(4096))
        self.audio.stop.assert_called_once()
        self.m.announcer.stop.assert_called_once_with("manual")

    def test_private_live_or_missing_grant_blocks_playback(self):
        self.m.save_policy(Policy(("喊话",), (), True, True, False))
        self.assertTrue(self.m.private)
        self.assertEqual(self.m.play_voice_message(b"\0\0" * 32, 9000, 30000), "denied")
        self.m.save_policy(Policy(("喊话",), (), False, True, False))
        self.m.live = SimpleNamespace(purpose="video")
        self.assertEqual(self.m.play_voice_message(b"\0\0" * 32, 9000, 30000), "denied")
        self.m.live = None
        self.m.save_policy(Policy(("喊话",), (), False, False, False))
        self.assertEqual(self.m.play_voice_message(b"\0\0" * 32, 9000, 30000), "denied")
        self.audio.write.assert_not_called()

    def test_expired_or_oversized_message_is_not_played(self):
        self.assertEqual(self.m.play_voice_message(b"\0\0" * 32, 9000, 9500), "expired")
        self.assertEqual(self.m.play_voice_message(b"\0\0" * (16000 * 10 + 1), 9000, 30000), "unsupported")
        self.audio.write.assert_not_called()


class AudioDeliveryTests(unittest.TestCase):
    def test_audio_worker_downloads_decodes_plays_and_marks_claim(self):
        commands = Commands(CONFIG, ":memory:", 900)
        self.addCleanup(commands.db.close)
        item = commands.take_audio(json.loads(Path("examples/feishu/private-audio.json").read_text("utf-8")), 1200)
        link = object.__new__(Link)
        link.output = SimpleNamespace(disconnects=1, download_audio=Mock(return_value=wav(frames=8000)))
        link.connected = lambda: True
        link._audio_lock = threading.Lock()
        link._audio_busy = True
        link.send = Mock()
        monitor = Mock()
        monitor.play_voice_message.return_value = "played"
        link._deliver_audio(monitor, commands, item, 1)
        self.assertEqual(len(monitor.play_voice_message.call_args.args[0]), 16000)
        self.assertFalse(link._audio_busy)
        link.send.assert_called_once_with("语音消息已播放。")
        row = commands.db.execute("SELECT status FROM voice_claims").fetchone()
        self.assertEqual(row[0], "played")

if __name__ == "__main__":
    unittest.main()

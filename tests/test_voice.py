from importlib.util import find_spec
from contextlib import redirect_stderr
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from board.pineacam import speaker
from spiderman.app.voice import VoiceInbox, decode_voice
from spiderman.device_adapter.speaker import Speaker
from spiderman.mocks.voice import AudioFixture, fixture, tone


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.event, self.binding = fixture()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = 1000
        self.output = AudioFixture()
        self.output.download_audio = Mock(return_value=tone())
        self.player = Mock(return_value="simulated")
        self.inbox = self.start()

    def start(self):
        return VoiceInbox(self.db, self.binding, self.output, self.player, clock=lambda: self.now)

    def test_once_including_restart_and_uncertain_receipts(self):
        self.player.side_effect = TimeoutError
        self.assertEqual(self.inbox.receive(self.event), "unknown")
        self.event["header"]["event_id"] = "retry"
        self.assertIsNone(self.start().receive(self.event))
        self.player.assert_called_once()
        self.output.download_audio.assert_called_once_with("om_fixture", "file_fixture")
        self.assertEqual(len(self.player.call_args.args[0]), 16000)
        self.assertNotIn("file_fixture", str(list(self.db.iterdump())))

    def test_unauthorized_corrupt_metadata_and_stale_never_download(self):
        for changes in ({"chat_id": "other"}, {"chat_type": "group"}, {"message_type": "file"},
                        {"content": '{"file_key":"../a","duration":20}'},
                        {"content": '{"file_key":"a","duration":10001}'},
                        {"content": '{"file_key":"a","duration":true}'},
                        {"content": '{"file_key":"a","duration":1,"duration":2}'}):
            event, _ = fixture()
            event["event"]["message"].update(changes)
            with self.assertRaises((ValueError, PermissionError)):
                self.inbox.receive(event)
        for self.now in (999, 31000):
            with self.assertRaises(ValueError):
                self.inbox.receive(self.event)
        self.output.download_audio.assert_not_called()

    def test_reconnect_or_slow_download_discards_audio(self):
        def download(*_):
            self.output.disconnects += 1
            self.output.reconnected_at = self.now
            return tone()
        self.output.download_audio.side_effect = download
        self.assertEqual(self.inbox.receive(self.event), "expired")
        with self.assertRaises(ValueError):
            self.inbox.receive(self.event)
        self.player.assert_not_called()

    def test_expiry_during_download(self):
        def delayed(*_):
            self.now += 30000
            return tone()
        self.output.download_audio.side_effect = delayed
        self.assertEqual(self.inbox.receive(self.event), "expired")
        self.player.assert_not_called()

    def test_rejection_distinguishes_download_from_format_without_logging_content(self):
        self.output.download_audio.side_effect = [OSError("private-error"), b"private-voice"]
        log = StringIO()
        with redirect_stderr(log):
            for key in ("m1", "m2"):
                self.event["event"]["message"]["message_id"] = key
                self.assertEqual(self.inbox.receive(self.event), "rejected")
        self.assertIn("at download", log.getvalue())
        self.assertIn("at unsupported_container", log.getvalue())
        self.assertNotIn("private", log.getvalue())
        self.player.assert_not_called()

    def test_bad_audio_never_reaches_speaker(self):
        for i, data in enumerate((b"", b"broken", tone()[:-4], tone(10001), tone(2000), bytes(1048577))):
            self.event["event"]["message"]["message_id"] = f"m{i}"
            self.output.download_audio.return_value = data
            self.assertEqual(self.inbox.receive(self.event), "rejected")
        self.player.assert_not_called()

    @staticmethod
    def opus(frames):
        import av
        buf = BytesIO()
        with av.open(buf, mode="w", format="ogg") as output:
            stream = output.add_stream("libopus", rate=48000)
            stream.codec_context.layout = "mono"
            for index in range(frames):
                frame = av.AudioFrame(format="s16", layout="mono", samples=960)
                frame.sample_rate = 48000
                frame.pts = index*960
                frame.planes[0].update(bytes(1920))
                output.mux(stream.encode(frame))
            output.mux(stream.encode(None))
        return buf.getvalue()

    @unittest.skipUnless(find_spec("av"), "optional media")
    def test_real_opus_roundtrip_and_truncation(self):
        data = self.opus(25)
        self.assertEqual(len(decode_voice(data, 500)), 16000)
        with self.assertRaises(ValueError):
            decode_voice(data[:-4], 500)

    @unittest.skipUnless(find_spec("av"), "optional media")
    def test_feishu_whole_second_opus_preserves_tail_but_never_exceeds_limit(self):
        data = self.opus(138)  # 2760 ms of locally generated silence
        self.assertEqual(len(decode_voice(data, 2000)), 2760 * 32)
        for duration in (1000, 2001, 2400, 4000):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                decode_voice(data, duration)
        with self.assertRaises(ValueError):
            decode_voice(self.opus(150), 2000)
        with self.assertRaises(ValueError):
            decode_voice(self.opus(501), 10000)
        with self.assertRaises(ValueError):
            decode_voice(tone(2760), 2000)
        with self.assertRaises(ValueError):
            decode_voice(data[:-1], 2000)

    def test_producer_consumer_match_source_deadline_and_size(self):
        example = json.loads(Path("examples/pineacam/voice-v1.json").read_text())
        data = example["header"].encode()+bytes.fromhex(example["pcm_hex"])
        play = Mock(return_value="submitted")
        def read(raw, source="simulated-pineacam", at=1000):
            return speaker.receive(BytesIO(raw), source, lambda: at, play)
        self.assertEqual(read(data)+"\n", example["reply"])
        for bad in (data[:-1], data+b"x", data.replace(b"v1", b"v2")):
            with self.assertRaises(ValueError):
                read(bad)
        with self.assertRaises(ValueError):
            read(data, "wrong")
        self.assertTrue(read(data, at=31000).endswith("expired"))
        play.assert_called_once()
        with patch("spiderman.device_adapter.speaker.subprocess.run") as run:
            run.side_effect = lambda *a, **kw: Mock(stdout=(read(kw["input"])+"\n").encode())
            self.assertEqual(Speaker(["ssh", "host"], {}, "simulated-pineacam")(bytes(320), 1000, 30000), "submitted")
            run.side_effect = None
            run.return_value.stdout = example["reply"].encode()
            with self.assertRaises(ValueError):
                Speaker(["ssh", "host"], {}, "simulated-pineacam")(bytes(320), 1000, 30000)

    def test_speaker_failure_never_logs_device_or_raw_diagnostics(self):
        log = StringIO()
        failure = subprocess.CalledProcessError(1, ["ssh", "private-host"],
                                               stderr=b"private-path: volume limit unavailable")
        with patch("spiderman.device_adapter.speaker.subprocess.run", side_effect=failure), redirect_stderr(log):
            with self.assertRaises(OSError):
                Speaker(["ssh", "private-host"], {}, "simulated-pineacam")(bytes(320), 1000, 30000)
        self.assertEqual(log.getvalue().strip(), "Speaker volume")

    def test_touch_stop_volume_and_release_on_failure(self):
        for result in (0, 1):
            player = Mock()
            player.volume.return_value = 43
            player.play.return_value = result
            def run():
                return speaker.write_audio(player, bytes(3200), lambda: True,
                                           Mock(side_effect=[False, True]), lambda _: None, restore=0)
            if result:
                with self.assertRaises(OSError):
                    run()
            else:
                self.assertEqual(run(), "stopped")
            self.assertEqual(player.volume.call_args_list, [call(45), call(0)])
            player.play.assert_called_once()
            player.reset.assert_called_once_with(False)

    def test_scaled_volume_never_calls_getter_and_keeps_tail(self):
        player = Mock()
        player.volume.side_effect = lambda value: 43 if value == 45 else value
        player.play.return_value = 0
        pcm = b"\x12\x34" * 3017
        status = speaker.write_audio(player, pcm, lambda: True, lambda: False, lambda _: None, restore=17)
        self.assertEqual(status, "submitted")
        self.assertEqual(player.volume.call_args_list, [call(45), call(17)])
        self.assertEqual(b"".join(c.args[0] for c in player.play.call_args_list),
                         bytes(speaker.BLOCK) + pcm + bytes(speaker.BLOCK))

    def test_muted_or_oversized_volume_never_plays(self):
        for value in (0, 46):
            player = Mock()
            player.volume.return_value = value
            with self.assertRaises(OSError):
                speaker.write_audio(player, bytes(320), lambda: True, lambda: False, restore=0)
            player.play.assert_not_called()
            self.assertEqual(player.volume.call_args_list, [call(45), call(0)])

    def test_expiry_during_warmup_does_not_submit_voice(self):
        player = Mock()
        player.volume.return_value = 43
        player.play.return_value = 0
        status = speaker.write_audio(player, b"\x01\x02", Mock(side_effect=[True, False]),
                                     lambda: False, lambda _: None, restore=0)
        self.assertEqual(status, "expired")
        player.play.assert_called_once_with(bytes(speaker.BLOCK))
        self.assertEqual(player.volume.call_args_list, [call(45), call(0)])

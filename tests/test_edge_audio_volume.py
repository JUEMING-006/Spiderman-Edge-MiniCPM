"""Offline tests for persistent board speaker volume."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from board.edge.live import Audio


class FakePlayer:
    def __init__(self, **_):
        self.volumes = []
        self.played = []
        self.reset_calls = []

    def volume(self, value):
        self.volumes.append(value)
        return value

    def play(self, pcm):
        self.played.append(bytes(pcm))
        return 0

    def reset(self, *_):
        self.reset_calls.append(True)


class BufferedPlayer(FakePlayer):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.period_frames = 4
        self.periods = 4
        self.remaining = self.period_frames * self.periods
        self.kwargs = kwargs

    def frame_size(self, count=1):
        return 2 * count

    def period_size(self):
        return self.period_frames

    def period_count(self):
        return self.periods

    def get_remaining_frames(self):
        return self.remaining

    def play(self, pcm):
        frames = len(pcm) // 2
        if frames > self.remaining:
            raise AssertionError("buffer overflow")
        self.remaining -= frames
        return super().play(pcm)


class FakeRecorder:
    def __init__(self, **_):
        self.current_volume = 100
        self.volumes = []

    def volume(self, value=None):
        if value is not None:
            self.volumes.append(value)
            self.current_volume = value
        return self.current_volume

    def record(self, _):
        return b"\x01\x02" * 8


class AudioVolumeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "audio_volume.txt"

    def test_default_and_persisted_volume_are_bounded(self):
        self.assertEqual(Audio(volume_path=self.path).volume_level(), 45)
        audio = Audio(volume_path=self.path)
        self.assertEqual(audio.set_volume(75), 75)
        self.assertEqual(self.path.read_text("ascii"), "75")
        self.assertEqual(Audio(volume_path=self.path).volume_level(), 75)
        for bad in (19, 101, "75", True, None):
            with self.assertRaises(ValueError):
                audio.set_volume(bad)
        self.path.write_text("999", encoding="ascii")
        self.assertEqual(Audio(volume_path=self.path).volume_level(), 45)

    def test_write_uses_selected_volume_and_restores_previous_on_stop(self):
        player = FakePlayer()
        app = ModuleType("maix.app")
        app.get_sys_config_kv = lambda *args: "80"
        maix_audio = ModuleType("maix.audio")
        maix_audio.Format = SimpleNamespace(FMT_S16_LE=2)
        maix_audio.Player = lambda **kwargs: player
        maix = ModuleType("maix")
        maix.app, maix.audio = app, maix_audio
        with patch.dict(sys.modules, {"maix": maix, "maix.app": app, "maix.audio": maix_audio}):
            audio = Audio(volume_path=self.path)
            audio.set_volume(75)
            audio.write(b"\x01\x02" * 8)
            audio.set_volume(85)
            self.assertEqual(player.volumes, [75, 85])
            self.assertEqual(player.played, [b"\x01\x02" * 8])
            audio.stop()
            self.assertEqual(player.reset_calls, [True])
            self.assertEqual(player.volumes[-1], 80)

    def test_live_speech_prebuffers_official_silence_before_first_frame(self):
        player = FakePlayer()
        app = ModuleType("maix.app")
        app.get_sys_config_kv = lambda *args: "80"
        maix_audio = ModuleType("maix.audio")
        maix_audio.Format = SimpleNamespace(FMT_S16_LE=2)
        maix_audio.Player = lambda **kwargs: player
        maix = ModuleType("maix")
        maix.app, maix.audio = app, maix_audio
        with patch.dict(sys.modules, {"maix": maix, "maix.app": app, "maix.audio": maix_audio}):
            audio = Audio(volume_path=self.path)
            pcm = b"\x01\x02" * 32
            audio.prebuffer()
            audio.write(pcm)
            self.assertEqual(player.played, [bytes(4096), pcm])
            audio.stop()

    def test_write_and_drain_use_player_buffer_space(self):
        player = BufferedPlayer()
        app = ModuleType("maix.app")
        app.get_sys_config_kv = lambda *args: "80"
        maix_audio = ModuleType("maix.audio")
        maix_audio.Format = SimpleNamespace(FMT_S16_LE=2)
        created = {}

        def factory(**kwargs):
            created.update(kwargs)
            return player

        maix_audio.Player = factory
        maix = ModuleType("maix")
        maix.app, maix.audio = app, maix_audio
        with patch.dict(sys.modules, {"maix": maix, "maix.app": app, "maix.audio": maix_audio}):
            audio = Audio(volume_path=self.path)
            pcm = b"\x01\x02" * 16
            audio.write(pcm)
            self.assertFalse(created.get("block", True))
            self.assertEqual(b"".join(player.played), pcm)
            self.assertTrue(all(len(chunk) == 8 for chunk in player.played))
            self.assertFalse(audio.drain(timeout=0.02))
            player.remaining = 16
            self.assertTrue(audio.drain(timeout=0.2))

    def test_live_microphone_uses_separate_gain_and_restores_original_volume(self):
        recorder = FakeRecorder()
        maix_audio = ModuleType("maix.audio")
        maix_audio.Format = SimpleNamespace(FMT_S16_LE=2)
        maix_audio.Recorder = lambda **kwargs: recorder
        maix = ModuleType("maix")
        maix.audio = maix_audio
        with patch.dict(sys.modules, {"maix": maix, "maix.audio": maix_audio}):
            audio = Audio(volume_path=self.path)
            self.assertEqual(audio.read(), b"\x01\x02" * 8)
            self.assertEqual(recorder.volumes, [Audio.MIC_INPUT_VOLUME])
            self.assertGreaterEqual(Audio.MIC_INPUT_VOLUME, 80)
            audio.stop()
            self.assertEqual(recorder.volumes, [Audio.MIC_INPUT_VOLUME, 100])
            self.assertEqual(recorder.current_volume, 100)


if __name__ == "__main__":
    unittest.main()

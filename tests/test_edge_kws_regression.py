"""MaixCAM2 Speech can report errors as return values without raising."""
from enum import Enum
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from board.edge.speech_wake import MaixSpeechRuntime


class _Err(Enum):
    ERR_NONE = 0
    ERR_RUNTIME = -1


class SpeechStartupTests(unittest.TestCase):
    def simulate_failure(self, init_result, kws_result):
        speech = Mock()
        speech.init.return_value = init_result
        speech.kws.return_value = kws_result
        speech.run.return_value = 0  # No active decoder if setup failed.
        nn = SimpleNamespace(
            Speech=Mock(return_value=speech),
            SpeechDevice=SimpleNamespace(DEVICE_MIC="mic"),
            SpeechDecoder=SimpleNamespace(DECODER_KWS="kws"),
        )
        runtime = MaixSpeechRuntime(nn)
        runtime._models_present = lambda: True
        runtime._run()
        kinds = [kind for kind, _ in runtime.drain()]
        self.assertNotIn("ready", kinds)
        self.assertIn("failed", kinds)
        speech.run.assert_not_called()
        speech.deinit.assert_called_once()
        return speech

    def test_mic_init_error_never_registers_decoder_or_announces_ready(self):
        speech = self.simulate_failure(-1, _Err.ERR_NONE)
        speech.kws.assert_not_called()

    def test_kws_config_error_never_announces_ready(self):
        speech = self.simulate_failure(_Err.ERR_NONE, _Err.ERR_RUNTIME)
        speech.kws.assert_called_once()

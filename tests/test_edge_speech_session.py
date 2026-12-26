"""Local worker tests with in-memory audio only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from board.edge.speech_session import Sensevoice, Endpoint
from board.edge.speech_wake import MaixSpeechRuntime


class SpeechSessionTests(unittest.TestCase):
    def test_worker_releases_vision_and_restores_after_result(self):
        from contextlib import nullcontext
        from board.edge.service import Monitor
        order = []
        runtime = Mock()
        runtime.drain.return_value = [("woke",""), ("timeout","")]
        runtime.stop.side_effect = lambda: order.append("stop") or True
        m = Monitor("fixture", lambda: nullcontext("cam"), Mock(), Mock(),
                    wake_runtime=runtime, wake_access=SimpleNamespace(enabled=True, error=""),
                    wake_vision_release=lambda: order.append("release"),
                    wake_vision_restore=lambda: order.append("restore"))
        self.addCleanup(m.close)
        m._sync_wake(1000)
        self.assertEqual(order, ["release", "restore"])
        self.assertEqual(m._open_camera(), "cam")
        self.assertEqual(order, ["release", "restore", "stop"])

    def test_low_noise_does_not_end_during_speech_or_after_a_click(self):
        detect = Endpoint()
        low = b"\x30\x00"*1600
        self.assertFalse(detect.done(b"\x01\x03"*1600))
        self.assertFalse(any(detect.done(low) for _ in range(15)))

    def test_detect_end_after_speech_not_during_short_pause(self):
        detect = Endpoint()
        for _ in range(12):
            self.assertFalse(detect.done(bytes(3200)))
        speech = b"\x40\x05\xc0\xfa"*800
        for data in [speech]*5 + [bytes(3200)]*4 + [speech]*6:
            self.assertFalse(detect.done(data))
        decisions = [detect.done(bytes(3200)) for _ in range(10)]
        self.assertIn(True, decisions)
        self.assertFalse(any(decisions[:5]))

    def test_worker_reuses_one_model_and_no_cloud(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/"model.mud").write_text("[basic]\nmodel_npu = sensevoice.axmodel\n")
            (root/"sensevoice.axmodel").touch()
            (root/"SenseVoiceAx.py").write_text(
                "class SenseVoiceAx:\n"
                " def __init__(self,*a,**kw): self.n=0\n"
                " def infer_waveform(self,pcm,language):\n"
                "  assert len(pcm)==16000\n"
                "  self.n+=1\n"
                "  return ['query'+str(self.n)]\n")
            # The test worker needs no binary dependencies.
            (root/"numpy.py").write_text(
                "class Samples:\n"
                " def __init__(self,n): self.n=n\n"
                " def astype(self,x): return self\n"
                " def __truediv__(self,x): return range(self.n)\n"
                "float32=float\n"
                "def frombuffer(data,dtype):return Samples(len(data)//2)\n")
            c=Sensevoice(model=str(root/"model.mud"),stream=False)
            try:
                c.start()
                self.assertTrue(c.is_ready(block=True))
                self.assertEqual(c.refer(audio_data=bytes(32000)), "query1")
                self.assertEqual(c.refer(audio_data=bytes(32000)), "query2")
                with self.assertRaises(ValueError):
                    c.refer(audio_data=b"x"*500000)
            finally:
                c.stop()
            self.assertIsNone(c.process)

    def test_each_utterance_releases_full_npu_before_keyword_listener(self):
        client = Mock()
        client.is_ready.return_value = True
        client.refer.return_value = "状态"
        factory = Mock(return_value=client)
        recorder = Mock()
        recorder.record.return_value = bytes(3200)
        runtime = MaixSpeechRuntime(Mock(), app_module=Mock(),
            audio_module=SimpleNamespace(Recorder=lambda **kw: recorder),
            sensevoice_module=SimpleNamespace(Sensevoice=factory), private_worker=True)
        for _ in range(2):
            self.assertEqual(runtime._recognize(), ("transcript","状态"))
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(client.start.call_count, 2)
        self.assertEqual(client.stop.call_count, 2)
        runtime.app.set_sys_config_kv.assert_not_called()
        self.assertTrue(runtime.stop())
        self.assertEqual(client.stop.call_count, 2)

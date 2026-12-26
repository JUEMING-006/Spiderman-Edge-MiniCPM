"""Official Maix-Speech adapter and verified MAP language routing."""
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from board.edge.map_session import MapSession, TEXT_MODEL
from board.edge.speech_wake import MaixSpeechRuntime, SpeechConfig
from board.edge.wake_assistant import (
    AssistantFacts,
    LocalAssistant,
    VerifiedAssistant,
)
from spiderman.agent.voice import MapLanguageBackend


NOW = 1_700_000_000_000


def facts():
    return AssistantFacts(
        now_ms=NOW,
        status_text="值守中",
        people_available=True,
        people_count=1,
        hazards_available=True,
        active_hazards=(),
        archive_available=True,
        events_available=True,
        records=(),
        events=(),
        inspection=None,
    )


class MapLanguageBackendTests(unittest.TestCase):
    def test_returns_only_a_validated_intent_and_sends_verified_answers(self):
        captured = []

        def complete_json(system, user):
            captured.append((system, user))
            return {"intent": "recent_anomaly"}

        backend = MapLanguageBackend(complete_json)
        verified = {
            "recent_anomaly": "最近 10 分钟没有新增异常。",
            "current_status": "当前未设防。",
            "unknown": "目前只能查询本地状态。",
        }
        self.assertEqual(
            backend.interpret("小巡，刚才有啥动静", verified),
            {"intent": "recent_anomaly"},
        )
        self.assertIn("刚才有啥动静", captured[0][1])
        self.assertIn("最近 10 分钟没有新增异常", captured[0][1])
        self.assertNotIn("MODELBEST", captured[0][0])

    def test_rejects_unlisted_intent_and_unexpected_fields(self):
        for reply in (
            {"intent": "open_camera"},
            {"intent": "current_status", "text": "我会打开摄像头"},
            {"intent": 1},
        ):
            with self.subTest(reply=reply):
                backend = MapLanguageBackend(lambda _system, _user, value=reply: value)
                with self.assertRaises(ValueError):
                    backend.interpret("小巡，刚才有什么情况", {
                        "current_status": "当前未设防。",
                        "unknown": "目前只能查询本地状态。",
                    })


class MapTextSessionTests(unittest.TestCase):
    def test_uses_official_text_model_once_without_media_or_retry(self):
        completed = []

        class Model:
            def __init__(self, model_id, key, timeout_s):
                self.model_id = model_id
                self.key = key
                self.timeout_s = timeout_s
                self.calls = 0

            def complete_json(self, system, user):
                self.calls += 1
                completed.append((self.model_id, self.key, system, user))
                return {"intent": "recent_anomaly"}

        session = MapSession("fixture-binding")
        with (
            patch.object(
                session,
                "_load",
                return_value=(None, {"key": "fixture-key"}),
            ),
            patch(
                "spiderman.agent.minicpm.MiniCPM.from_map",
                side_effect=lambda **kwargs: Model(**kwargs),
            ) as factory,
        ):
            result = session.complete_text_json(
                "只返回 intent", '{"question":"刚才有什么动静"}')

        self.assertEqual(result, {"intent": "recent_anomaly"})
        factory.assert_called_once()
        self.assertEqual(factory.call_args.kwargs["model_id"], TEXT_MODEL)
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0][0], "MiniCPM5-1B")
        self.assertEqual(completed[0][1], "fixture-key")


class VerifiedAssistantTests(unittest.TestCase):
    def test_language_model_selects_an_intent_but_cannot_change_local_facts(self):
        calls = []

        class Language:
            def interpret(self, question, verified):
                calls.append((question, dict(verified)))
                return {"intent": "recent_anomaly"}

        assistant = VerifiedAssistant(LocalAssistant(), Language())
        answer = assistant.answer("小巡，方才可有值得关注之事", facts())
        self.assertEqual(answer, "小巡：最近 10 分钟本次启动后的本地事件中没有新增异常；未查询云端或模型。")
        self.assertEqual(calls[0][0], "小巡，方才可有值得关注之事")
        self.assertIn("current_status", calls[0][1])
        self.assertNotIn("open_camera", calls[0][1])

    def test_known_local_phrase_does_not_need_a_billable_model_call(self):
        class Language:
            def interpret(self, _question, _verified):
                raise AssertionError("known local phrase must not call MAP")

        answer = VerifiedAssistant(LocalAssistant(), Language()).answer(
            "小巡，现在有人吗", facts())
        self.assertIn("当前画面检测到 1 人，身份未确认", answer)

    def test_model_failure_or_invalid_output_falls_back_to_verified_refusal(self):
        class Broken:
            def interpret(self, _question, _verified):
                raise TimeoutError

        class Invalid:
            def interpret(self, _question, _verified):
                return {"intent": "open_camera"}

        for language in (Broken(), Invalid(), None):
            with self.subTest(language=type(language).__name__):
                answer = VerifiedAssistant(LocalAssistant(), language).answer(
                    "小巡，帮我打开摄像头", facts())
                self.assertIn("不会自动拍照、上传或改变权限", answer)
                self.assertNotIn("已打开", answer)


class _FakeSpeech:
    instances = []
    script = None
    fail_deinit = False

    def __init__(self, path):
        self.path = path
        self.device = None
        self.kws_callback = None
        self.deinit_calls = []
        self.run_count = 0
        type(self).instances.append(self)

    def init(self, device):
        self.device = device

    def kws(self, words, gates, callback, similar):
        self.words = tuple(words)
        self.gates = tuple(gates)
        self.kws_callback = callback
        self.similar = similar

    def run(self, frames):
        self.run_count += 1
        if self.script is not None:
            if self.script:
                self.kws_callback([self.script.pop(0)], 1)
        elif self.run_count <= 3:
            self.kws_callback([0.95], 1)
        time.sleep(0.002)
        return frames

    def dec_deinit(self, decoder):
        self.deinit_calls.append(decoder)
        if self.fail_deinit:
            raise OSError("decoder release failed")

    def deinit(self):
        self.deinit_calls.append("all")


class FakeNN:
    Speech = _FakeSpeech

    class SpeechDevice:
        DEVICE_MIC = "mic"

    class SpeechDecoder:
        DECODER_KWS = "kws"


class FakeApp:
    def __init__(self):
        self.ai_isp = "1"
        self.writes = []
        self.fail_restore = False

    def get_sys_config_kv(self, group, key, default):
        if (group, key) == ("npu", "ai_isp"):
            return self.ai_isp
        return default

    def set_sys_config_kv(self, group, key, value):
        if (group, key) != ("npu", "ai_isp"):
            raise AssertionError("unexpected config write")
        if value == "1" and self.fail_restore:
            raise OSError("ai isp restore failed")
        self.writes.append(value)
        self.ai_isp = value


class FakeAudio:
    calls = []

    class Recorder:
        def __init__(self, *, sample_rate, channel):
            self.sample_rate = sample_rate
            self.channel = channel
            type(self).owner.calls.append(("init", sample_rate, channel))

        def record(self, duration_ms):
            type(self).owner.calls.append(("record", duration_ms))
            return b"\x01\x00" * 1_600


class FakeSenseVoice:
    clients = []
    fail_stop = False
    start_entered = None
    release_start = None

    class Client:
        def __init__(self, *, model, stream):
            self.model = model
            self.stream = stream
            self.polls = 0
            self.refer_lengths = []
            self.stopped = False
            type(self).owner.clients.append(self)

        def start(self):
            if FakeSenseVoice.start_entered is not None:
                FakeSenseVoice.start_entered.set()
                FakeSenseVoice.release_start.wait(2)
            self.started = True

        def is_ready(self, block=False):
            self.polls += 1
            return self.polls >= 2

        def refer(self, *, audio_data):
            self.refer_lengths.append(len(audio_data))
            return "小巡，刚才有异常吗"

        def stop(self):
            if FakeSenseVoice.fail_stop:
                raise OSError("sensevoice release failed")
            self.stopped = True

    def __init__(self, model):
        self.model = model
        self.Client.owner = self
        self.Sensevoice = self.Client


class SpeechRuntimeTests(unittest.TestCase):
    def setUp(self):
        _FakeSpeech.instances.clear()
        _FakeSpeech.script = None
        _FakeSpeech.fail_deinit = False
        FakeAudio.calls.clear()
        FakeAudio.Recorder.owner = FakeAudio
        FakeSenseVoice.clients.clear()
        FakeSenseVoice.fail_stop = False
        FakeSenseVoice.start_entered = None
        FakeSenseVoice.release_start = None

    def wait_for(self, runtime, kind, timeout=2.0):
        deadline = time.monotonic() + timeout
        events = []
        while time.monotonic() < deadline:
            events.extend(runtime.drain())
            if any(event[0] == kind for event in events):
                return events
            time.sleep(0.005)
        self.fail(
            f"runtime did not emit {kind}: state={runtime.view()} events={events}"
        )

    def test_kws_then_on_demand_sensevoice_releases_and_restores_resources(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            app = FakeApp()
            sensevoice = FakeSenseVoice(str(sense))
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=app,
                audio_module=FakeAudio,
                sensevoice_module=sensevoice,
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            try:
                self.assertTrue(runtime.start())
                events = self.wait_for(runtime, "woke")
                self.assertIn(("woke", ""), events)
                self.assertEqual(app.writes, [])
                self.assertEqual(FakeAudio.calls, [])
                self.assertTrue(runtime.begin_utterance())
                events = self.wait_for(runtime, "transcript")
                transcript = next(value for kind, value in events if kind == "transcript")
                self.assertEqual(transcript, "小巡，刚才有异常吗")
                speech = _FakeSpeech.instances[0]
                self.assertEqual(speech.path, str(kws))
                self.assertEqual(speech.device, "mic")
                self.assertEqual(speech.words, ("xiao3 xun2",))
                self.assertEqual(app.writes, ["0", "1"])
                self.assertEqual(app.ai_isp, "1")
                self.assertEqual(FakeAudio.calls[1:], [("record", 100)] * 10)
                self.assertEqual(
                    FakeSenseVoice.clients[0].refer_lengths,
                    [32_000],
                )
                self.assertTrue(FakeSenseVoice.clients[0].stopped)
            finally:
                self.assertTrue(runtime.stop())
            self.assertIn("kws", speech.deinit_calls)
            self.assertIn("all", speech.deinit_calls)

    def test_missing_official_model_fails_before_microphone_initialization(self):
        app = FakeApp()
        runtime = MaixSpeechRuntime(
            FakeNN,
            app_module=app,
            audio_module=FakeAudio,
            sensevoice_module=FakeSenseVoice("unused"),
            config=SpeechConfig(
                kws_model="/definitely/missing/model.mud",
                sensevoice_model="/definitely/missing/sensevoice/model.mud",
            ),
        )
        self.assertTrue(runtime.start())
        events = self.wait_for(runtime, "failed")
        self.assertIn(("failed", "model_missing"), events)
        self.assertEqual(_FakeSpeech.instances, [])
        self.assertEqual(FakeAudio.calls, [])
        self.assertEqual(app.writes, [])
        self.assertTrue(runtime.stop())

    def test_official_negative_kws_deduplication_does_not_clear_a_hit(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            _FakeSpeech.script = [0.95, -1.0, 0.95]
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=FakeApp(),
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    consecutive_hits=2,
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            try:
                self.assertTrue(runtime.start())
                self.assertIn(("woke", ""), self.wait_for(runtime, "woke"))
            finally:
                self.assertTrue(runtime.stop())

    def test_cancelled_wake_does_not_leave_the_gate_listening(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=FakeApp(),
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    cooldown_ms=0,
                    record_ms=1_000,
                    resource_wait_ms=1_000,
                ),
            )
            try:
                self.assertTrue(runtime.start())
                self.assertIn(("woke", ""), self.wait_for(runtime, "woke"))
                _FakeSpeech.script = [0.95]
                self.assertTrue(runtime.cancel_utterance())
                self.assertIn(("woke", ""), self.wait_for(runtime, "woke"))
            finally:
                self.assertTrue(runtime.stop())

    def test_kws_release_failure_remains_owned_until_retry_succeeds(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            _FakeSpeech.fail_deinit = True
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=FakeApp(),
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            self.assertTrue(runtime.start())
            self.assertIn(("ready", ""), self.wait_for(runtime, "ready"))
            self.assertFalse(runtime.stop())
            self.assertEqual(runtime.view()["state"], "release_required")
            self.assertEqual(runtime.view()["code"], "microphone_release_failed")
            _FakeSpeech.fail_deinit = False
            self.assertTrue(runtime.stop())

    def test_sensevoice_release_failure_blocks_until_retry(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            FakeSenseVoice.fail_stop = True
            app = FakeApp()
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=app,
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            self.assertTrue(runtime.start())
            self.wait_for(runtime, "woke")
            self.assertTrue(runtime.begin_utterance())
            self.assertIn(
                ("failed", "sensevoice_release_failed"),
                self.wait_for(runtime, "failed"),
            )
            self.assertFalse(runtime.stop())
            self.assertEqual(runtime.view()["code"], "sensevoice_release_failed")
            self.assertEqual(app.ai_isp, "1")
            FakeSenseVoice.fail_stop = False
            self.assertTrue(runtime.stop())

    def test_ai_isp_restore_failure_remains_visible_until_readback(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            app = FakeApp()
            app.fail_restore = True
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=app,
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            self.assertTrue(runtime.start())
            self.wait_for(runtime, "woke")
            self.assertTrue(runtime.begin_utterance())
            self.assertIn(
                ("failed", "ai_isp_restore_failed"),
                self.wait_for(runtime, "failed"),
            )
            self.assertFalse(runtime.stop())
            self.assertEqual(app.ai_isp, "0")
            app.fail_restore = False
            self.assertTrue(runtime.stop())
            self.assertEqual(app.ai_isp, "1")

    def test_stop_during_sensevoice_start_never_opens_the_microphone(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            FakeSenseVoice.start_entered = threading.Event()
            FakeSenseVoice.release_start = threading.Event()
            app = FakeApp()
            runtime = MaixSpeechRuntime(
                FakeNN,
                app_module=app,
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            self.assertTrue(runtime.start())
            self.wait_for(runtime, "woke")
            self.assertTrue(runtime.begin_utterance())
            self.assertTrue(FakeSenseVoice.start_entered.wait(1))
            self.assertFalse(runtime.stop(timeout_s=0))
            FakeSenseVoice.release_start.set()
            self.assertTrue(runtime.stop(timeout_s=2))
            self.assertEqual(FakeAudio.calls, [])
            self.assertEqual(app.ai_isp, "1")

    def test_hardware_kws_release_does_not_require_a_missing_deinit_method(self):
        class HardwareSpeech:
            released = []

            def __init__(self, path):
                self.path = path

            def init(self, device):
                self.device = device

            def kws(self, words, gates, callback, similar):
                self.words = words

            def run(self, frames):
                time.sleep(.002)
                return frames

            def dec_deinit(self, decoder):
                self.released.append(decoder)

        class HardwareNN:
            Speech = HardwareSpeech

            class SpeechDevice:
                DEVICE_MIC = "mic"

            class SpeechDecoder:
                DECODER_KWS = "kws"

        with TemporaryDirectory() as folder:
            root = Path(folder)
            kws = root / "am.mud"
            kws.write_bytes(b"fixture")
            sense = root / "model.mud"
            sense.write_bytes(b"fixture")
            runtime = MaixSpeechRuntime(
                HardwareNN,
                app_module=FakeApp(),
                audio_module=FakeAudio,
                sensevoice_module=FakeSenseVoice(str(sense)),
                config=SpeechConfig(
                    kws_model=str(kws),
                    sensevoice_model=str(sense),
                    record_ms=1_000,
                    resource_wait_ms=500,
                ),
            )
            self.assertTrue(runtime.start())
            self.wait_for(runtime, "ready")
            self.assertTrue(runtime.stop())
            self.assertEqual(HardwareSpeech.released, ["kws"])


if __name__ == "__main__":
    unittest.main()

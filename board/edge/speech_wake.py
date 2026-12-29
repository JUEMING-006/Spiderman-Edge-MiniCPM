"""Local KWS followed by on-demand SenseVoice for “小巡”.

The worker owns the microphone while KWS is listening. A wake releases that
decoder, waits for the caller to release camera/NPU consumers, records one
bounded utterance in memory, and runs the installed official SenseVoice model.
No audio is written to disk or sent to a cloud model.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from pathlib import Path
import stat
import threading
import time

try:
    from .wake_assistant import WakeConfig, WakeGate
    from .speech_session import Endpoint
except ImportError:
    from wake_assistant import WakeConfig, WakeGate
    from speech_session import Endpoint


@dataclass(frozen=True)
class SpeechConfig:
    kws_model: str = "/root/models/am_3332_192_int8.mud"
    sensevoice_model: str = "/root/models/sensevoice-maixcam2/model.mud"
    keyword: str = "xiao3 xun2"
    decoder_gate: float = 0.1
    # Synthetic "小巡" scores ~0.14 on the bundled MaixCAM2 acoustic model.
    threshold: float = 0.12
    # Maix-Speech emits one positive hit per keyword occurrence and uses a
    # negative value to deduplicate following frames.
    consecutive_hits: int = 1
    max_gap_ms: int = 350
    utterance_timeout_ms: int = 6_000
    cooldown_ms: int = 2_000
    record_ms: int = 4_000
    startup_timeout_ms: int = 30_000
    resource_wait_ms: int = 3_000

    def __post_init__(self):
        if (not isinstance(self.kws_model, str) or not self.kws_model
                or not isinstance(self.sensevoice_model, str)
                or not self.sensevoice_model
                or not isinstance(self.keyword, str) or not self.keyword
                or len(self.keyword) > 80
                or not 0.01 <= self.decoder_gate < 1
                or type(self.record_ms) is not int
                or not 1_000 <= self.record_ms <= 8_000
                or type(self.startup_timeout_ms) is not int
                or not 5_000 <= self.startup_timeout_ms <= 45_000
                or type(self.resource_wait_ms) is not int
                or not 500 <= self.resource_wait_ms <= 5_000):
            raise ValueError("invalid speech configuration")
        WakeConfig(
            threshold=self.threshold,
            consecutive_hits=self.consecutive_hits,
            max_gap_ms=self.max_gap_ms,
            utterance_timeout_ms=self.utterance_timeout_ms,
            cooldown_ms=self.cooldown_ms,
        )


def _regular(path):
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode)


def _clean_transcript(value, maximum=200):
    if not isinstance(value, str):
        return ""
    text = "".join(" " if ord(char) < 32 or ord(char) == 127 else char
                   for char in value)
    return " ".join(text.split())[:maximum]


class _ReleaseRequired(RuntimeError):
    """A decoder could not be released before the next audio owner starts."""


class MaixSpeechRuntime:
    """Own one local wake listener and one bounded on-demand ASR session."""

    def __init__(
        self,
        nn_module,
        *,
        app_module=None,
        audio_module=None,
        sensevoice_module=None,
        reply=None,
        private_worker=False,
        isolated_kws=False,
        kws_process_factory=None,
        config=None,
        clock_ms=None,
    ):
        self.nn = nn_module
        self.app = app_module
        self.audio = audio_module
        self.sensevoice = sensevoice_module
        self.reply = reply
        self.private_worker = private_worker
        self.isolated_kws = bool(isolated_kws)
        self._kws_process_factory = kws_process_factory
        self._reply_event = threading.Event()
        self._parts = ()
        self.config = config or SpeechConfig()
        self._clock_ms = clock_ms or (lambda: time.monotonic_ns() // 1_000_000)
        self._events = deque(maxlen=32)
        self._events_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._listen_event = threading.Event()
        self._utterance_decision = None
        self._thread = None
        self._speech = None
        self._kws_worker = None
        self._kws_release_deferred = False
        self._voice_client = None
        self._ai_isp_original = None
        self._gate = WakeGate(WakeConfig(
            threshold=self.config.threshold,
            consecutive_hits=self.config.consecutive_hits,
            max_gap_ms=self.config.max_gap_ms,
            utterance_timeout_ms=self.config.utterance_timeout_ms,
            cooldown_ms=self.config.cooldown_ms,
        ))
        self._state = "stopped"
        self._code = "stopped"
        self._wake_pending = False

    def _emit(self, kind, value=""):
        with self._events_lock:
            self._events.append((kind, value))

    def drain(self):
        with self._events_lock:
            events = list(self._events)
            self._events.clear()
        return events

    def view(self):
        gate = self._gate.view()
        return {
            "state": self._state,
            "code": self._code,
            "wake_id": gate.get("wake_id"),
        }

    def start(self):
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            if (self._speech is not None or self._voice_client is not None
                    or self._ai_isp_original is not None
                    or self._kws_worker is not None):
                self._state = "release_required"
                self._code = "microphone_busy"
                return False
            # Cooldown and listening state belong to one resident session.
            # An explicit stop/start must not inherit an old Gate.
            self._gate = WakeGate(WakeConfig(
                threshold=self.config.threshold,
                consecutive_hits=self.config.consecutive_hits,
                max_gap_ms=self.config.max_gap_ms,
                utterance_timeout_ms=self.config.utterance_timeout_ms,
                cooldown_ms=self.config.cooldown_ms,
            ))
            self._stop_event = threading.Event()
            self._listen_event = threading.Event()
            self._utterance_decision = None
            self._wake_pending = False
            self._state = "starting"
            self._code = "starting"
            self._thread = threading.Thread(
                target=self._run,
                name="edge-speech-wake",
                daemon=True,
            )
            self._thread.start()
            return True

    def request_stop(self):
        """Signal the listener to leave without waiting for hardware teardown."""
        with self._lifecycle_lock:
            if self._thread is None:
                return True
            self._stop_event.set()
            self._listen_event.set()
            self._reply_event.set()
            return True

    def stop(self, timeout_s=12.0):
        if type(timeout_s) not in (int, float) or not 0 <= timeout_s <= 20:
            raise ValueError("invalid stop timeout")
        with self._lifecycle_lock:
            thread = self._thread
            if thread is None:
                released, code = self._release_pending_resources()
                if not released:
                    self._state = "release_required"
                    self._code = code
                    return False
                self._state = "stopped"
                self._code = "stopped"
                return True
            was_alive = thread.is_alive()
            self._stop_event.set()
            self._listen_event.set()
            self._reply_event.set()
        thread.join(timeout_s)
        alive = thread.is_alive()
        with self._lifecycle_lock:
            if alive:
                self._state = "release_required"
                self._code = "microphone_busy"
                return False
            deferred = was_alive and self._kws_release_deferred
            self._kws_release_deferred = False
            released, code = self._release_pending_resources(
                retry_kws=not deferred
            )
            if not released:
                self._state = "release_required"
                self._code = code
                return False
            self._thread = None
            self._state = "stopped"
            self._code = "stopped"
            return True

    def ask(self):
        """A physical tap may trigger only an already authorized listener."""
        with self._lifecycle_lock:
            if self._state != "idle" or self._stop_event.is_set() or self._wake_pending:
                return False
            self._wake_pending = True
            return True

    def give_reply(self, parts):
        with self._lifecycle_lock:
            if (self._state != "answering" or self._stop_event.is_set()
                    or self._reply_event.is_set()):
                return False
            self._parts = parts
            self._reply_event.set()
            return True

    def _say(self, parts):
        if self._stop_event.is_set():
            return
        self._state = "speaking"
        try:
            played = self.reply.play(parts, self._stop_event)
        except Exception:
            played = False
        if not played and not self._stop_event.is_set():
            self._emit("playback_failed")

    def begin_utterance(self):
        """Allow recording only after the caller releases vision resources."""
        with self._lifecycle_lock:
            if self._state != "waiting_resource" or self._stop_event.is_set():
                return False
            self._utterance_decision = True
            self._listen_event.set()
            return True

    def cancel_utterance(self):
        """Reject one wake without opening SenseVoice or the microphone."""
        with self._lifecycle_lock:
            if self._state != "waiting_resource":
                return False
            self._utterance_decision = False
            self._gate.cancel("cancelled", now_ms=self._clock_ms())
            self._listen_event.set()
            return True

    def _models_present(self):
        return (_regular(self.config.kws_model)
                and _regular(self.config.sensevoice_model))

    def _run(self):
        failure = None
        skip_worker_retry = False
        try:
            if not self._models_present():
                failure = "model_missing"
                raise _ReleaseRequired(failure)
            while not self._stop_event.is_set():
                if self.isolated_kws:
                    try:
                        self._run_kws_isolated()
                    except _ReleaseRequired:
                        if self._kws_worker is not None:
                            skip_worker_retry = True
                            self._kws_release_deferred = True
                        raise
                else:
                    speech = self._open_kws()
                    try:
                        self._run_kws(speech)
                    finally:
                        if not self._release_decoders(speech):
                            raise _ReleaseRequired("microphone_release_failed")
                        self._speech = None
                        # MaixPy releases the microphone in Speech's destructor.
                        del speech
                if self._stop_event.is_set():
                    break
                self._wake_pending = False
                self._state = "waiting_resource"
                self._code = "woke"
                self._emit("woke", "")
                if not self._wait_for_resource():
                    if self._stop_event.is_set():
                        break
                    if self._utterance_decision is False:
                        self._utterance_decision = None
                        self._wake_pending = False
                        continue
                    self._gate.cancel("timeout", now_ms=self._clock_ms())
                    self._emit("timeout", "")
                    continue
                self._utterance_decision = None
                if self.private_worker:
                    # Overlap full-NPU startup with the cue and recording. The
                    # keyword engine cannot coexist with SenseVoice on MaixCAM2.
                    self._prepare_client()
                if self.reply is not None:
                    self._say(("ack",))
                    if self._stop_event.is_set():
                        break
                kind, value = self._recognize()
                now = self._clock_ms()
                if kind == "transcript":
                    self._gate.finish(now)
                elif kind == "timeout":
                    self._gate.cancel("timeout", now_ms=now)
                elif kind == "failed":
                    self._gate.cancel("speech_failed", now_ms=now)
                else:
                    self._gate.cancel("cancelled", now_ms=now)
                    break
                if kind == "failed":
                    failure = value or "speech_unavailable"
                    break
                if self.reply is not None and kind == "transcript":
                    self._parts = ()
                    self._reply_event.clear()
                    self._state = "answering"
                    self._emit(kind, value)
                    if not self._stop_event.is_set():
                        self._reply_event.wait(15)
                        self._say(self._parts or ("unavailable",))
                else:
                    self._emit(kind, value)
                    if self.reply is not None and kind == "timeout":
                        self._say(("timeout",))
                self._state = "restarting"
                self._code = "restarting"
        except _ReleaseRequired as exc:
            failure = str(exc) or "speech_unavailable"
        except AttributeError:
            failure = "speech_unavailable"
        except Exception:
            failure = "speech_run_failed"
        finally:
            self._wake_pending = False
            released, release_code = self._release_pending_resources(
                retry_kws=not skip_worker_retry
            )
            if not released:
                failure = release_code
                self._state = "release_required"
                self._code = release_code
            elif self._kws_worker is not None:
                self._state = "release_required"
                self._code = "microphone_release_failed"
            elif failure is not None:
                self._state = "failed"
                self._code = failure[:40]
            else:
                self._state = "stopped"
                self._code = "stopped"
            if failure is not None:
                # Emit only after the final release attempt. Monitor will call
                # stop() before treating the microphone as available.
                self._emit("failed", failure[:40])

    def _open_kws(self):
        Speech = getattr(self.nn, "Speech", None)
        device = getattr(getattr(self.nn, "SpeechDevice", None), "DEVICE_MIC", None)
        if Speech is None or device is None:
            raise AttributeError("speech api unavailable")
        speech = Speech(self.config.kws_model)
        self._speech = speech
        initialized = speech.init(device)
        if getattr(initialized, "value", initialized) not in (None, 0):
            raise _ReleaseRequired("mic_init_failed")
        configured = speech.kws(
            (self.config.keyword,),
            (self.config.decoder_gate,),
            self._on_kws,
            True,
        )
        if getattr(configured, "value", configured) not in (None, 0):
            raise _ReleaseRequired("kws_config_failed")
        self._state = "idle"
        self._code = "listening_for_wake"
        self._emit("ready", "")
        return speech

    def _run_kws(self, speech):
        while not self._stop_event.is_set() and not self._wake_pending:
            frames = speech.run(1)
            if type(frames) is not int or frames < 1:
                raise OSError("speech run ended")
            # Give the display, SDK and control thread time between native calls.
            if not self._wake_pending:
                self._stop_event.wait(.005)

    def _run_kws_isolated(self):
        worker = None
        released = True
        try:
            if self._kws_worker is None:
                if self._kws_process_factory is not None:
                    worker = self._kws_process_factory()
                else:
                    try:
                        from .kws_worker import KwsProcess
                    except ImportError:
                        from kws_worker import KwsProcess
                    worker = KwsProcess(self.config)
                self._kws_worker = worker
            else:
                worker = self._kws_worker
            if not worker.start():
                raise _ReleaseRequired("kws_start_failed")

            deadline = (
                time.monotonic() + self.config.startup_timeout_ms / 1000
            )
            while not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _ReleaseRequired("kws_start_timeout")
                message = worker.receive(min(0.1, remaining))
                if message is None:
                    continue
                kind, value = message
                if kind == "ready":
                    self._state = "idle"
                    self._code = "listening_for_wake"
                    self._emit("ready", "")
                    break
                if kind in ("failed", "eof"):
                    raise _ReleaseRequired(
                        value if kind == "failed" else "kws_process_exited"
                    )
                raise _ReleaseRequired("kws_protocol_error")
            else:
                return

            while not self._stop_event.is_set() and not self._wake_pending:
                message = worker.receive(0.1)
                if message is None:
                    continue
                kind, value = message
                if kind == "score":
                    if (type(value) not in (int, float)
                            or not math.isfinite(value)):
                        raise _ReleaseRequired("kws_protocol_error")
                    self._on_kws((value,), 1)
                elif kind == "released":
                    raise _ReleaseRequired("kws_process_exited")
                elif kind == "failed":
                    raise _ReleaseRequired(
                        value if isinstance(value, str)
                        and 0 < len(value) <= 40
                        else "kws_process_failed"
                    )
                elif kind == "eof":
                    raise _ReleaseRequired("kws_process_exited")
                elif kind != "ready":
                    raise _ReleaseRequired("kws_protocol_error")
        finally:
            if self._kws_worker is not None:
                released = bool(self._kws_worker.stop(timeout=0.1))
                if released:
                    self._kws_worker = None
        if not released:
            raise _ReleaseRequired("microphone_release_failed")

    def _wait_for_resource(self):
        deadline = time.monotonic() + self.config.resource_wait_ms / 1000
        while not self._stop_event.is_set():
            if self._listen_event.wait(.05):
                self._listen_event.clear()
                return self._utterance_decision is True
            if time.monotonic() >= deadline:
                return False
        return False

    def _on_kws(self, data, length=None):
        if self._stop_event.is_set():
            return
        try:
            probability = data[0]
            # Maix-Speech reports already-emitted keyword frames as a
            # negative value. It is a deduplication marker, not a low score.
            if isinstance(probability, (int, float)) and probability < 0:
                return
            if self._gate.observe(probability, self._clock_ms(), enabled=True):
                self._wake_pending = True
        except Exception:
            self._gate.cancel("invalid_kws")

    def _prepare_client(self):
        if self._voice_client is not None:
            return self._voice_client
        if self.app is None or self.audio is None or self.sensevoice is None:
            raise AttributeError("recognition api unavailable")
        if not self.private_worker:
            original = str(self.app.get_sys_config_kv("npu", "ai_isp", "1"))
            if original not in ("0", "1"):
                raise ValueError("unexpected ai_isp value")
            if original != "0":
                self._ai_isp_original = original
                self.app.set_sys_config_kv("npu", "ai_isp", "0")
        client = self.sensevoice.Sensevoice(model=self.config.sensevoice_model, stream=False)
        self._voice_client = client
        self._state = "preparing"
        client.start()
        return client

    def _recognize(self):
        recorder = None
        result = ("failed", "sensevoice_unavailable")
        try:
            client = self._prepare_client()
            if self._stop_event.is_set():
                result = ("cancelled", "")
            else:
                recorder = self.audio.Recorder(sample_rate=16000, channel=1)
                self._state = "recording"
                raw = bytearray()
                endpoint = Endpoint()
                for offset in range(0, self.config.record_ms, 100):
                    if self._stop_event.is_set():
                        break
                    block = recorder.record(min(100, self.config.record_ms - offset))
                    if not block or isinstance(block, int):
                        break
                    # 16 kHz mono S16, no more than the agreed duration.
                    raw.extend(bytes(block)[:self.config.record_ms * 32 - len(raw)])
                    if self.private_worker and (endpoint.done(bytes(block)) or
                                                (offset >= 3900 and endpoint.voiced < 3)):
                        break
                    if len(raw) >= self.config.record_ms * 32:
                        break
                    time.sleep(0)
                recorder = None
                self._state = "recognizing"
                if self._stop_event.is_set():
                    result = ("cancelled", "")
                elif len(raw) < 3_200:
                    result = ("timeout", "")
                else:
                    deadline = (time.monotonic()
                                + self.config.startup_timeout_ms / 1000)
                    ready = False
                    while not self._stop_event.is_set():
                        if client.is_ready(block=False):
                            ready = True
                            break
                        if time.monotonic() >= deadline:
                            result = ("failed", "sensevoice_timeout")
                            break
                        time.sleep(.1)
                    else:
                        result = ("cancelled", "")
                    if not self._stop_event.is_set() and ready:
                        text = _clean_transcript(
                            client.refer(audio_data=bytes(raw)))
                        result = (("transcript", text) if text
                                  else ("timeout", ""))
        except AttributeError:
            result = ("failed", "sensevoice_unavailable")
        except Exception:
            result = ("failed", "sensevoice_run_failed")
        finally:
            recorder = None
            released, code = self._release_pending_resources()
            if not released:
                result = ("failed", code)
        return result

    def _release_decoders(self, speech):
        released = True
        decoder_enum = getattr(self.nn, "SpeechDecoder", None)
        kws = getattr(decoder_enum, "DECODER_KWS", None)
        if kws is not None:
            try:
                speech.dec_deinit(kws)
            except Exception:
                released = False
        deinit = getattr(speech, "deinit", None)
        if callable(deinit):
            try:
                deinit()
            except Exception:
                released = False
        elif kws is None:
            released = False
        return released

    def _release_pending_resources(self, *, retry_kws=True):
        """Attempt every release and retain any object that still owns a resource."""
        code = ""
        if self._kws_worker is not None:
            if not retry_kws:
                code = "microphone_release_failed"
            else:
                try:
                    released = bool(self._kws_worker.stop(timeout=0.1))
                except Exception:
                    released = False
                if released:
                    self._kws_worker = None
                else:
                    code = "microphone_release_failed"
        speech = self._speech
        if speech is not None:
            if self._release_decoders(speech):
                self._speech = None
            else:
                code = "microphone_release_failed"

        client = self._voice_client
        if client is not None:
            try:
                client.stop()
            except Exception:
                code = code or "sensevoice_release_failed"
            else:
                self._voice_client = None

        original = self._ai_isp_original
        if original is not None:
            try:
                self.app.set_sys_config_kv("npu", "ai_isp", original)
                if str(self.app.get_sys_config_kv("npu", "ai_isp", "x")) != original:
                    raise ValueError("ai isp restore was not confirmed")
            except Exception:
                code = code or "ai_isp_restore_failed"
            else:
                self._ai_isp_original = None
        return not code, code or "released"

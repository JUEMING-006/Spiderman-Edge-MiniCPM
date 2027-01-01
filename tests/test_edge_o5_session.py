"""Offline lifecycle tests for the locally triggered headless O5 voice session."""
import copy
import json
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from board.edge import o5_session
from board.edge.telemetry import Metrics
from board.edge.o5_session import (
    OfficialVoiceSession,
    _reap_owned_group,
    _spawn,
)


def _write_private(path, data):
    if isinstance(data, str):
        path.write_text(data, encoding="ascii")
    else:
        path.write_bytes(data)
    if os.name == "posix":
        path.chmod(0o600)


class FakeProcess:
    def __init__(self, pid=4321):
        self.pid = pid
        self._spiderman_official_pid = pid + 1
        self._spiderman_official_starttime = "100"
        self.returncode = None
        self.signals = []

    def poll(self):
        return self.returncode


class FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, data):
        self.data += data
        return len(data)

    def flush(self):
        return None

    def close(self):
        self.closed = True


class PipeProcess(FakeProcess):
    def __init__(self, pid=4321, *, stubborn=False):
        super().__init__(pid)
        self.stdin = FakeStdin()
        self.stubborn = stubborn
        self.wait_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.stubborn and self.wait_calls == 1:
            raise subprocess.TimeoutExpired("watchdog", timeout or 0)
        if self.stdin.data.startswith(b"STOP") or self.returncode is not None:
            self.returncode = 0
            return 0
        raise AssertionError("watchdog was not asked to stop")


class FakeBridge:
    def __init__(self, reader):
        self.reader = reader
        self.started = 0
        self.closed = 0
        self.owner = None
        self.close_error = None
        self.revoked = 0

    def specs(self):
        token = "synthetic-token"
        return [
            {
                "name": name,
                "description": "只读",
                "url": f"http://127.0.0.1:12345/{path}",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
                "headers": {"X-Studio-Session": token},
                "foreground": True,
                "background": False,
                "timeoutSeconds": 4,
                "maxResultChars": 256,
            }
            for path, name in (
                ("device", "studio_device"),
                ("history", "studio_history"),
                ("computer", "studio_computer"),
                ("brief", "studio_brief"),
            )
        ]

    def start(self):
        self.started += 1

    def close(self):
        self.closed += 1
        if self.close_error:
            raise self.close_error

    def revoke(self):
        self.revoked += 1


def example_config():
    return {
        "version": 1,
        "foregroundMemory": {
            "enabled": True,
            "prewarm": True,
            "switchTokens": 64000,
            "database": "/root/private.sqlite3",
        },
        "foreground": {
            "endpoint": "wss://example.invalid/realtime",
            "apiKey": "private",
            "protocolVersion": "5",
            "mode": "omni",
            "omniMode": "video",
            "queueGate": True,
            "progressTimeoutSeconds": 60,
            "ackTimeoutSeconds": 30,
            "connectTimeoutSeconds": 15,
            "tlsInsecureSkipVerify": True,
            "shellPrompt": "",
            "refAudioSegment": True,
            "taskPrompt": "",
            "initPayload": {},
            "voice": "builtin:ref_minicpm_signature_fix.wav",
            "autoStartSession": False,
        },
        "background": {
            "enabled": True,
            "endpoint": "private",
            "apiKey": "private",
            "model": "private",
            "timeoutSeconds": 120,
            "maxConcurrent": 2,
            "systemPrompt": "private",
            "maxResultChars": 1200,
            "requestParameters": {},
        },
        "audio": {
            "inputVolume": 85,
            "outputVolume": 14,
            "outputSampleRate": 24000,
            "micGateWhilePlaying": False,
            "gateTailMs": 200,
            "residualEchoGuard": False,
            "micDebugDump": True,
            "micDumpPath": "/root/private.pcm",
            "maxSessionMinutes": 0,
            "echoMode": "swref_axfixed",
            "echoCancel": True,
            "nearAgc": True,
            "echoDebugDump": True,
            "echoTrace": True,
            "micDuckWhilePlaying": 1.0,
            "echoMaxDelayMs": 1000,
        },
        "video": {
            "enabled": True,
            "jpegQuality": 60,
            "width": 512,
            "height": 384,
            "hmirror": False,
            "vflip": False,
            "fps": 15,
        },
        "log": {"file": "/root/private.log", "level": "info"},
        "tools": {
            "tavilyApiKey": "private",
            "serperApiKey": "private",
            "braveApiKey": "private",
            "amapApiKey": "private",
            "amapServiceHost": "private",
            "custom": {
                "http": [{"name": "unsafe"}],
                "mcp": [{"name": "unsafe"}],
                "private": "private",
            },
        },
        "asr": {
            "enabled": True,
            "endpoint": "wss://example.invalid/asr",
            "apiKey": "private",
            "serviceId": 2,
            "maxReconnects": 3,
            "gateWhilePlaying": True,
        },
        "network": {"mode": "wifi", "usbRelay": {"host": "", "portMap": {}}, "publicNetwork": False},
        "device": {"label": "", "touchVariant": 2, "cameraFeederPath": "", "displayFeederPath": ""},
    }


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir(mode=0o700)
        # Never resolve synthetic PIDs against the test host's real /proc.
        fake_proc = mock.patch.object(o5_session, "_process_stat", side_effect=FileNotFoundError)
        fake_proc.start()
        self.addCleanup(fake_proc.stop)
        self.binary = Path(tmp.name) / "o5-harness-rs"
        self.binary.write_bytes(b"synthetic")
        self.example = Path(tmp.name) / "config.example.json"
        self.original = json.dumps(example_config(), indent=2).encode()
        self.example.write_bytes(self.original)
        self.binding = Path(tmp.name) / "binding.json"
        self.binding.write_text("{}", encoding="utf8")
        if os.name == "posix":
            self.binding.chmod(0o600)
        self.clock = [100.0]
        self.permitted = [True]
        self.memory = [True]
        self.process = FakeProcess()
        self.commands = []
        self.bridges = []
        self.signal_error = None
        self.remove_error = None
        self.process_start_error = None
        self.snapshot = {
            "captured_monotonic": self.clock[0],
            "detected_monotonic": self.clock[0],
            "online": True,
            "mode": "armed",
            "camera": True,
            "people_available": True,
            "people_count": 0,
            "hazards_available": True,
            "active_hazards": (),
            "privacy": False,
            "fault": False,
        }

    def spawn(self, command, cwd):
        self.commands.append((list(command), Path(cwd)))
        return self.process

    def signal_group(self, process, signum):
        if self.signal_error:
            raise self.signal_error
        process.signals.append(signum)
        process.returncode = 0

    def bridge_factory(self, reader):
        bridge = FakeBridge(reader)
        self.bridges.append(bridge)
        return bridge

    def remove_tree(self, path):
        if self.remove_error:
            raise self.remove_error
        import shutil
        shutil.rmtree(path)

    def session(self):
        def process_start(_pid):
            if self.process_start_error:
                raise self.process_start_error
            return 99

        return OfficialVoiceSession(
            self.home,
            binary=self.binary,
            example=self.example,
            official_binding=self.binding,
            snapshot=lambda: dict(self.snapshot),
            permitted=lambda: self.permitted[0],
            memory_ok=lambda: self.memory[0],
            bridge_factory=self.bridge_factory,
            spawn=self.spawn,
            signal_group=self.signal_group,
            process_start=process_start,
            remove_tree=self.remove_tree,
            monotonic=lambda: self.clock[0],
            wall_clock=lambda: 1_800_000_000_000,
            sleep=lambda seconds: self.clock.__setitem__(0, self.clock[0] + seconds),
            boot_id=lambda: "01234567-89ab-cdef-0123-456789abcdef",
        )

    def watchdog_without_ready(self, returncode):
        process = mock.MagicMock()
        process.pid = 4321
        process.returncode = returncode
        process.poll.return_value = returncode
        process.stdin = mock.MagicMock()
        process.stdout = mock.MagicMock()
        process.stdout.readline.return_value = b""
        return process

    def test_urgent_signal_requests_live_verification_without_embedding_details(self):
        self.snapshot.update(recent_signals=(("cover", 99.0),), extra="private-details")
        session = self.session()
        session.metrics = Metrics()
        self.assertFalse(self.commands)
        self.assertTrue(session.start())
        config = json.loads(session.config_path.read_text(encoding="utf8"))
        prompt = config["foreground"]["taskPrompt"]
        self.assertIn("首次回应前", prompt)
        self.assertIn("只说你好", prompt)
        self.assertIn("刚才有镜头疑似遮挡的提示", prompt)
        self.assertNotIn("private-details", prompt)
        self.assertNotIn("99.0", prompt)
        self.assertFalse(config["background"]["enabled"])
        self.assertEqual(1, session.metrics.snapshot()["counters"]["o5_attention_prompts"])
        session.stop()
        self.assertTrue(session.close())

    def test_voice_session_preserves_barge_in_without_changing_device_template(self):
        template = example_config()
        template["audio"]["micGateWhilePlaying"] = True
        self.example.write_text(json.dumps(template), encoding="utf8")
        session = self.session()
        self.assertTrue(session.start())
        try:
            config = json.loads(session.config_path.read_bytes())
            self.assertIs(config["audio"]["micGateWhilePlaying"], False)
            for key in ("inputVolume", "outputVolume", "echoCancel", "micDuckWhilePlaying"):
                self.assertEqual(template["audio"][key], config["audio"][key])
            self.assertEqual(template, json.loads(self.example.read_bytes()))
        finally:
            session.stop()
            self.assertTrue(session.close())

    def test_start_copies_full_template_and_creates_only_safe_audio_session(self):
        original = self.example.read_bytes()
        personal = self.home / "o5_config.json"
        personal.write_text("keep", encoding="utf8")
        session = self.session()
        self.assertTrue(session.start())
        self.assertEqual("starting", session.view()["state"])
        self.assertEqual(1, len(self.commands))
        command, cwd = self.commands[0]
        self.assertEqual(str(self.binary), command[0])
        self.assertIn("--headless", command)
        self.assertIn("--mode", command)
        self.assertIn("audio", command)
        self.assertNotIn("synthetic-token", " ".join(command))
        self.assertEqual(self.binary.parent, cwd)

        config = json.loads(Path(session.config_path).read_text(encoding="utf8"))
        self.assertEqual(example_config().keys(), config.keys())
        self.assertEqual("audio", config["foreground"]["mode"])
        self.assertEqual("", config["foreground"]["apiKey"])
        self.assertFalse(config["foreground"]["tlsInsecureSkipVerify"])
        self.assertEqual("5", config["foreground"]["protocolVersion"])
        self.assertEqual("video", config["foreground"]["omniMode"])
        self.assertTrue(config["foreground"]["autoStartSession"])
        self.assertFalse(config["foregroundMemory"]["enabled"])
        self.assertFalse(config["foregroundMemory"]["prewarm"])
        self.assertEqual("", config["foregroundMemory"]["database"])
        self.assertFalse(config["background"]["enabled"])
        self.assertEqual("", config["background"]["apiKey"])
        self.assertFalse(config["video"]["enabled"])
        self.assertFalse(config["asr"]["enabled"])
        self.assertEqual("", config["asr"]["apiKey"])
        self.assertFalse(config["audio"]["micDebugDump"])
        self.assertFalse(config["audio"]["echoDebugDump"])
        self.assertFalse(config["audio"]["echoTrace"])
        self.assertEqual(3, config["audio"]["maxSessionMinutes"])
        self.assertEqual([], config["tools"]["custom"]["mcp"])
        self.assertEqual(4, len(config["tools"]["custom"]["http"]))
        self.assertIn("studio_brief", config["foreground"]["taskPrompt"])
        self.assertNotIn("首次回应前", config["foreground"]["taskPrompt"])
        self.assertTrue(all(item["foreground"] and not item["background"]
                            for item in config["tools"]["custom"]["http"]))
        self.assertEqual(
            {"http", "mcp"},
            set(config["tools"]["custom"]),
        )
        for field in (
            "tavilyApiKey",
            "serperApiKey",
            "braveApiKey",
            "amapApiKey",
            "amapServiceHost",
        ):
            self.assertNotIn(field, config["tools"])
        self.assertNotIn("private", json.dumps(config["tools"]))
        self.assertEqual(original, self.example.read_bytes())
        self.assertEqual("keep", personal.read_text(encoding="utf8"))
        self.assertEqual(1, self.bridges[0].started)

    def test_runtime_creation_keeps_preexisting_staging_collision(self):
        first = "1111111111111111"
        second = "2222222222222222"
        collision = self.home / f".o5-init-{first}"
        collision.mkdir(mode=0o700)
        sentinel = collision / "keep.txt"
        sentinel.write_text("keep", encoding="ascii")
        with mock.patch.object(
            o5_session.secrets,
            "token_hex",
            side_effect=[first, second],
        ):
            session = self.session()
            self.assertTrue(session.start())
        self.assertTrue(collision.exists())
        self.assertEqual("keep", sentinel.read_text(encoding="ascii"))
        self.assertEqual(
            self.home / f".o5-voice-{second}",
            session.runtime_path,
        )

    def test_only_new_session_created_log_moves_to_active(self):
        session = self.session()
        session.start()
        session.step()
        self.assertEqual("starting", session.view()["state"])
        with Path(session.log_path).open("a", encoding="utf8") as log:
            log.write('{"event":"session.created"}\n')
        session.step()
        self.assertEqual("active", session.view()["state"])
        self.assertTrue(session.busy())
        self.assertTrue(session.view()["can_toggle"])

    def test_session_created_marker_can_cross_log_reads(self):
        session = self.session()
        session.start()
        with Path(session.log_path).open("a", encoding="utf8") as log:
            log.write("session.")
        session.step()
        self.assertEqual("starting", session.view()["state"])
        with Path(session.log_path).open("a", encoding="utf8") as log:
            log.write("created\n")
        session.step()
        self.assertEqual("active", session.view()["state"])

    def test_audio_stats_count_complete_numeric_reports_once_without_payloads(self):
        session = self.session()
        session.metrics = Metrics()
        self.assertTrue(session.start())
        p = session.log_path
        header = b"12:34:56 INFO a.audio.b: hwref: stats ref_active=0% alsa_fill=40ms "
        p.write_bytes(b"session.created\nprivate xruns=1 underruns=9 slips=1\n" + header
                      + b"xruns=0 underruns=0 sli")
        session.step()
        session.step()
        self.assertNotIn("o5_audio_reports", session.metrics.snapshot()["counters"])
        with p.open("ab") as log:
            log.write(b"ps=0\n" + header + b"xruns=0 underruns=3 slips=0\r\n"
                      + header + b"xruns=1 underruns=0 slips=4\n"
                      + header + b"xruns=0 underruns=? slips=1\n")
        session.step()
        session.step()
        session.stop("private")
        session.stop("timeout")
        session.step()
        self.assertTrue(session.close())
        counters = session.metrics.snapshot()["counters"]
        self.assertEqual(3, counters["o5_audio_reports"])
        for key in ("xruns", "underruns", "slips"):
            self.assertEqual(1, counters["o5_audio_reports_with_" + key])
        self.assertEqual(1, counters["o5_stop_other"])
        self.assertNotIn("o5_stop_timeout", counters)
        self.assertNotIn("private", str(counters))

    def test_session_metrics_count_only_verified_tool_writes_and_no_payload(self):
        session = self.session()
        session.metrics = Metrics()
        self.assertTrue(session.start())
        self.assertNotIn("o5_connected", session.metrics.snapshot()["counters"])
        session.log_path.write_bytes(b"session.created")
        self.clock[0] += 2
        session.step()
        session.step()
        self.bridges[0].audit = lambda: [
            dict(path="/device", official=True, sent=True, status=200),
            dict(path="/brief", official=True, sent=True, status=200),
            dict(path="/history", official=True, sent=False, status=200),
            dict(path="/computer", official=True, sent=True, status=503),
            dict(path="/private", official=True, sent=True, status=200),
            dict(path="/computer", official=False, sent=True, status=200),
        ]
        session.stop()
        session.step()
        self.assertTrue(session.close())
        report = session.metrics.snapshot()
        self.assertEqual(report["counters"], {
            "o5_requested": 1, "o5_connected": 1, "o5_released": 1, "o5_stop_manual": 1,
            "o5_tool_device_sent": 1, "o5_tool_brief_sent": 1,
        })
        self.assertEqual(report["timers"]["o5_connect"]["last_ms"], 2000)
        self.assertNotIn("private", str(report))

    def test_unavailable_and_faulty_metrics_never_prevent_cleanup(self):
        session = self.session()
        session.metrics = Metrics()
        self.memory[0] = False
        self.assertFalse(session.start())
        self.assertEqual(session.metrics.snapshot()["counters"],
                         {"o5_requested": 1, "o5_unavailable": 1})
        self.memory[0] = True
        session.metrics = mock.Mock()
        session.metrics.count.side_effect = OSError
        session.metrics.observe.side_effect = OSError
        self.assertTrue(session.start())
        session.log_path.write_bytes(b"session.created")
        session.step()
        self.assertTrue(session.close())
        self.assertFalse(session.busy())

    def test_second_tap_stops_only_owned_process_and_cleans_everything(self):
        session = self.session()
        session.start()
        with Path(session.log_path).open("a", encoding="utf8") as log:
            log.write("session.created\n")
        session.step()
        runtime = Path(session.config_path).parent
        session.stop("manual")
        self.assertEqual("stopping", session.view()["state"])
        self.assertEqual(1, self.bridges[0].revoked)
        self.assertEqual([signal.SIGTERM], self.process.signals)
        session.step()
        self.assertEqual("idle", session.view()["state"])
        self.assertEqual("ended", session.view()["notice_code"])
        self.assertFalse(runtime.exists())
        self.assertEqual(1, self.bridges[0].closed)
        self.assertFalse(session.busy())

    def test_startup_timeout_and_permission_failure_do_not_retry(self):
        session = self.session()
        session.start()
        self.clock[0] += 30
        session.step()
        session.step()
        self.assertEqual("idle", session.view()["state"])
        self.assertEqual("start_failed", session.view()["notice_code"])
        self.assertEqual(1, len(self.commands))

        self.process = FakeProcess(pid=6000)
        third = self.session()
        third.start()
        self.permitted[0] = False
        third.step()
        self.assertEqual("stopping", third.view()["state"])
        third.step()
        self.assertEqual("idle", third.view()["state"])
        self.assertEqual(2, len(self.commands))

    def test_nonzero_watchdog_exit_without_marker_faults_and_preserves_runtime(self):
        self.process = FakeProcess(pid=5000)
        self.process.returncode = 75
        session = self.session()
        self.assertTrue(session.start())
        runtime = Path(session.config_path).parent

        with mock.patch.object(
            o5_session, "_reap_owned_group", return_value=True
        ) as reap:
            session.step()

        reap.assert_called_once_with(self.process)
        self.assertEqual("fault", session.view()["state"])
        self.assertEqual("cleanup_failed", session.view()["notice_code"])
        self.assertTrue(runtime.exists())
        self.assertIs(self.process, session._process)
        self.assertFalse(session.close())
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(runtime.exists())

    def test_low_memory_refuses_start_and_cleanup_failure_latches_fault(self):
        self.memory[0] = False
        session = self.session()
        self.assertFalse(session.start())
        self.assertEqual("idle", session.view()["state"])
        self.assertEqual("unavailable", session.view()["notice_code"])

        self.memory[0] = True
        session = self.session()
        session.start()
        self.remove_error = OSError("private-path")
        session.stop("manual")
        session.step()
        self.assertEqual("fault", session.view()["state"])
        self.assertFalse(session.view()["can_toggle"])
        self.assertTrue(session.busy())
        self.assertNotIn("private-path", str(session.view()))
        self.assertFalse(session.start())
        self.remove_error = None
        self.assertTrue(session.close())
        self.assertEqual("idle", session.view()["state"])
        self.assertFalse(session.busy())

    def test_initial_idle_view_is_available_before_lease_or_step(self):
        session = self.session()
        calls = []
        session._permitted = lambda: calls.append("permitted") or False
        session._memory_ok = lambda: calls.append("memory") or False
        initial = session.view()
        self.assertTrue(initial["available"])
        self.assertTrue(initial["can_toggle"])
        self.assertEqual([], calls)
        session.step()
        self.assertEqual([], calls)

    def test_idle_view_recovers_retry_after_memory_recovers(self):
        self.memory[0] = False
        session = self.session()
        self.assertFalse(session.start())
        blocked = session.view()
        self.assertEqual("idle", blocked["state"])
        self.assertFalse(blocked["available"])
        self.assertFalse(blocked["can_toggle"])
        self.assertEqual("unavailable", blocked["notice_code"])
        self.assertEqual([], self.commands)

        self.clock[0] += 1.0
        self.memory[0] = True
        recovered = session.view()
        self.assertTrue(recovered["available"])
        self.assertTrue(recovered["can_toggle"])
        self.assertEqual("", recovered["notice_code"])
        self.assertEqual([], self.commands)

        # Permission/lease is checked by start(), not cached as a UI latch.
        self.permitted[0] = False
        self.assertFalse(session.start())
        self.assertTrue(session.view()["can_toggle"])
        self.permitted[0] = True
        self.assertTrue(session.start())
        self.assertEqual(1, len(self.commands))

    def test_idle_retry_memory_probe_is_rate_limited(self):
        self.memory[0] = False
        session = self.session()
        calls = []
        session._memory_ok = lambda: calls.append(1) or self.memory[0]
        self.assertFalse(session.start())
        self.assertEqual(1, len(calls))
        self.assertFalse(session.view()["can_toggle"])
        self.assertEqual(2, len(calls))
        for _ in range(10):
            self.assertFalse(session.view()["can_toggle"])
        self.assertEqual(2, len(calls))

        self.clock[0] += 0.99
        self.memory[0] = True
        self.assertFalse(session.view()["can_toggle"])
        self.assertEqual(2, len(calls))
        self.clock[0] += 0.02
        self.assertTrue(session.view()["can_toggle"])
        self.assertEqual(3, len(calls))

    def test_failed_start_retains_process_for_cleanup_retry(self):
        session = self.session()
        self.process_start_error = OSError("synthetic start-time failure")
        self.signal_error = OSError("synthetic signal failure")
        self.assertFalse(session.start())
        self.assertEqual("fault", session.view()["state"])
        self.assertIs(self.process, session._process)
        self.assertTrue(session.busy())

        self.process_start_error = None
        self.signal_error = None
        self.assertTrue(session.close())
        self.assertEqual("idle", session.view()["state"])
        self.assertIsNone(session._process)
        self.assertFalse(session.busy())

    def test_failed_start_requests_watchdog_stop_before_cleanup(self):
        self.process = PipeProcess()
        session = self.session()
        self.process_start_error = OSError("synthetic start-time failure")
        self.assertFalse(session.start())
        self.assertTrue(self.process.stdin.data.startswith(b"STOP"))
        self.assertEqual([], self.process.signals)
        self.assertEqual("idle", session.view()["state"])
        self.assertEqual("start_failed", session.view()["notice_code"])

    def test_watchdog_failure_before_marker_without_cleanup_proof_faults(self):
        session = self.session()
        path_type = type(Path("."))

        def actual_spawn(command, cwd):
            with mock.patch.object(
                o5_session.os, "name", "posix"
            ), mock.patch.object(
                o5_session, "Path", path_type
            ), mock.patch.object(
                o5_session,
                "_regular",
                side_effect=lambda path: path.stat(),
            ):
                return o5_session._spawn(command, cwd)

        session._spawn = actual_spawn
        watchdog = self.watchdog_without_ready(returncode=1)
        with mock.patch.object(
            o5_session.subprocess, "Popen", return_value=watchdog
        ), mock.patch.object(
            o5_session, "_process_start", return_value="99"
        ), mock.patch.object(
            o5_session.select,
            "select",
            return_value=([watchdog.stdout], [], []),
        ):
            self.assertFalse(session.start())

        runtime = session.runtime_path
        self.assertEqual("fault", session.view()["state"])
        self.assertEqual("cleanup_failed", session.view()["notice_code"])
        self.assertIs(watchdog, session._process)
        self.assertIsNotNone(runtime)
        self.assertTrue((runtime / "config.json").is_file())
        self.assertFalse((runtime / "process.json").exists())
        self.assertIs(
            getattr(watchdog, "_spiderman_cleanup_unproven", None),
            True,
        )
        self.assertFalse(session.close())
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(runtime.exists())

    def test_watchdog_pre_marker_cleanup_proof_allows_clean_failure(self):
        session = self.session()
        path_type = type(Path("."))

        def actual_spawn(command, cwd):
            with mock.patch.object(
                o5_session.os, "name", "posix"
            ), mock.patch.object(
                o5_session, "Path", path_type
            ), mock.patch.object(
                o5_session,
                "_regular",
                side_effect=lambda path: path.stat(),
            ):
                return o5_session._spawn(command, cwd)

        session._spawn = actual_spawn
        watchdog = self.watchdog_without_ready(returncode=0)
        with mock.patch.object(
            o5_session.subprocess, "Popen", return_value=watchdog
        ), mock.patch.object(
            o5_session, "_process_start", return_value="99"
        ), mock.patch.object(
            o5_session.select,
            "select",
            return_value=([watchdog.stdout], [], []),
        ):
            self.assertFalse(session.start())

        self.assertEqual("idle", session.view()["state"])
        self.assertEqual("start_failed", session.view()["notice_code"])
        self.assertIsNone(session._process)
        self.assertIsNone(session.runtime_path)

    def test_bridge_close_failure_retains_runtime_for_retry(self):
        session = self.session()
        session.start()
        runtime = Path(session.config_path).parent
        self.bridges[0].close_error = OSError("synthetic bridge failure")
        session.stop("manual")
        session.step()
        self.assertEqual("fault", session.view()["state"])
        self.assertIs(self.bridges[0], session._bridge)

        self.bridges[0].close_error = None
        self.assertTrue(session.close())
        self.assertEqual("idle", session.view()["state"])
        self.assertFalse(runtime.exists())
        self.assertIsNone(session._bridge)

    def test_reap_failure_preserves_runtime_for_recovery(self):
        session = self.session()
        session.start()
        runtime = Path(session.config_path).parent
        with mock.patch.object(
            o5_session, "_reap_owned_group", side_effect=OSError("busy")
        ):
            session.stop("manual")
            session.step()
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(runtime.exists())
        self.assertIs(self.process, session._process)
        self.assertTrue(session.close())
        self.assertFalse(runtime.exists())
        self.assertEqual("idle", session.view()["state"])

    def test_close_is_synchronous_and_idempotent(self):
        session = self.session()
        session.start()
        self.assertTrue(session.close())
        self.assertFalse(session.busy())
        self.assertEqual("idle", session.view()["state"])
        self.assertTrue(session.close())
        self.assertEqual(1, len(self.commands))

    def test_close_revokes_tools_before_waiting_for_watchdog(self):
        self.process = PipeProcess()
        session = self.session()
        self.assertTrue(session.start())
        events = []
        bridge = self.bridges[0]
        bridge_revoke = bridge.revoke
        bridge_close = bridge.close
        process_wait = self.process.wait

        def revoke():
            events.append("revoke")
            bridge_revoke()

        def close():
            events.append("close")
            bridge_close()

        def wait(timeout=None):
            events.append("wait")
            return process_wait(timeout=timeout)

        bridge.revoke = revoke
        bridge.close = close
        self.process.wait = wait
        self.assertTrue(session.close())
        self.assertLess(events.index("revoke"), events.index("wait"))

    def test_failed_start_revokes_tools_before_waiting_for_watchdog(self):
        self.process = PipeProcess()
        session = self.session()
        self.process_start_error = OSError("synthetic start-time failure")
        # Construct first, then wrap the bridge created inside start().
        original_factory = session._bridge_factory
        events = []

        def recording_factory(reader):
            bridge = original_factory(reader)
            bridge_revoke = bridge.revoke
            bridge_close = bridge.close

            def revoke():
                events.append("revoke")
                bridge_revoke()

            def close():
                events.append("close")
                bridge_close()

            bridge.revoke = revoke
            bridge.close = close
            return bridge

        session._bridge_factory = recording_factory
        process_wait = self.process.wait

        def wait(timeout=None):
            events.append("wait")
            return process_wait(timeout=timeout)

        self.process.wait = wait
        self.assertFalse(session.start())
        self.assertLess(events.index("revoke"), events.index("wait"))
        self.assertLess(events.index("close"), events.index("wait"))

    def test_retry_cleanup_revokes_tools_before_waiting_for_watchdog(self):
        self.process = PipeProcess()
        session = self.session()
        self.assertTrue(session.start())
        session._state = "fault"
        session._notice_code = "cleanup_failed"
        events = []
        bridge = self.bridges[0]
        bridge_revoke = bridge.revoke
        bridge_close = bridge.close
        process_wait = self.process.wait

        def revoke():
            events.append("revoke")
            bridge_revoke()

        def close():
            events.append("close")
            bridge_close()

        def wait(timeout=None):
            events.append("wait")
            return process_wait(timeout=timeout)

        bridge.revoke = revoke
        bridge.close = close
        self.process.wait = wait
        self.assertTrue(session.close())
        self.assertLess(events.index("revoke"), events.index("wait"))

    def test_close_requests_watchdog_stop_before_any_signal(self):
        self.process = PipeProcess()
        session = self.session()
        self.assertTrue(session.start())
        self.assertTrue(session.close())
        self.assertTrue(self.process.stdin.data.startswith(b"STOP"))
        self.assertEqual([], self.process.signals)
        self.assertEqual("idle", session.view()["state"])

    def test_close_waits_before_sigkill_when_watchdog_ignores_stop(self):
        self.process = PipeProcess(stubborn=True)
        session = self.session()
        self.assertTrue(session.start())
        self.assertTrue(session.close())
        self.assertTrue(self.process.stdin.data.startswith(b"STOP"))
        self.assertEqual([o5_session._SIGKILL], self.process.signals)
        self.assertGreaterEqual(self.process.wait_calls, 2)
        self.assertEqual("idle", session.view()["state"])

    def test_retry_cleanup_requests_watchdog_stop(self):
        self.process = PipeProcess()
        session = self.session()
        self.assertTrue(session.start())
        session._state = "fault"
        session._notice_code = "cleanup_failed"
        self.assertTrue(session.close())
        self.assertTrue(self.process.stdin.data.startswith(b"STOP"))
        self.assertEqual([], self.process.signals)
        self.assertEqual("idle", session.view()["state"])

    def test_missing_binding_or_unknown_state_fails_closed(self):
        self.binding.unlink()
        session = self.session()
        self.assertFalse(session.start())
        self.assertFalse(session.view()["can_toggle"])
        self.assertEqual("unavailable", session.view()["state"])

    def test_recovery_removes_dead_owner_and_keeps_live_or_unknown_runtime(self):
        boot = "01234567-89ab-cdef-0123-456789abcdef"

        def runtime(name, record):
            path = self.home / f".o5-voice-{name}"
            path.mkdir(mode=0o700)
            _write_private(path / "owner.json", json.dumps(record))
            return path

        stale = runtime("1111111111111111", {
            "version": "o5-voice-runtime-v1",
            "pid": 9000,
            "starttime": "7",
            "boot_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        })
        live = runtime("2222222222222222", {
            "version": "o5-voice-runtime-v1",
            "pid": self.process.pid,
            "starttime": "99",
            "boot_id": boot,
        })
        session = self.session()
        tail = ["S", "1", str(self.process.pid)] + ["0"] * 16 + ["99"]
        with mock.patch.object(o5_session, "_process_stat", return_value=tail):
            self.assertTrue(session.recover_stale())
        self.assertFalse(stale.exists())
        self.assertTrue(live.exists())

        unknown = runtime("3333333333333333", {"version": "unknown"})
        self.assertFalse(session.recover_stale())
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(unknown.exists())

    def test_recovery_accepts_orphaned_official_child_in_recorded_group(self):
        def tail(state="S", ppid=1, pgid=9001, start="22"):
            fields = ["0"] * 20
            fields[0] = state
            fields[1] = str(ppid)
            fields[2] = str(pgid)
            fields[19] = start
            return fields

        record = {
            "version": "o5-voice-process-v1",
            "boot_id": "01234567-89ab-cdef-0123-456789abcdef",
            "supervisor_pid": 9001,
            "supervisor_starttime": "11",
            "official_pid": 9002,
            "official_starttime": "22",
        }
        with mock.patch.object(
            o5_session,
            "_process_stat",
            side_effect=lambda pid: (
                tail(ppid=1, pgid=9001, start="22")
                if pid == 9002
                else (_ for _ in ()).throw(FileNotFoundError(pid))
            ),
        ):
            self.assertTrue(
                OfficialVoiceSession._verified_recorded_group(record)
            )

    def test_reap_owned_group_does_not_signal_reused_pgid(self):
        def tail(start):
            fields = ["0"] * 20
            fields[0] = "S"
            fields[1] = "1"
            fields[2] = "4321"
            fields[19] = start
            return fields

        process = FakeProcess(4321)
        process._spiderman_supervisor_starttime = "99"
        killpg = mock.Mock()
        with mock.patch.object(
            o5_session,
            "_process_stat",
            side_effect=lambda pid: tail("999" if pid == 4321 else "998"),
        ):
            _reap_owned_group(
                process,
                posix=True,
                killpg=killpg,
                members=lambda _pgid: set(),
                sleep=lambda _seconds: None,
            )
        killpg.assert_not_called()

    def test_reap_owned_group_kills_only_verified_recorded_group(self):
        def tail(start):
            fields = ["0"] * 20
            fields[0] = "S"
            fields[1] = "1"
            fields[2] = "4321"
            fields[19] = start
            return fields

        process = FakeProcess(4321)
        process._spiderman_supervisor_starttime = "99"
        killpg = mock.Mock()
        with mock.patch.object(
            o5_session,
            "_process_stat",
            side_effect=lambda pid: tail("99" if pid == 4321 else "100"),
        ):
            _reap_owned_group(
                process,
                posix=True,
                killpg=killpg,
                members=lambda _pgid: set(),
                sleep=lambda _seconds: None,
            )
        killpg.assert_called_once_with(4321, o5_session._SIGKILL)

    def test_reap_owned_group_accepts_verified_official_after_supervisor_exit(self):
        def tail(start):
            fields = ["0"] * 20
            fields[0] = "S"
            fields[1] = "1"
            fields[2] = "4321"
            fields[19] = start
            return fields

        process = FakeProcess(4321)
        process._spiderman_supervisor_starttime = "99"
        killpg = mock.Mock()

        def stat(pid):
            if pid == 4321:
                raise FileNotFoundError(pid)
            return tail("100")

        with mock.patch.object(o5_session, "_process_stat", side_effect=stat):
            _reap_owned_group(
                process,
                posix=True,
                killpg=killpg,
                members=lambda _pgid: set(),
                sleep=lambda _seconds: None,
            )
        killpg.assert_called_once_with(4321, o5_session._SIGKILL)

    def test_reap_owned_group_kills_verified_official_that_left_the_group(self):
        def tail(pid):
            fields = ["0"] * 20
            fields[0] = "S"
            fields[1] = "1"
            fields[2] = str(9999 if pid == 4322 else 4321)
            fields[19] = "100"
            return fields

        process = FakeProcess(4321)
        process._spiderman_supervisor_starttime = "99"
        kill_pid = mock.Mock()
        official_reads = [tail(4322)]

        def stat(pid):
            if pid == 4321:
                raise FileNotFoundError(pid)
            if official_reads:
                return official_reads.pop(0)
            raise FileNotFoundError(pid)

        with mock.patch.object(
            o5_session, "_process_stat", side_effect=stat,
        ):
            _reap_owned_group(
                process,
                posix=True,
                killpg=mock.Mock(),
                kill_pid=kill_pid,
                members=lambda _pgid: set(),
                sleep=lambda _seconds: None,
            )
        kill_pid.assert_called_once_with(4322, o5_session._SIGKILL)

    def test_recovery_removes_stale_staging_but_keeps_live_staging(self):
        boot = "01234567-89ab-cdef-0123-456789abcdef"

        def staging(name, record):
            path = self.home / f".o5-init-{name}"
            path.mkdir(mode=0o700)
            _write_private(path / "owner.json", json.dumps(record))
            _write_private(path / "session.log", b"")
            return path

        stale = staging("1111111111111111", {
            "version": "o5-voice-runtime-v1",
            "pid": 9000,
            "starttime": "7",
            "boot_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        })
        live = staging("2222222222222222", {
            "version": "o5-voice-runtime-v1",
            "pid": self.process.pid,
            "starttime": "99",
            "boot_id": boot,
        })
        lookalike = staging("3333333333333333", {
            "version": "o5-voice-runtime-v1",
            "pid": 9000,
            "starttime": "7",
            "boot_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        })
        lookalike = lookalike.rename(
            self.home / ".o5-init-333333333333333g"
        )
        session = self.session()
        tail = ["S", "1", str(self.process.pid)] + ["0"] * 16 + ["99"]
        with mock.patch.object(o5_session, "_process_stat", return_value=tail):
            self.assertTrue(session.recover_stale())
        self.assertFalse(stale.exists())
        self.assertTrue(live.exists())
        self.assertTrue(lookalike.exists())

    def test_watchdog_cleanup_failure_keeps_fault_and_runtime(self):
        session = self.session()
        session.start()
        runtime = Path(session.config_path).parent
        _write_private(runtime / "process.json", "{}")
        self.process.returncode = 1
        with mock.patch.object(
            o5_session, "_reap_owned_group", return_value=True
        ) as reap:
            session.step()
        reap.assert_called_once_with(self.process)
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(runtime.exists())
        self.assertIs(self.process, session._process)

    def test_runtime_initialization_cleanup_failure_latches_fault(self):
        session = self.session()
        self.remove_error = OSError("synthetic cleanup failure")
        with mock.patch.object(
            o5_session, "_private_file",
            side_effect=OSError("synthetic write failure"),
        ):
            self.assertFalse(session.start())
        self.assertEqual("fault", session.view()["state"])
        self.assertEqual("cleanup_failed", session.view()["notice_code"])
        self.assertIsNotNone(session.runtime_path)
        self.assertTrue(session.runtime_path.is_dir())
        self.assertTrue(session.runtime_path.name.startswith(".o5-init-"))

    def test_retry_cleanup_reaps_verified_group_before_preserving_marker(self):
        session = self.session()
        session.start()
        runtime = Path(session.config_path).parent
        _write_private(runtime / "process.json", "{}")
        self.process.returncode = 1
        session._state = "fault"
        session._notice_code = "cleanup_failed"

        with mock.patch.object(
            o5_session, "_reap_owned_group", return_value=True
        ) as reap:
            self.assertFalse(session.close())

        reap.assert_called_once_with(self.process)
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(runtime.exists())
        self.assertTrue((runtime / "process.json").exists())
        self.assertIs(self.process, session._process)

    def test_recovery_preserves_process_marker_without_cleanup_proof(self):
        boot = "01234567-89ab-cdef-0123-456789abcdef"
        path = self.home / ".o5-voice-1111111111111111"
        path.mkdir(mode=0o700)
        _write_private(path / "owner.json", json.dumps({
            "version": "o5-voice-runtime-v1",
            "pid": 9000,
            "starttime": "7",
            "boot_id": boot,
        }))
        _write_private(path / "process.json", json.dumps({
            "version": "o5-voice-process-v1",
            "boot_id": boot,
            "supervisor_pid": 9101,
            "supervisor_starttime": "11",
            "official_pid": 9102,
            "official_starttime": "22",
        }))
        session = self.session()
        with mock.patch.object(
            o5_session, "_process_stat", side_effect=FileNotFoundError
        ), mock.patch.object(
            o5_session, "_live_group_members", return_value=set()
        ):
            self.assertFalse(session.recover_stale())
        self.assertEqual("fault", session.view()["state"])
        self.assertTrue(path.exists())
        self.assertTrue((path / "process.json").exists())

    def test_recovery_preserves_started_runtime_missing_process_marker(self):
        boot = "01234567-89ab-cdef-0123-456789abcdef"
        path = self.home / ".o5-voice-1111111111111111"
        path.mkdir(mode=0o700)
        _write_private(path / "owner.json", json.dumps({
            "version": "o5-voice-runtime-v1",
            "pid": 9000,
            "starttime": "7",
            "boot_id": boot,
        }))
        _write_private(path / "config.json", "{}")
        _write_private(path / "session.log", b"")

        session = self.session()
        self.assertFalse(session.recover_stale())

        self.assertEqual("fault", session.view()["state"])
        self.assertEqual("cleanup_failed", session.view()["notice_code"])
        self.assertTrue(path.exists())
        self.assertTrue((path / "config.json").exists())
        self.assertFalse((path / "process.json").exists())

    def test_recovery_removes_only_safely_incomplete_init_directories(self):
        empty = self.home / ".o5-init-1111111111111111"
        partial = self.home / ".o5-init-2222222222222222"
        ready_to_rename = self.home / ".o5-init-3333333333333333"
        empty.mkdir(mode=0o700)
        partial.mkdir(mode=0o700)
        _write_private(partial / "owner.json", "{")
        ready_to_rename.mkdir(mode=0o700)
        _write_private(
            ready_to_rename / "owner.json",
            json.dumps({
                "version": "o5-voice-runtime-v1",
                "pid": 9000,
                "starttime": "7",
                "boot_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
            }),
        )
        _write_private(ready_to_rename / "session.log", b"")

        session = self.session()
        self.assertTrue(session.recover_stale())
        self.assertFalse(empty.exists())
        self.assertFalse(partial.exists())
        self.assertFalse(ready_to_rename.exists())

        nonempty_log = self.home / ".o5-init-4444444444444444"
        nonempty_log.mkdir(mode=0o700)
        _write_private(
            nonempty_log / "owner.json",
            json.dumps({
                "version": "o5-voice-runtime-v1",
                "pid": 9000,
                "starttime": "7",
                "boot_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
            }),
        )
        _write_private(nonempty_log / "session.log", "unexpected")

        unexpected = self.home / ".o5-init-5555555555555555"
        unexpected.mkdir(mode=0o700)
        _write_private(unexpected / "session.log", "")
        failed = self.session()
        self.assertFalse(failed.recover_stale())
        self.assertEqual("fault", failed.view()["state"])
        self.assertTrue(nonempty_log.exists())
        self.assertTrue(unexpected.exists())

    def test_non_posix_real_spawn_fails_closed(self):
        with mock.patch.object(o5_session.os, "name", "nt"), mock.patch.object(
            o5_session.subprocess, "Popen"
        ) as popen:
            with self.assertRaises(OSError):
                _spawn(["synthetic-official"], self.binary.parent)
        popen.assert_not_called()

    def test_non_posix_real_session_does_not_advertise_availability(self):
        # Keep pathlib on the host platform while simulating an NT launch.
        with mock.patch.object(o5_session, "os", wraps=os) as simulated_os:
            simulated_os.name = "nt"
            session = OfficialVoiceSession(
                self.home,
                binary=self.binary,
                example=self.example,
                official_binding=self.binding,
                snapshot=lambda: dict(self.snapshot),
                permitted=lambda: True,
                memory_ok=lambda: True,
                process_start=lambda _pid: 99,
                monotonic=lambda: self.clock[0],
                boot_id=lambda: "01234567-89ab-cdef-0123-456789abcdef",
            )
            view = session.view()
            self.assertEqual("unavailable", view["state"])
            self.assertFalse(view["available"])
            self.assertFalse(view["can_toggle"])
            self.assertFalse(session.start())


if __name__ == "__main__":
    unittest.main()

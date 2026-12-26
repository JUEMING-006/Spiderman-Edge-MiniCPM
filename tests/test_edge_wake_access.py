"""Private wake grant and main-loop microphone arbitration."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import threading
import unittest
from unittest.mock import Mock

from board.edge.service import Link, Monitor
from board.edge.wake_access import WakeAccess


NOW = 1_700_000_000_000


class WakeAccessTests(unittest.TestCase):
    def test_defaults_off_and_persists_only_for_same_binding(self):
        with TemporaryDirectory() as folder:
            access = WakeAccess(Path(folder), "fixture-binding")
            self.assertFalse(access.enabled)
            self.assertTrue(access.save(True))
            loaded = WakeAccess(Path(folder), "fixture-binding")
            self.assertTrue(loaded.enabled)
            self.assertFalse(WakeAccess(Path(folder), "other-binding").enabled)
            self.assertTrue(loaded.save(False))
            self.assertFalse(WakeAccess(Path(folder), "fixture-binding").enabled)

    def test_invalid_file_fails_closed(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "wake.json"
            path.write_text('{"enabled":true}', "utf8")
            access = WakeAccess(Path(folder), "fixture-binding")
            self.assertFalse(access.enabled)
            self.assertIn("无效", access.error)


class _Runtime:
    def __init__(self, events=(), release=True):
        self.events = list(events)
        self.release = release
        self.started = 0
        self.stopped = 0
        self.begun = 0
        self.cancelled = 0

    def start(self):
        self.started += 1
        return True

    def stop(self):
        self.stopped += 1
        return self.release

    def drain(self):
        events, self.events = self.events, []
        return events

    def view(self):
        return {"state": "idle", "code": "listening_for_wake"}

    def begin_utterance(self):
        self.begun += 1
        return True

    def cancel_utterance(self):
        self.cancelled += 1
        return True


class MonitorWakeTests(unittest.TestCase):
    def test_startup_and_reconnect_do_not_cycle_the_microphone(self):
        runtime = _Runtime()
        monitor = self.monitor(runtime)
        self.addCleanup(monitor.close)
        link = Link("synthetic")
        monitor.online = link.connected
        monitor.close = Mock(wraps=monitor.close)
        for _ in range(15):
            link.poll(None, monitor, NOW)
            monitor.step(lambda: NOW)
        self.assertEqual((runtime.started, runtime.stopped), (0, 0))
        self.assertLessEqual(monitor.close.call_count, 1)
        link.output = Mock(disconnects=0)
        link.output.is_connected.return_value = True
        link.poll(None, monitor, NOW)
        monitor.step(lambda: NOW)
        self.assertEqual(runtime.started, 1)
        link.output.disconnects += 1
        link.output.is_connected.return_value = False
        for _ in range(10):
            link.poll(None, monitor, NOW)
            monitor.step(lambda: NOW)
        self.assertEqual((runtime.started, runtime.stopped), (1, 1))
        link.output.is_connected.return_value = True
        link.poll(None, monitor, NOW)
        monitor.step(lambda: NOW)
        self.assertEqual(runtime.started, 2)
        sent = threading.Event()
        monitor.send = lambda answer: sent.set()
        monitor.local_assistant = Mock()
        monitor.local_assistant.answer.return_value = "测试回答"
        runtime.events.append(("transcript", "刚刚有人来吗"))
        monitor.step(lambda: NOW)
        self.assertTrue(sent.wait(1))

    def test_disconnected_or_disabled_speech_never_reaches_assistant(self):
        for online in (True, False):
            runtime = _Runtime(events=(("woke", ""), ("transcript", "synthetic")))
            monitor = self.monitor(runtime, enabled=not online)
            monitor.online = lambda: online
            monitor._schedule_wake_answer = Mock()
            monitor.step(lambda: NOW)
            self.assertEqual(runtime.begun, 0)
            monitor._schedule_wake_answer.assert_not_called()
            self.assertEqual(runtime.events, [])

    def test_late_answer_dropped_without_silencing_later_sessions(self):
        monitor = self.monitor(_Runtime())
        monitor.assistant_facts = Mock()
        monitor.local_assistant = Mock()
        monitor.local_assistant.answer.return_value = "新回答"
        jobs = []
        from unittest.mock import patch
        with patch("board.edge.service.threading.Thread") as worker:
            worker.side_effect = lambda **kw: SimpleNamespace(
                start=lambda: jobs.append(kw["target"]))
            monitor._schedule_wake_answer("测试")
            monitor.close()
            monitor.step(lambda: NOW)
            jobs.pop()()
            monitor.send.assert_not_called()
            monitor.local_assistant.answer.assert_not_called()
            monitor._schedule_wake_answer("重试")
            jobs.pop()()
            monitor.send.assert_called_once_with("新回答")

    def monitor(self, runtime, *, enabled=True):
        access = SimpleNamespace(policy=SimpleNamespace(enabled=lambda _name: False,
                                                        privacy=False),
                                 error="")
        wake = SimpleNamespace(enabled=enabled, error="", save=Mock(return_value=True))
        return Monitor(
            "synthetic",
            Mock(return_value=nullcontext()),
            Mock(),
            Mock(),
            access=access,
            wake_runtime=runtime,
            wake_access=wake,
            wall_clock=lambda: NOW,
        )

    def test_starts_only_with_grant_and_routes_bounded_transcript(self):
        runtime = _Runtime(events=(
            ("woke", ""),
            ("transcript", "小巡，刚才有异常吗"),
        ))
        monitor = self.monitor(runtime)
        answered = []

        class Assistant:
            def answer(self, text, _facts):
                answered.append(text)
                return "小巡：测试回答"

        monitor.local_assistant = Assistant()
        monitor.assistant_facts = lambda: object()
        monitor.step(lambda: NOW)
        self.assertEqual(runtime.started, 1)
        deadline = time.monotonic() + 1
        while not answered and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertEqual(answered, ["小巡，刚才有异常吗"])
        monitor.close()

        disabled = self.monitor(_Runtime(), enabled=False)
        disabled.step(lambda: NOW)
        self.assertEqual(disabled.wake_runtime.started, 0)

    def test_viewing_stops_wake_and_failed_release_blocks_new_input(self):
        runtime = _Runtime()
        monitor = self.monitor(runtime)
        monitor.step(lambda: NOW)
        self.assertTrue(monitor._wake_started)
        monitor._web_view = True
        monitor.step(lambda: NOW)
        self.assertFalse(monitor._wake_started)
        self.assertEqual(runtime.stopped, 1)

        stuck = self.monitor(_Runtime(release=False))
        stuck.step(lambda: NOW)
        self.assertFalse(stuck._stop_wake_for_input())
        self.assertTrue(stuck.fault)
        self.assertIn("未能释放麦克风", stuck.problem)

    def test_wake_releases_vision_before_recording_and_restores_after_result(self):
        runtime = _Runtime(events=(("woke", ""),))
        order = []
        monitor = Monitor(
            "synthetic",
            Mock(return_value=nullcontext()),
            Mock(),
            Mock(),
            access=SimpleNamespace(
                policy=SimpleNamespace(enabled=lambda _name: False,
                                        privacy=False),
                error="",
            ),
            wake_runtime=runtime,
            wake_access=SimpleNamespace(enabled=True, error="",
                                        save=Mock(return_value=True)),
            wake_vision_release=lambda: order.append("release"),
            wake_vision_restore=lambda: order.append("restore"),
            wall_clock=lambda: NOW,
        )
        monitor.local_assistant = SimpleNamespace(
            answer=lambda *_args: "小巡：测试回答")
        monitor.assistant_facts = lambda: object()
        monitor.step(lambda: NOW)
        self.assertEqual(order, ["release"])
        self.assertEqual(runtime.begun, 1)
        self.assertTrue(monitor._wake_vision_released)
        runtime.events.append(("transcript", "小巡，最近有异常吗"))
        monitor.step(lambda: NOW)
        self.assertEqual(order, ["release", "restore"])
        self.assertFalse(monitor._wake_vision_released)
        monitor.close()

    def test_vision_release_failure_cancels_without_opening_microphone(self):
        runtime = _Runtime(events=(("woke", ""),))
        monitor = Monitor(
            "synthetic",
            Mock(return_value=nullcontext()),
            Mock(),
            Mock(),
            access=SimpleNamespace(
                policy=SimpleNamespace(enabled=lambda _name: False,
                                        privacy=False),
                error="",
            ),
            wake_runtime=runtime,
            wake_access=SimpleNamespace(enabled=True, error="",
                                        save=Mock(return_value=True)),
            wake_vision_release=Mock(side_effect=RuntimeError),
            wall_clock=lambda: NOW,
        )
        monitor.step(lambda: NOW)
        self.assertEqual(runtime.cancelled, 1)
        self.assertEqual(runtime.begun, 0)
        monitor.close()

    def test_failed_speech_keeps_vision_released_until_runtime_stop_succeeds(self):
        runtime = _Runtime(
            events=(
                ("woke", ""),
                ("failed", "sensevoice_release_failed"),
            ),
            release=False,
        )
        order = []
        access = SimpleNamespace(
            policy=SimpleNamespace(enabled=lambda _name: False, privacy=False),
            error="",
        )
        monitor = Monitor(
            "synthetic",
            Mock(return_value=nullcontext()),
            Mock(),
            Mock(),
            access=access,
            wake_runtime=runtime,
            wake_access=SimpleNamespace(
                enabled=True, error="", save=Mock(return_value=True)
            ),
            wake_vision_release=lambda: order.append("release"),
            wake_vision_restore=lambda: order.append("restore"),
            wall_clock=lambda: NOW,
        )
        monitor.step(lambda: NOW)
        self.assertTrue(monitor._wake_started)
        self.assertTrue(monitor.fault)
        self.assertEqual(order, ["release"])
        self.assertIn("未能释放", monitor.problem)

        runtime.release = True
        self.assertTrue(monitor._stop_wake_for_input())
        self.assertFalse(monitor._wake_started)
        self.assertEqual(order, ["release", "restore"])
        self.assertFalse(monitor.fault)
        self.assertEqual(monitor.problem, "")

    def test_vision_restore_failure_blocks_camera_until_retry_succeeds(self):
        runtime = _Runtime(
            events=(
                ("woke", ""),
                ("failed", "sensevoice_release_failed"),
            ),
            release=False,
        )
        restored = 0
        cam = object()
        session = Mock(return_value=nullcontext(cam))

        def restore():
            nonlocal restored
            restored += 1
            if restored == 1:
                raise RuntimeError("detectors failed")

        monitor = Monitor(
            "synthetic",
            session,
            Mock(),
            Mock(),
            access=SimpleNamespace(
                policy=SimpleNamespace(enabled=lambda _name: False,
                                        privacy=False),
                error="",
            ),
            wake_runtime=runtime,
            wake_access=SimpleNamespace(
                enabled=True, error="", save=Mock(return_value=True)
            ),
            wake_vision_release=Mock(),
            wake_vision_restore=restore,
            wall_clock=lambda: NOW,
        )
        monitor.step(lambda: NOW)
        runtime.release = True
        with self.assertRaises(OSError):
            monitor._open_camera()
        self.assertTrue(monitor.fault)
        self.assertTrue(monitor._wake_vision_released)
        self.assertEqual(session.call_count, 0)

        self.assertIs(monitor._open_camera(), cam)
        self.assertFalse(monitor.fault)
        self.assertFalse(monitor._wake_vision_released)
        self.assertEqual(restored, 2)


if __name__ == "__main__":
    unittest.main()

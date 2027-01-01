"""Offline Monitor/Pet integration tests for the local official voice entry."""
import asyncio
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from board.edge.inspection import Inspection
from board.edge.permissions import Access, Policy
from board.edge.service import Link, Monitor
from spiderman.app.watch import Gate


NOW = 1_800_000_000_000


class FakeWake:
    def __init__(self):
        self.started = 0
        self.requested = 0
        self.stopped = 0
        self.request_callback = None
        self.stop_callback = None

    def start(self):
        self.started += 1
        return True

    def request_stop(self):
        self.requested += 1
        if self.request_callback is not None:
            return self.request_callback()
        return True

    def stop(self):
        self.stopped += 1
        if self.stop_callback is not None:
            return self.stop_callback()
        return True

    def drain(self):
        return ()

    def view(self):
        return {"state": "idle", "code": "listening_for_wake"}


class FakeOfficial:
    def __init__(self):
        self.state = "idle"
        self.starts = 0
        self.stops = []
        self.closes = 0
        self.steps = 0
        self.notice = ""
        self.stop_callback = None
        self.close_callback = None

    def start(self):
        self.starts += 1
        self.state = "active"
        return True

    def stop(self, reason):
        self.stops.append(reason)
        if self.stop_callback is not None:
            self.stop_callback()
        self.state = "idle"
        self.notice = "ended"

    def step(self):
        self.steps += 1

    def close(self):
        self.closes += 1
        if self.close_callback is not None:
            self.close_callback()
        self.state = "idle"
        return True

    def busy(self):
        return self.state in ("starting", "active", "stopping")

    def view(self):
        return {
            "configured": True,
            "available": self.state in ("idle", "active"),
            "state": self.state,
            "can_toggle": self.state in ("idle", "active"),
            "notice_code": self.notice,
            "notice": "",
        }


class FakeLease:
    def __init__(self):
        self.valid_value = True
        self.entered = 0
        self.exited = 0
        self.exit_error = None

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *_args):
        self.exited += 1
        if self.exit_error is not None:
            raise self.exit_error

    def valid(self):
        return self.valid_value


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        config = {
            "source_id": "source",
            "app_id": "app",
            "tenant_key": "tenant",
            "chat_id": "chat",
            "open_id": "open",
        }
        self.access = Access(self.home, config)
        self.access.save(Policy(("喊话",), (), False, True, False))
        self.wake = FakeWake()
        self.official = FakeOfficial()
        self.lease = FakeLease()
        self.sent = []
        self.monitor = Monitor(
            "source",
            lambda: nullcontext(),
            Mock(),
            self.sent.append,
            live_factory=lambda *args, **kwargs: None,
            access=self.access,
            wake_runtime=self.wake,
            wake_access=SimpleNamespace(enabled=True, error="", save=Mock(return_value=True)),
            wall_clock=lambda: NOW,
            online=lambda: True,
            lease=lambda: self.lease,
            official_voice=self.official,
        )
        self.addCleanup(self.monitor.close)

    def test_local_tap_requests_start_without_blocking_and_stops_local_wake(self):
        self.monitor.step(lambda: NOW)
        self.assertEqual(1, self.wake.started)
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.assertEqual(0, self.official.starts)
        self.monitor.step(lambda: NOW)
        self.assertEqual(1, self.official.starts)
        self.assertEqual(1, self.wake.stopped)
        self.assertFalse(self.monitor._wake_input_blocked() is False)
        self.assertTrue(self.monitor._auto_audio_busy())
        self.assertEqual("active", self.monitor.pet_voice_view()["state"])
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.monitor.step(lambda: NOW)
        self.assertEqual(["manual"], self.official.stops)
        self.assertEqual(2, self.wake.started)

    def test_immediate_official_exit_does_not_reopen_microphone(self):
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.monitor.step(lambda: NOW)
        self.assertEqual(1, self.official.starts)
        self.official.state = "idle"
        self.monitor.step(lambda: NOW)
        self.assertEqual(1, self.official.starts)
        self.assertFalse(self.monitor._official_requested)
        self.assertIsNone(self.monitor.lease_owner)

    def test_watch_remains_eligible_but_privacy_close_stops_voice(self):
        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.monitor.count = 0
        self.assertTrue(self.monitor.pet_voice_view()["can_toggle"])
        self.official.state = "active"
        self.monitor.local_privacy()
        self.assertEqual(1, self.official.closes)
        self.assertFalse(self.monitor.pet_voice_view()["can_toggle"])

    def test_link_disconnect_closes_active_official_voice_once(self):
        self.official.state = "active"
        self.monitor._official_requested = True
        link = Link("chat")
        link.output = Mock(disconnects=0, reconnected_at=0)
        link.output.is_connected.return_value = True
        original_close = self.monitor.close

        with patch.object(
            self.monitor, "close", wraps=original_close
        ) as close:
            link.poll(None, self.monitor, NOW)
            close.assert_not_called()

            link.output.disconnects = 1
            link.output.is_connected.return_value = False
            link.poll(None, self.monitor, NOW)

            close.assert_called_once_with()
            self.assertEqual(["manual"], self.official.stops)
            self.assertEqual(1, self.official.closes)
            self.assertFalse(self.monitor._official_requested)

            link.poll(None, self.monitor, NOW)
            link.poll(None, self.monitor, NOW)
            link.output.is_connected.return_value = True
            link.poll(None, self.monitor, NOW)

            close.assert_called_once_with()
            self.assertEqual(["manual"], self.official.stops)
            self.assertEqual(1, self.official.closes)

    def test_wifi_loss_cancels_voice_and_does_not_restart_on_sdk_recovery(self):
        self.official.state = "active"
        self.monitor._official_requested = True
        link = Link("chat")
        link.output = Mock(disconnects=0, reconnected_at=0, reconnecting=False)
        link.output.is_connected.side_effect = lambda: not link.output.reconnecting
        ws = SimpleNamespace(_conn=Mock())
        tick = [0.]

        async def sleep(delay):
            tick[0] += delay
            self.assertLessEqual(tick[0], 4.)

        link.poll(None, self.monitor, NOW)
        with patch("board.edge.service._uses_wifi", return_value=True), \
                patch("board.edge.service._wifi_state", return_value="down"), \
                patch("board.edge.service.time.monotonic", side_effect=lambda: tick[0]):
            asyncio.run(link._watch_wifi(ws, ws._conn, sleep))
        link.poll(None, self.monitor, NOW + 4000)
        self.assertFalse(self.monitor._official_requested)
        self.assertEqual(self.official.closes, 1)
        link._disconnected()
        link._reconnected(NOW + 5000)
        link.poll(None, self.monitor, NOW + 5100)
        self.assertEqual(self.official.closes, 1)
        self.assertEqual(self.official.state, "idle")

    def test_privacy_snapshot_switches_before_blocking_voice_close(self):
        self.monitor.step(lambda: NOW)
        self.official.state = "active"
        seen = []
        seen_private = []
        original_close = self.official.close

        def close():
            seen.append(self.monitor.tool_snapshot())
            seen_private.append(self.monitor.private)
            return original_close()

        self.official.close = close
        self.monitor.local_privacy()

        self.assertEqual(1, len(seen))
        self.assertEqual("privacy", seen[0]["mode"])
        self.assertTrue(seen[0]["privacy"])
        self.assertEqual([True], seen_private)

    def test_close_releases_camera_before_blocking_audio_cleanup(self):
        events = []

        class CameraOwner:
            def __enter__(self):
                return object()

            def __exit__(self, *_args):
                events.append("camera.exit")

        owner = CameraOwner()
        self.monitor._ensure_lease()
        self.monitor.owner = owner
        self.monitor.cam = object()
        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.monitor._wake_started = True
        self.official.state = "active"
        self.official.stop_callback = lambda: events.append("voice.stop")
        self.official.close_callback = lambda: events.append("voice.close")
        self.wake.request_callback = lambda: events.append("wake.request")
        self.wake.stop_callback = lambda: events.append("wake.stop")

        self.monitor.close()

        self.assertLess(events.index("voice.stop"), events.index("camera.exit"))
        self.assertLess(events.index("wake.request"), events.index("camera.exit"))
        self.assertLess(events.index("camera.exit"), events.index("voice.close"))
        self.assertLess(events.index("camera.exit"), events.index("wake.stop"))

    def test_camera_release_failure_retains_owner_and_lease(self):
        class BrokenOwner:
            def __exit__(self, *_args):
                raise OSError("synthetic camera release failure")

        owner = BrokenOwner()
        self.monitor._ensure_lease()
        self.monitor.owner = owner
        self.monitor.cam = object()

        self.assertFalse(self.monitor._close_camera())

        self.assertIs(owner, self.monitor.owner)
        self.assertIsNotNone(self.monitor.cam)
        self.assertIs(self.lease, self.monitor.lease_owner)
        self.assertEqual(0, self.lease.exited)
        self.assertTrue(self.monitor.fault)

    def test_close_wake_failure_keeps_lease_for_retry(self):
        self.monitor._ensure_lease()
        self.monitor._wake_started = True
        self.wake.stop_callback = lambda: False

        self.monitor.close()

        self.assertEqual(1, self.wake.stopped)
        self.assertIs(self.lease, self.monitor.lease_owner)
        self.assertEqual(0, self.lease.exited)
        self.assertTrue(self.monitor.fault)

    def test_policy_change_stops_running_official_voice(self):
        self.official.state = "active"
        self.monitor._official_requested = True

        self.monitor.save_policy(Policy(("喊话",), (), False, True, False))

        self.assertIn("authorization", self.official.stops)
        self.assertFalse(self.monitor._official_requested)

    def test_status_reports_the_latched_resource_fault(self):
        self.monitor.fault = True
        for problem in ("语音资源释放异常，请到现场检查", "运行占用标记已变化，请现场核查",
                        "相机释放异常，请到现场检查", ""):
            with self.subTest(problem=problem):
                self.monitor.problem = problem
                self.assertEqual(self.monitor.status(), problem or "资源释放异常，请到现场检查")

    def test_fault_does_not_hide_stop_for_active_official_voice(self):
        self.official.state = "active"
        self.monitor.fault = True

        view = self.monitor.pet_voice_view()

        self.assertTrue(view["can_toggle"])
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.assertFalse(self.monitor._official_requested)

    def test_ended_live_pending_demo_and_residual_camera_block_start(self):
        closed = threading.Event()
        closed.set()
        self.monitor.live = SimpleNamespace(
            closed=closed, purpose="video", grant=SimpleNamespace(used=True)
        )
        self.assertEqual("live", self.monitor._official_start_block_reason())

        self.monitor.live = None
        self.monitor._pending_demo = SimpleNamespace()
        self.assertNotEqual("", self.monitor._official_start_block_reason())

        self.monitor._pending_demo = None
        self.monitor.owner = object()
        self.monitor.cam = object()
        self.assertEqual("busy", self.monitor._official_start_block_reason())

        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.assertEqual("", self.monitor._official_start_block_reason())

    def test_official_start_requires_shared_audio_arbitration_lock(self):
        self.monitor.step(lambda: NOW)
        self.assertTrue(self.monitor._voice_message_lock.acquire(False))
        try:
            self.assertFalse(self.monitor._start_official_voice())
        finally:
            self.monitor._voice_message_lock.release()
        self.assertEqual(0, self.official.starts)
        self.assertEqual(0, self.wake.stopped)

    def test_official_start_stops_when_announcer_does_not_become_idle(self):
        self.monitor.step(lambda: NOW)
        self.monitor.announcer = SimpleNamespace(
            state={}, stop=Mock(), wait_idle=Mock(return_value=False)
        )

        self.assertFalse(self.monitor._start_official_voice())

        self.assertEqual(0, self.official.starts)
        self.assertEqual(1, self.lease.entered)
        self.assertEqual(1, self.lease.exited)

    def test_voice_message_and_official_start_share_arbitration(self):
        audio = Mock()
        self.monitor.announcer = SimpleNamespace(
            audio=audio, state={}, stop=Mock(),
            wait_idle=Mock(return_value=True),
        )
        self.monitor._stream_pcm = lambda *_args: True
        self.monitor._wake_started = True
        entered = threading.Event()
        release = threading.Event()

        def blocking_stop():
            entered.set()
            release.wait(2)
            return True

        self.wake.stop_callback = blocking_stop
        result = []
        worker = threading.Thread(
            target=lambda: result.append(
                self.monitor.play_voice_message(
                    b"\0\0" * 320, NOW - 1, NOW + 5000
                )
            )
        )
        worker.start()
        self.assertTrue(entered.wait(1))
        try:
            self.assertFalse(self.monitor._start_official_voice())
        finally:
            release.set()
            worker.join(timeout=2)
        self.assertEqual(["played"], result)
        self.assertEqual(0, self.official.starts)

    def test_official_start_blocks_concurrent_voice_message(self):
        audio = Mock()
        self.monitor.announcer = SimpleNamespace(
            audio=audio, state={}, stop=Mock(),
            wait_idle=Mock(return_value=True),
        )
        self.monitor._wake_started = True
        entered = threading.Event()
        release = threading.Event()

        def blocking_stop():
            entered.set()
            release.wait(2)
            return True

        self.wake.stop_callback = blocking_stop
        result = []
        worker = threading.Thread(
            target=lambda: result.append(
                self.monitor._start_official_voice()
            )
        )
        worker.start()
        self.assertTrue(entered.wait(1))
        try:
            self.assertEqual(
                "busy",
                self.monitor.play_voice_message(
                    b"\0\0" * 320, NOW - 1, NOW + 5000
                ),
            )
        finally:
            release.set()
            worker.join(timeout=2)
        self.assertEqual([True], result)
        self.assertEqual(1, self.official.starts)
        audio.write.assert_not_called()

    def test_cleanup_fault_halts_the_monitor(self):
        self.monitor.step(lambda: NOW)
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.official.start = lambda: False
        self.official.view = lambda: {
            "configured": True,
            "available": False,
            "state": "fault",
            "can_toggle": False,
            "notice_code": "cleanup_failed",
            "notice": "语音资源尚未释放，请退出检查",
        }
        self.monitor.step(lambda: NOW)
        self.assertTrue(self.monitor.fault)
        self.assertEqual("语音资源释放异常，请到现场检查", self.monitor.problem)

    def test_replaced_lease_stops_owned_voice_and_halts_the_monitor(self):
        self.monitor.step(lambda: NOW)
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.monitor.step(lambda: NOW)
        self.assertEqual("active", self.official.state)
        self.lease.valid_value = False
        self.monitor.step(lambda: NOW)
        self.assertEqual(["ownership"], self.official.stops)
        self.assertTrue(self.monitor.fault)
        self.assertEqual("运行占用标记已变化，请现场核查", self.monitor.problem)

    def test_replaced_lease_also_stops_watch_without_voice(self):
        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.monitor.cam = object()
        self.monitor._ensure_lease()
        self.assertEqual(1, self.lease.entered)
        self.lease.valid_value = False
        self.monitor.step(lambda: NOW)
        self.assertIsNone(self.monitor.watch)
        self.assertIsNone(self.monitor.cam)
        self.assertEqual(1, self.lease.exited)
        self.assertTrue(self.monitor.fault)
        self.assertEqual("运行占用标记已变化，请现场核查", self.monitor.problem)

    def test_other_audio_consumers_are_blocked_while_official_voice_runs(self):
        self.official.state = "active"
        self.assertEqual("busy", self.monitor.play_voice_message(b"\0\0" * 1600, NOW - 1, NOW + 1000))
        self.assertFalse(self.monitor.manual_warning())
        self.assertFalse(self.monitor._start_live("speak"))

    def test_watch_metrics_separate_startup_gap_from_active_samples(self):
        from board.edge.telemetry import Metrics
        self.monitor.metrics = Metrics()
        self.monitor._assistant_detection_monotonic = 10.0
        self.monitor._measure_voice_watch(10.25)
        self.monitor._official_last_state = "starting"
        self.monitor._measure_voice_watch(11.0)
        self.monitor._official_last_state = "active"
        self.monitor._assistant_detection_monotonic = 11.0
        self.monitor._measure_voice_watch(11.25)
        measured = self.monitor.metrics.snapshot()
        self.assertEqual({"o5_active_watch_samples": 1}, measured["counters"])
        self.assertEqual(2, measured["timers"]["o5_watch_gap"]["count"])
        self.assertEqual(1000, measured["timers"]["o5_watch_gap"]["max_ms"])

    def test_tool_snapshot_is_immutable_minimal_and_tracks_watch_state(self):
        self.monitor.step(lambda: NOW)
        snapshot = self.monitor.tool_snapshot()
        self.assertEqual("unarmed", snapshot["mode"])
        self.assertFalse(snapshot["camera"])
        self.assertFalse(snapshot["people_available"])
        self.assertNotIn("source", snapshot)
        self.assertNotIn("binding", snapshot)

        fire, smoke = Gate(), Gate()
        for at in (0, 200, 500):
            fire.update(True, at)
        self.monitor.watch = SimpleNamespace(
            reference=True,
            gates={
                "fire": fire,
                "smoke": smoke,
            },
        )
        self.monitor.cam = object()
        self.monitor.count = 2
        self.monitor._assistant_people_available = True
        self.monitor._assistant_hazards_available = True
        self.monitor._assistant_detection_monotonic = time.monotonic()
        self.monitor._publish_tool_snapshot()
        snapshot = self.monitor.tool_snapshot()
        self.assertEqual("armed", snapshot["mode"])
        self.assertEqual(2, snapshot["people_count"])
        self.assertEqual(("fire",), snapshot["active_hazards"])
        self.assertIn("疑似火焰", self.monitor.pet_voice_view()["notice"])
        self.assertTrue(fire.active)
        self.assertEqual(0, fire.count)

    def test_missing_hazard_gate_keeps_hazard_status_unknown(self):
        self.monitor.step(lambda: NOW)
        self.monitor.watch = SimpleNamespace(
            reference=True,
            gates={"fire": SimpleNamespace(active=False, count=0)},
        )
        self.monitor.cam = object()
        self.monitor.count = 0
        self.monitor._assistant_people_available = True
        self.monitor._assistant_hazards_available = True
        self.monitor._assistant_detection_monotonic = time.monotonic()
        self.monitor._publish_tool_snapshot()

        snapshot = self.monitor.tool_snapshot()
        self.assertFalse(snapshot["hazards_available"])
        self.assertEqual((), snapshot["active_hazards"])

    def test_stale_or_paused_detection_and_new_arm_never_reuse_old_results(self):
        self.monitor.step(lambda: NOW)
        self.monitor.watch = SimpleNamespace(
            reference=True,
            gates={
                "fire": Gate(),
                "smoke": Gate(),
            },
        )
        self.monitor.cam = object()
        self.monitor.count = 2
        self.monitor._assistant_people_available = True
        self.monitor._assistant_hazards_available = True
        self.monitor._assistant_detection_monotonic = time.monotonic() - 10
        self.monitor._publish_tool_snapshot()
        snapshot = self.monitor.tool_snapshot()
        self.assertFalse(snapshot["people_available"])
        self.assertFalse(snapshot["hazards_available"])
        self.assertIsNone(snapshot["detected_monotonic"])

        self.monitor._assistant_detection_monotonic = time.monotonic()
        self.monitor.cam = None
        self.monitor._publish_tool_snapshot()
        snapshot = self.monitor.tool_snapshot()
        self.assertFalse(snapshot["people_available"])
        self.assertFalse(snapshot["hazards_available"])

        self.monitor.watch = None
        self.monitor._open_camera = lambda _profile=None: object()
        self.monitor._arm(NOW)
        self.assertFalse(self.monitor._assistant_people_available)
        self.assertFalse(self.monitor._assistant_hazards_available)
        self.assertIsNone(self.monitor._assistant_detection_monotonic)
        self.monitor._publish_tool_snapshot()
        snapshot = self.monitor.tool_snapshot()
        self.assertEqual("pending", snapshot["mode"])
        self.assertFalse(snapshot["people_available"])
        self.assertFalse(snapshot["hazards_available"])

    def test_official_voice_blocks_new_camera_photo_inspection_and_web_view(self):
        self.monitor.step(lambda: NOW)
        self.official.state = "active"
        self.access.save(
            self.access.policy.local(
                ("回图", "连线", "喊话"),
                standby=True,
                web=True,
            )
        )
        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.monitor.photo = Mock()
        self.monitor.inspection = Inspection(Mock())
        denied = []
        self.monitor.web = SimpleNamespace(
            running=True,
            deny_view=lambda view_id, reason: denied.append((view_id, reason))
        )

        self.assertFalse(self.monitor._photo_allowed())
        self.assertFalse(self.monitor._video_allowed())
        self.assertFalse(self.monitor._web_video_allowed())
        self.assertFalse(self.monitor.inspection.ready(self.monitor))
        self.monitor._request_photo(NOW)
        self.assertIsNone(self.monitor.request)
        self.assertEqual(
            "官方语音运行中，请先结束对话。",
            self.sent[-1],
        )

        self.monitor.watch = None
        self.monitor.inspection.command(
            self.monitor, "智能巡检", NOW, NOW
        )
        self.assertIsNone(self.monitor.inspection.pending)
        self.assertFalse(self.monitor.inspection.busy())

        self.monitor._open_camera = Mock()
        self.monitor._handle_web_intent(
            {"type": "view_start", "id": "view-1", "at": NOW}, NOW
        )
        self.assertEqual([("view-1", "denied")], denied)
        self.monitor._open_camera.assert_not_called()

    def test_failed_lease_release_keeps_ownership_tracked_and_faults(self):
        self.monitor._ensure_lease()
        self.lease.exit_error = OSError("synthetic release failure")

        self.assertFalse(self.monitor._release_lease_force())
        self.assertIs(self.lease, self.monitor.lease_owner)
        self.assertIs(self.lease, self.monitor._lease_identity)
        self.assertTrue(self.monitor.fault)

    def test_close_waits_for_voice_message_lock_and_clears_pending_on_proof(self):
        audio = Mock()
        self.monitor.announcer = SimpleNamespace(
            audio=audio,
            state={},
            stop=Mock(),
            wait_idle=Mock(return_value=True),
        )
        started = threading.Event()
        release = threading.Event()
        result = []

        def stream(_audio, _pcm, keep):
            started.set()
            release.wait(2)
            return keep()

        self.monitor._stream_pcm = stream
        worker = threading.Thread(
            target=lambda: result.append(
                self.monitor.play_voice_message(
                    b"\0\0" * 320, NOW - 1, NOW + 5000
                )
            )
        )
        worker.start()
        self.assertTrue(started.wait(1))

        closer = threading.Thread(target=self.monitor.close)
        closer.start()
        deadline = time.monotonic() + 1
        while (not self.monitor._close_cleanup_pending
               and time.monotonic() < deadline):
            time.sleep(0.01)
        self.assertTrue(self.monitor._close_cleanup_pending)
        self.assertTrue(closer.is_alive())

        release.set()
        worker.join(timeout=2)
        closer.join(timeout=2)

        self.assertEqual(["denied"], result)
        self.assertFalse(closer.is_alive())
        self.assertFalse(self.monitor._close_cleanup_pending)
        self.assertFalse(self.monitor.fault)
        self.assertGreaterEqual(audio.stop.call_count, 1)

    def test_close_keeps_audio_cleanup_pending_when_lock_cannot_be_proved(self):
        self.assertTrue(self.monitor._voice_message_lock.acquire(False))
        try:
            with patch("board.edge.service.VOICE_MESSAGE_CLOSE_WAIT", 0.05):
                self.monitor.close()
            self.assertTrue(self.monitor._close_cleanup_pending)
            self.assertTrue(self.monitor.fault)
        finally:
            self.monitor._voice_message_lock.release()

        self.monitor.close()
        self.assertFalse(self.monitor._close_cleanup_pending)

    def test_close_stops_and_waits_for_manual_warning(self):
        audio = Mock()
        self.monitor.announcer = SimpleNamespace(
            audio=audio,
            state={},
            stop=Mock(),
            wait_idle=Mock(return_value=True),
        )
        started = threading.Event()
        release = threading.Event()

        def stream(_audio, _pcm, keep):
            started.set()
            release.wait(2)
            return keep()

        self.monitor._stream_pcm = stream
        self.assertTrue(self.monitor.manual_warning())
        self.assertTrue(started.wait(1))

        closer = threading.Thread(target=self.monitor.close)
        closer.start()
        deadline = time.monotonic() + 1
        while (not self.monitor._close_cleanup_pending
               and time.monotonic() < deadline):
            time.sleep(0.01)
        self.assertTrue(self.monitor._close_cleanup_pending)
        self.assertTrue(closer.is_alive())

        release.set()
        closer.join(timeout=2)

        self.assertFalse(closer.is_alive())
        self.assertFalse(self.monitor._close_cleanup_pending)
        self.assertFalse(self.monitor._manual_warning_active)
        self.assertFalse(self.monitor._voice_message_lock.locked())

    def test_failed_live_cleanup_remains_retryable(self):
        class FakeLive:
            purpose = "video"

            def __init__(self):
                self.alive = True
                self.joined = 0
                self.audio = Mock()
                self.thread = self

            def is_alive(self):
                return self.alive

            def join(self, timeout=None):
                self.joined += 1

            def stop(self):
                return True

        live = FakeLive()
        self.monitor.live = live

        self.monitor.close()

        self.assertIs(live, self.monitor._closing_live)
        self.assertTrue(self.monitor._close_cleanup_pending)
        self.assertTrue(self.monitor.fault)

        live.alive = False
        self.monitor.close()

        self.assertIsNone(self.monitor._closing_live)
        self.assertFalse(self.monitor._close_cleanup_pending)
        self.assertGreaterEqual(live.joined, 1)
        self.assertGreaterEqual(live.audio.stop.call_count, 1)

    def test_failed_pending_demo_cleanup_remains_retryable(self):
        class FakePending:
            def __init__(self):
                self.calls = 0

            def stop(self):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("synthetic stop failure")
                return True

        pending = FakePending()
        self.monitor._pending_demo = pending

        self.monitor.close()

        self.assertIs(pending, self.monitor._closing_pending_demo)
        self.assertTrue(self.monitor._close_cleanup_pending)
        self.assertTrue(self.monitor.fault)

        self.monitor.close()

        self.assertIsNone(self.monitor._closing_pending_demo)
        self.assertFalse(self.monitor._close_cleanup_pending)
        self.assertEqual(2, pending.calls)

    def test_close_cleanup_pending_blocks_all_new_hardware_and_audio_entries(self):
        self.monitor._close_cleanup_pending = True
        real_open_camera = self.monitor._open_camera
        self.monitor._open_camera = Mock()
        self.monitor.photo = Mock()
        self.monitor.live_factory = Mock()
        self.monitor.access.save(
            self.access.policy.local(
                ("回图", "连线", "喊话", "现场回话"),
                standby=True,
                web=True,
            )
        )
        self.monitor.apply_grants()

        self.monitor._arm(NOW)
        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.monitor.count = 0
        self.monitor._assistant_people_available = True
        self.monitor._assistant_detection_monotonic = time.monotonic()
        self.monitor._request_photo(NOW)
        self.assertFalse(self.monitor._start_official_voice())
        self.assertFalse(self.monitor._start_live("video"))
        self.assertFalse(self.monitor._start_demo())
        self.assertFalse(self.monitor.manual_warning())
        self.assertEqual(
            "busy",
            self.monitor.play_voice_message(
                b"\0\0" * 320, NOW - 1, NOW + 5000
            ),
        )
        with self.assertRaises(OSError):
            real_open_camera()
        self.monitor._publish_tool_snapshot()

        self.assertIsNone(self.monitor.request)
        self.monitor.photo.assert_not_called()
        self.monitor.live_factory.assert_not_called()
        self.assertTrue(self.monitor._wake_input_blocked())
        snapshot = self.monitor.tool_snapshot()
        self.assertEqual("fault", snapshot["mode"])
        self.assertFalse(snapshot["camera"])
        self.assertFalse(snapshot["people_available"])
        self.assertTrue(snapshot["fault"])

    def test_finish_live_close_isolates_direct_view_ui_failure(self):
        live = SimpleNamespace(
            purpose="video",
            thread=SimpleNamespace(is_alive=lambda: False),
            audio=Mock(),
            stop=Mock(return_value=True),
        )
        self.monitor.live = live
        self.monitor._direct_view_key = object()
        self.monitor._show_direct_phase = Mock(side_effect=RuntimeError("synthetic UI"))

        self.monitor.close()

        self.assertIsNone(self.monitor._direct_view_key)
        self.assertIsNone(self.monitor._closing_live)
        self.assertFalse(self.monitor._close_cleanup_pending)
        self.assertFalse(self.monitor.fault)
        self.monitor._show_direct_phase.assert_called_once_with("ended")

    def test_pet_voice_request_race_blocks_arm_and_photo_before_start(self):
        self.monitor.step(lambda: NOW)
        self.assertTrue(self.monitor.pet_voice_toggle())
        self.assertTrue(self.monitor._official_requested)
        self.assertEqual(0, self.official.starts)

        self.monitor._open_camera = Mock()
        self.monitor._arm(NOW)
        self.monitor._open_camera.assert_not_called()
        self.assertIsNone(self.monitor.watch)
        self.assertIn("官方语音", self.sent[-1])

        self.monitor.watch = SimpleNamespace(reference=True, gates={})
        self.monitor.photo = Mock()
        self.monitor.access.save(
            self.access.policy.local(
                ("回图", "喊话"),
                standby=True,
                web=False,
            )
        )
        self.monitor.apply_grants()
        self.monitor._request_photo(NOW)
        self.assertIsNone(self.monitor.request)
        self.monitor.photo.assert_not_called()
        self.assertIn("官方语音", self.sent[-1])


if __name__ == "__main__":
    unittest.main()

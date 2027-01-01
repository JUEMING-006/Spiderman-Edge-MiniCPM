"""Offline P6.1 regressions. Fake transport, simulated clocks, no accounts."""
import asyncio
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from board.edge.auto_events import AutoNotice
from board.edge.service import Commands, Link, Menu, Monitor
from board.edge.telemetry import Metrics
from spiderman.notifications.feishu_output import Receipt
from tests.test_edge import message


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.commands = Commands(dict(open_id="ou_test", chat_id="oc_test",
            tenant_key="test", app_id="cli_example", max_event_age_ms=30000), ":memory:", 900)
        self.addCleanup(self.commands.db.close)
        self.link = Link("oc_test")
        self.output = Mock(disconnects=0, reconnected_at=0, reconnecting=False)
        self.output.is_connected.side_effect = lambda: not self.output.reconnecting
        self.output.send_card.return_value = Receipt("accepted", "om_fresh")
        self.link.output = self.output
        self.monitor = Monitor("test", nullcontext, Mock(), self.link.send,
                               menu=self.link.send, online=self.link.connected)
        self.addCleanup(self.monitor.close)

    def poll(self, now=1100):
        self.link.poll(self.commands, self.monitor, now)

    def simulate_wifi(self, samples, *, same_route=True, replace=False, gap=1.0):
        from board.edge import service
        conn = Mock()
        ws = SimpleNamespace(_conn=conn)
        clock = [0.]
        series = iter(samples)
        async def sleep(seconds):
            self.assertEqual(seconds, 1)
            clock[0] += gap
            if replace or clock[0] > len(samples) * gap:
                ws._conn = object()
        with patch.object(service, "_uses_wifi", return_value=same_route), \
                patch.object(service, "_wifi_state", side_effect=lambda: next(series)), \
                patch.object(service.time, "monotonic", side_effect=lambda: clock[0]):
            asyncio.run(self.link._watch_wifi(ws, conn, sleep))
        return conn

    def test_wifi_loss_fences_old_generation_before_sdk_notices(self):
        self.link.receive(message("设防", 1000))
        self.poll()
        self.assertIsNotNone(self.monitor.watch)
        self.link.receive(message("拍照", 1010))
        self.link.reason = "online"
        conn = self.simulate_wifi(["down"] * 4)
        conn.transport.abort.assert_called_once_with()
        self.assertFalse(self.link.connected())
        self.assertEqual(self.link.reason, "disconnected")
        self.assertFalse(self.link.receive(message("设防", 1020)))
        self.poll()
        self.assertIsNone(self.monitor.watch)
        self.assertTrue(self.link.inbox.empty())
        self.link._disconnected()
        self.assertEqual(self.output.disconnects, 1)
        self.link._reconnected(1300)
        self.link.receive(message("设防", 1200))
        self.poll(1400)
        self.assertIsNone(self.monitor.watch)
        self.link.receive(message("设防", 1401))
        self.poll(1410)
        self.assertIsNotNone(self.monitor.watch)

    def test_wifi_jitter_unknown_other_routes_or_stale_task_never_cut_socket(self):
        for samples, kw in [
                (["down"] * 3 + ["up"] + ["down"] * 3, {}),
                (["down"] * 3 + [None] + ["down"] * 3, {}),
                (["down"] * 4, {"same_route": False}),
                (["down"] * 4, {"replace": True}),
                (["down"] * 4, {"gap": 5.})]:
            with self.subTest(kw=kw, samples=samples):
                self.simulate_wifi(samples, **kw).transport.abort.assert_not_called()
                self.assertTrue(self.link.connected())

    def test_wifi_probe_needs_matching_local_address_and_explicit_state(self):
        from board.edge import service
        ws = SimpleNamespace(local_address=("192.0.2.10", 1234))
        with patch.object(service, "wifi_address", return_value="192.0.2.10"):
            self.assertTrue(service._uses_wifi(ws))
            self.assertFalse(service._uses_wifi(SimpleNamespace(local_address=None)))
        with patch.object(service, "wifi_address", return_value="192.0.2.11"):
            self.assertFalse(service._uses_wifi(ws))
        with patch.object(service, "wifi_address", side_effect=OSError()):
            self.assertFalse(service._uses_wifi(ws))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "operstate"
            self.assertIsNone(service._wifi_state(path))
            for raw, expected in ((b"down\n","down"),(b"up\n","up"),(b"unknown",None),(b"\xff",None)):
                path.write_bytes(raw)
                self.assertEqual(service._wifi_state(path), expected)

    def test_watch_metrics_are_numeric_and_only_use_known_timing_fields(self):
        self.monitor.metrics = Metrics()
        sample = SimpleNamespace(timings={"detect_ms": 3.4, "encode_ms": 4, "stats_ms": 8,
                                         "color_ms": 2, "read_ms": 7, "untrusted": 42})
        self.monitor._measure_watch_frame(sample)
        self.monitor._measure_watch_frame(SimpleNamespace(timings={"color_ms": float("nan")}))
        stats = self.monitor.metrics.snapshot()["timers"]
        self.assertEqual(set(stats), {"watch_detect_ms","watch_encode_ms","watch_stats_ms",
                                      "watch_color_ms","watch_read_ms"})
        self.assertEqual(stats["watch_color_ms"]["count"], 1)
        self.assertEqual(stats["watch_stats_ms"]["last_ms"], 8)

    def test_outage_invalidates_original_controls_once_and_requires_fresh_arm(self):
        self.link.receive(message("设防", 1000))
        self.poll()
        self.assertIsNotNone(self.monitor.watch)
        self.link.sent_menu = self.link.sent_history = object()
        self.link.status_message_id = "om_old"
        self.link.event_cards["old"] = {}
        self.link.receive(message("开启值守", 1050))
        with patch.object(self.monitor, "close", wraps=self.monitor.close) as close:
            self.link._disconnected()
            self.poll()
            self.link._disconnected()
            self.poll()
            self.assertIsNone(self.monitor.watch)
            self.assertIsNone(self.link.sent_menu)
            self.assertIsNone(self.link.status_message_id)
            self.assertIsNone(self.link.sent_history)
            self.assertFalse(self.link.event_cards)
            self.assertTrue(self.link.inbox.empty())
            self.assertTrue(self.link.outbox.empty())
            self.assertEqual(self.output.disconnects, 1)
            self.link._reconnected(1200)
            self.link.receive(message("设防", 1150))
            self.poll(1250)
            self.assertIsNone(self.monitor.watch)
            self.link.receive(message("设防", 1210))
            self.poll(1250)
            self.assertIsNotNone(self.monitor.watch)
            close.assert_called_once()

    def test_inbox_full_does_not_replay_arm_or_permanently_disable_transport(self):
        for i in range(24):
            self.assertTrue(self.link.receive(message("设防", 1000+i)))
        self.assertFalse(self.link.receive(message("全部停止", 1030)))
        self.assertFalse(self.link.connected())
        self.poll()
        self.assertTrue(self.link.connected())
        self.assertTrue(self.link.inbox.empty())
        self.assertIsNone(self.monitor.watch)
        self.link.receive(message("状态", 1150))
        self.poll(1200)
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.output.send_card.assert_called_once()

    def test_fast_reconnect_clears_full_old_queues_without_losing_fresh_work(self):
        events = Mock()
        for i in range(23):
            self.assertTrue(self.link.receive(message("设防", 1000+i)))
            self.assertTrue(self.link.send(f"old-{i}"))
        self.assertTrue(self.link.receive(message("设防", 1023)))
        self.assertTrue(self.link.notice(AutoNotice(
            "text", "old-event", "old notice", lambda: True,
            {"channel": "feishu_text", "_events": events})))
        for _ in range(8):
            self.link.agent_results.put_nowait((0, object()))
        self.assertTrue(self.link.inbox.full() and self.link.outbox.full()
                        and self.link.agent_results.full())

        self.link._disconnected()
        self.link._reconnected(1300)

        self.assertTrue(self.link.agent_results.empty())
        events.mark_delivery.assert_not_called()
        self.assertTrue(self.link.receive(message("状态", 1301)))
        self.assertTrue(self.link.send("fresh"))
        with patch.object(self.monitor, "command",
                          wraps=self.monitor.command) as command:
            self.poll(1400)
        self.poll(1401)
        self.assertEqual(self.output.disconnects, 1)
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0], "状态")
        self.assertIsNone(self.monitor.watch)
        self.assertEqual(self.link.outbox.qsize(), 2)
        queued = [self.link.outbox.get_nowait()[2] for _ in range(2)]
        self.assertEqual(queued[0], "fresh")
        self.assertIsInstance(queued[1], Menu)
        events.mark_delivery.assert_called_once()
        self.assertEqual(events.mark_delivery.call_args.args[2], "skipped")
        self.output.send_text.assert_not_called()

    def test_unpolled_outages_bound_deferred_notices_and_recover_after_poll(self):
        events = Mock()
        self.output.send_text.return_value = Receipt("accepted", "om_text")
        capacity = self.link.outbox.maxsize

        def auto_notice(index):
            return AutoNotice("text", f"old-{index}", f"notice-{index}",
                              lambda: True, {"channel": "feishu_text", "_events": events})

        for index in range(capacity):
            self.assertTrue(self.link.notice(auto_notice(index)))
            self.link._disconnected()
            self.link._reconnected(1100 + index)

        events.mark_delivery.assert_not_called()
        self.assertFalse(self.link.notice(auto_notice(capacity)))
        self.assertTrue(self.link.send("fresh"))
        self.assertTrue(self.link.receive(message("状态", 1400)))
        with patch.object(self.monitor, "command",
                          wraps=self.monitor.command) as command:
            self.poll(1500)

        command.assert_called_once()
        self.assertEqual(command.call_args.args[0], "状态")
        self.assertEqual(events.mark_delivery.call_count, capacity)
        self.assertEqual([call.args[0] for call in events.mark_delivery.call_args_list],
                         [f"old-{index}" for index in range(capacity)])
        self.assertTrue(all(call.args[1:3] == ("feishu_text", "skipped")
                            for call in events.mark_delivery.call_args_list))
        self.assertTrue(self.link.notice(auto_notice(capacity)))
        while not self.link.outbox.empty():
            self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertEqual(events.mark_delivery.call_count, capacity + 1)
        self.assertEqual(events.mark_delivery.call_args.args[0], f"old-{capacity}")
        self.assertEqual(events.mark_delivery.call_args.args[1:3],
                         ("feishu_text", "accepted"))

    def test_delivery_pressure_clears_retained_media_and_recovers(self):
        for _ in range(24):
            self.link.send((b"synthetic", lambda: True))
        self.assertFalse(self.link.notice(AutoNotice("text", "ev", "test", lambda: True)))
        self.poll()
        self.assertTrue(self.link.outbox.empty())
        self.assertTrue(self.link.send("fresh"))
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.output.send_photo.assert_not_called()
        self.output.send_text.assert_called_once()

    def test_dropped_socket_during_download_does_not_play_or_send_after_recovery(self):
        def download(*args):
            self.output.disconnects += 1
            return b"synthetic"
        self.output.download_audio.side_effect = download
        monitor, commands = Mock(), Mock()
        with patch("board.edge.service.decode_voice", return_value=b"pcm"):
            self.link._deliver_audio(monitor, commands, ("claim","id",1000,"key",10,2000), 0)
        monitor.play_voice_message.assert_not_called()
        commands.mark_audio.assert_called_once_with("claim", "offline")
        self.assertTrue(self.link.outbox.empty())

    def test_background_voice_receipt_reaches_sqlite_on_owner_thread(self):
        self.commands.db.execute("INSERT INTO voice_claims VALUES ('claim',1000,'unknown')")
        self.output.download_audio.return_value = b"synthetic"
        monitor = Mock()
        monitor.play_voice_message.return_value = "played"
        with patch("board.edge.service.decode_voice", return_value=b"pcm"):
            t = threading.Thread(target=self.link._deliver_audio, args=(
                monitor, self.commands, ("claim","id",1000,"key",10,2000), 0))
            t.start()
            t.join(2)
            self.assertFalse(t.is_alive())
        self.poll()
        self.assertEqual(self.commands.db.execute("SELECT status FROM voice_claims").fetchone(), ("played",))

    def test_unavailable_console_does_not_prevent_offline_shutdown(self):
        self.link.security_console = Mock()
        self.link.security_console.disconnect.side_effect = OSError()
        self.output.reconnecting = True
        with patch.object(self.monitor, "close", wraps=self.monitor.close) as close:
            self.poll()
            close.assert_called_once()

    def test_event_bindings_are_bounded_and_expire_with_virtual_time(self):
        with patch("board.edge.service.time.monotonic", return_value=1000) as clock:
            for i in range(400):
                card = AutoNotice("card", str(i), {}, lambda: True, {"code": str(i)})
                self.link.deliver_one(0, 1000, card)
            self.assertLessEqual(len(self.link.event_cards), 128)
            self.assertIn("399", self.link.event_cards)
            clock.return_value = 1901
            self.poll()
            self.assertFalse(self.link.event_cards)

    def test_disconnected_video_cannot_send_on_new_connection(self):
        with TemporaryDirectory() as root:
            path = Path(root)/"fake.mp4"
            path.write_bytes(b"demo")
            def refresh():
                self.output.disconnects += 1
                return True
            artifact = SimpleNamespace(path=path, duration_ms=1000, size_bytes=4)
            self.link.video("oc_test", artifact, still_fresh=refresh)
            self.output.send_video.assert_not_called()

    def test_transport_exhaustion_uses_one_loop_and_keeps_fatal_errors_terminal(self):
        async def exercise():
            attempts = []
            async def reconnect():
                attempts.append(1)
                if len(attempts) < 7:
                    raise TimeoutError()
            waits = []
            async def sleep(delay):
                waits.append(delay)
            await self.link._recover_transport(reconnect, TimeoutError, sleep)
            self.assertEqual(len(waits), 6)
            self.assertTrue(all(1 <= n <= 60 for n in waits))
            self.assertGreater(waits[-1], waits[0])
            async def fatal():
                raise PermissionError()
            with self.assertRaises(PermissionError):
                await self.link._recover_transport(fatal, TimeoutError, sleep)
        asyncio.run(exercise())
    def test_expired_queued_notice_is_accounted_for_even_when_network_is_lost(self):
        events = Mock()
        item = AutoNotice("photo", "event", b"synthetic", lambda: True,
                          {"channel":"feishu_photo", "_events":events})
        self.assertTrue(self.link.notice(item))
        self.output.reconnecting = True
        self.poll()
        self.assertTrue(self.link.outbox.empty())
        events.mark_delivery.assert_called_once()
        self.assertEqual(events.mark_delivery.call_args.args[2], "skipped")

    def test_reconnect_during_failed_patch_cannot_create_fallback_menu(self):
        self.link.status_message_id = "om_old"
        def drop(*args):
            self.output.disconnects += 1
            return Receipt("failed")
        self.output.update_card.side_effect = drop
        self.link.send(Menu("test", ("状态",), 0, version="edge-v3", patch=True))
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.output.update_card.assert_called_once()
        self.output.send_card.assert_not_called()

    def test_busy_command_store_disarms_without_replaying_then_accepts_fresh_status(self):
        import sqlite3
        self.link.receive(message("设防", 1000))
        self.poll()
        self.link.receive(message("全部停止", 1110))
        with patch.object(self.commands, "take", side_effect=sqlite3.OperationalError("locked")):
            self.poll(1150)
        self.assertIsNone(self.monitor.watch)
        self.assertTrue(self.link.connected())
        self.link.receive(message("状态", 1200))
        self.poll(1300)
        self.assertFalse(self.link.outbox.empty())

    def test_pending_cleanup_retries_are_bounded_and_fault_remains_latched(self):
        owner = Mock()
        owner.__exit__ = Mock(side_effect=[OSError(), None])
        self.monitor.owner = owner
        self.monitor.cam = object()
        self.output.reconnecting = True
        with patch("board.edge.service.time.monotonic", return_value=100.) as clock:
            self.poll()
            self.assertTrue(self.monitor.fault)
            for _ in range(50):
                self.monitor.step(lambda: 1100)
            self.assertEqual(owner.__exit__.call_count, 1)
            clock.return_value += 5
            self.monitor.step(lambda: 6100)
            self.assertEqual(owner.__exit__.call_count, 2)
            self.assertIsNone(self.monitor.owner)
            self.assertFalse(self.monitor._close_cleanup_pending)
            self.assertTrue(self.monitor.fault)

    def test_permanent_release_failure_does_not_spin(self):
        owner = Mock()
        owner.__exit__ = Mock(side_effect=OSError())
        self.monitor.owner = owner
        self.monitor.cam = object()
        with patch("board.edge.service.time.monotonic", return_value=100.) as clock:
            self.monitor.close()
            for i in range(1, 100):
                clock.return_value += 60
                self.monitor.step(lambda: 1000+i*60000)
            self.assertEqual(owner.__exit__.call_count, 3)
            self.assertTrue(self.monitor.fault)
            self.assertIs(self.monitor.owner, owner)
            self.assertTrue(self.monitor._close_cleanup_pending)

    def test_resource_aggregates_are_rate_limited_bounded_and_optional(self):
        clock = Mock(return_value=0.)
        m = Metrics(clock=clock)
        with TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc/"self/fd").mkdir(parents=True)
            (proc/"self/fd/42").touch()
            (proc/"self/status").write_text("Name: secret\nVmRSS: 234 kB\nThreads: 7\n")
            (proc/"meminfo").write_text("MemAvailable: 999 kB\n")
            (proc/"ax_proc").mkdir()
            (proc/"ax_proc/mem_cmm_info").write_text("remain=456KB")
            m.sample_resources(proc)
            for _ in range(100):
                m.sample_resources(proc)
            clock.return_value += 61
            (proc/"self/status").write_text("VmRSS: 123 kB\nThreads: malformed\n")
            (proc/"meminfo").unlink()
            m.sample_resources(proc)
            report = m.snapshot()["resources"]
            self.assertEqual(report["rss_kib"], dict(first=234,last=123,min=123,max=234,count=2))
            self.assertEqual(report["threads"]["count"], 1)
            self.assertEqual(report["available_kib"]["min"], 999)
            self.assertEqual(report["available_kib"]["count"], 1)
            self.assertEqual(report["fds"]["last"], 1)
            self.assertEqual(report["cmm_free_kib"]["min"], 456)
            self.assertNotIn("secret", str(report))

    def test_virtual_day_of_outages_does_not_rearm_or_accumulate_callbacks(self):
        metrics = Metrics()
        self.link.metrics = metrics
        before = threading.active_count()
        with patch("board.edge.service.time.monotonic", return_value=1000.) as clock:
            for cycle in range(1440):
                self.link.receive(message("设防", 1000+cycle*60000))
                self.link.send("stale")
                self.link._disconnected()
                self.poll(1100+cycle*60000)
                clock.return_value += 20
                self.link._reconnected(21000+cycle*60000)
                self.poll(22000+cycle*60000)
                clock.return_value += 40
        self.assertIsNone(self.monitor.watch)
        self.assertTrue(self.link.outbox.empty() and self.link.inbox.empty())
        self.assertEqual(threading.active_count(), before)
        snap = metrics.snapshot()
        self.assertEqual(snap["counters"]["feishu_recoveries"], 1440)
        self.assertEqual(snap["timers"]["feishu_outage"]["max_ms"], 20000)

    def test_store_failure_invalidates_queued_arm_and_old_card(self):
        import sqlite3
        self.link.sent_menu = SimpleNamespace(generation=0)
        self.link.receive(message("全部停止", 1000))
        self.link.receive(message("设防", 1001))
        with patch.object(self.commands, "take", side_effect=sqlite3.OperationalError()):
            self.poll(1200)
        self.poll(1300)
        self.assertIsNone(self.monitor.watch)
        self.assertIsNone(self.link.sent_menu)

    def test_disconnect_while_claiming_control_does_not_execute_it(self):
        self.link.receive(message("设防", 1000))
        def change_generation(*args, **kwargs):
            self.output.disconnects += 1
            return "设防"
        with patch.object(self.commands, "take", side_effect=change_generation):
            self.poll()
        self.assertIsNone(self.monitor.watch)

    def test_transient_thread_exhaustion_does_not_wedge_agent_or_audio(self):
        self.link.agent = Mock()
        self.link.receive(message("帮我看看工作室", 1000))
        with patch("threading.Thread.start", side_effect=RuntimeError("cannot start")):
            self.poll()
            self.assertFalse(self.link._agent_busy)
            self.link.receive(message("状态", 1001))
            with patch.object(self.commands, "take_audio", return_value=("fixture",)):
                self.poll()
        self.assertFalse(self.link._audio_busy)
        self.assertTrue(self.link.connected())

    def test_status_write_failure_does_not_take_down_the_control_loop(self):
        from board.edge.main import report_link
        metrics = Metrics()
        self.link.reason = "online"
        with patch.object(Path, "write_text", side_effect=OSError("full")):
            report_link(self.link, 300, metrics)
        self.assertEqual(metrics.snapshot()["counters"]["link_status_write_failed"], 1)

    def test_round_and_event_identity_history_has_constant_space(self):
        from board.edge.auto_events import AutoEvents
        events = AutoEvents("test")
        rounds = set()
        ids = set()
        for _ in range(5000):
            rounds.add(events.start_round())
            ids.add(events._new_event_id())
        self.assertEqual(len(rounds), 5000)
        self.assertEqual(len(ids), 5000)
        self.assertFalse(any(isinstance(v, (dict, set, list)) and len(v)>128
                             for v in vars(events).values()))

    def test_stale_agent_result_is_rejected_even_before_next_poll(self):
        self.link.agent_results.put_nowait((0, object()))
        self.output.disconnects = 1
        monitor = Mock()
        self.link._drain_agent(monitor, 1200, self.commands)
        monitor.run_agent_action.assert_not_called()

    def test_privacy_during_release_retry_never_reopens_or_clears_latch(self):
        owner = Mock()
        owner.__exit__ = Mock(side_effect=[OSError(), None])
        self.monitor.owner = owner
        self.monitor.cam = object()
        with patch("board.edge.service.time.monotonic", return_value=100.) as clock:
            self.monitor.close(web_reason="privacy")
            clock.return_value += 5
            self.monitor.step(lambda: 6000)
        self.assertTrue(self.monitor.private)
        self.assertTrue(self.monitor.fault)
        self.assertIsNone(self.monitor.owner)
        self.assertIsNone(self.monitor.watch)

    def test_first_disconnect_during_overflow_is_not_replayed_when_socket_returns(self):
        self.link.receive(message("设防", 1000))
        self.poll()
        for i in range(25):
            self.link.receive(message("设防", 1100+i))
        self.link._disconnected()
        self.poll(1200)
        self.assertFalse(self.link.connected())
        self.link._reconnected(1300)
        self.poll(1400)
        self.assertTrue(self.link.connected())
        self.assertIsNone(self.monitor.watch)
        self.assertTrue(self.link.inbox.empty())

    def test_lease_identity_change_prevents_automatic_retry(self):
        self.monitor._lease_identity = Mock()
        self.monitor._lease_identity.valid.return_value = False
        owner = Mock()
        owner.__exit__ = Mock(side_effect=OSError())
        self.monitor.owner = owner
        with patch("board.edge.service.time.monotonic", return_value=100.) as clock:
            self.monitor.close()
            clock.return_value += 60
            self.monitor.step(lambda: 60000)
            self.assertEqual(owner.__exit__.call_count, 1)
            self.assertTrue(self.monitor.fault)

    def test_resource_sample_missing_proc_does_not_create_false_zero(self):
        with TemporaryDirectory() as tmp:
            m = Metrics()
            m.sample_resources(Path(tmp))
            self.assertNotIn("resources", m.snapshot())

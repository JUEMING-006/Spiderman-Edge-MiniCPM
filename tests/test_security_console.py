"""Offline board-side device console tests using only loopback networking."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from board.edge.security_console import DeviceCard, SecurityConsole
from board.edge.security_lan import SecurityLanService
from spiderman.security.lan.agent import LanAgent, enroll_agent


def _report(checked_at_ms):
    return {
        "version": "security-v1",
        "checked_at_ms": checked_at_ms,
        "summary": {
            "normal": False,
            "events": 1,
            "warning": 1,
            "critical": 0,
            "unknown": 1,
        },
        "events": [{
            "version": "security-v1",
            "event_id": "SEC-0123abcd",
            "observed_at_ms": checked_at_ms,
            "source": "host",
            "event_type": "collector_unavailable",
            "status": "unknown",
            "severity": "warning",
            "summary": "电脑状态采集不可用",
            "evidence": {
                "collector": "host",
                "reason": "psutil_unavailable",
            },
            "limitations": [],
        }],
        "limitations": [],
    }


class SecurityConsoleTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data_dir = Path(folder.name) / "security"
        self.service = SecurityLanService(
            self.data_dir, host="127.0.0.1", port=0)
        self.addCleanup(self.service.stop)
        self.cards = []
        self.next_card_index = 0
        self.console = SecurityConsole(
            self.cards.append,
            data_dir=self.data_dir,
            wall_clock=lambda: time.time_ns() // 1_000_000,
            service_factory=lambda: self.service,
        )
        self.addCleanup(self.console.close)

    def take_card(self):
        deadline = time.monotonic() + 3.0
        while len(self.cards) <= self.next_card_index:
            if time.monotonic() >= deadline:
                self.fail("device console did not enqueue a card")
            time.sleep(0.01)
        card = self.cards[self.next_card_index]
        self.next_card_index += 1
        self.assertIsInstance(card, DeviceCard)
        return card

    def deliver(self, generation=7, message_id="om_device"):
        card = self.take_card()
        self.console.mark_delivery(
            card, generation, "accepted", message_id)
        return card

    def wait_for(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("condition was not reached")
            time.sleep(0.01)

    def test_missing_baseline_is_visible_even_without_events(self):
        report = _report(1234)
        report.update(events=[], limitations=["baseline_missing"],
                      summary=dict(normal=True, events=0, warning=0, critical=0, unknown=0))
        row, = self.console._list_view(legacy_devices=[
            dict(device_id="pc-0123abcd", last_report=report)]).rows
        self.assertEqual(row.finding, "unknown")
        self.assertIn("端口基线", row.note)

    def test_pair_check_report_and_remove_flow(self):
        self.console.open()
        first = self.deliver()
        self.assertEqual(first.view.kind, "list")
        self.assertFalse(self.service.running)

        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        self.assertTrue(self.service.running)
        self.assertEqual(pairing.view.kind, "pairing")
        self.assertNotIn(self.console._pairing[0], repr(pairing))

        enrolled = self.service.store.enroll(
            self.console._pairing[0],
            label="工作室电脑",
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip="127.0.0.1",
        )
        self.console.handle("刷新状态", now=2)
        listed = self.deliver()
        self.assertEqual([row.device_id for row in listed.view.rows],
                         [enrolled["device_id"]])

        self.console.handle(
            "立即检查", enrolled["device_id"], now=3)
        pending = self.deliver()
        self.assertEqual(pending.view.kind, "detail")
        self.assertEqual(pending.view.selected.finding, "pending")
        commands = self.service.store.pending_commands(enrolled["device_id"])
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["action"], "security.check")

        checked = int(time.time() * 1000)
        self.service.store.complete_command(
            enrolled["device_id"], commands[0]["command_id"],
            _report(checked),
        )
        self.console.step(checked + 1)
        refreshed = self.deliver()
        self.assertEqual(refreshed.view.selected.finding, "unknown")
        self.assertIn("电脑状态采集不可用",
                      refreshed.view.selected.note)

        self.console.handle(
            "移除电脑", enrolled["device_id"], now=4)
        confirm = self.deliver()
        self.assertEqual(confirm.view.kind, "confirm_remove")
        self.assertIsNotNone(
            self.service.store.authenticate(enrolled["device_token"]))
        self.console.handle(
            "确认移除", enrolled["device_id"], now=5)
        removed = self.deliver()
        self.assertEqual(removed.view.kind, "list")
        self.assertEqual(removed.view.rows, ())
        self.assertIsNone(
            self.service.store.authenticate(enrolled["device_token"]))
        rendered = repr(self.cards)
        self.assertNotIn(enrolled["device_token"], rendered)

    def test_old_binding_is_invalid_after_refresh_or_disconnect(self):
        self.console.open()
        self.deliver(generation=3, message_id="om_old")
        old = self.console.binding_for_generation(3)
        self.assertIsNotNone(old)
        self.assertIsNone(self.console.binding_for_generation(4))

        self.console.handle("刷新状态", now=1)
        self.assertIsNone(self.console.binding_for_generation(3))
        self.deliver(generation=3, message_id="om_new")
        new = self.console.binding_for_generation(3)
        self.assertEqual(new.revision, old.revision + 1)
        self.assertNotEqual(new.code, old.code)

        self.console.disconnect()
        self.assertIsNone(self.console.binding_for_generation(3))

    def test_failed_delivery_cancels_displayed_pairing_code(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.take_card()
        code = self.console._pairing[0]
        self.console.mark_delivery(pairing, 7, "failed")
        def unusable():
            try:
                self.service.store.enroll(
                    code,
                    label="late",
                    agent_version="lan-agent-v1",
                    capabilities=["security.check"],
                    remote_ip="127.0.0.1",
                )
            except ValueError:
                return True
            return False
        self.wait_for(unusable)

    def test_disconnect_retries_pairing_revocation_without_a_new_card(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        code = self.console._pairing[0]
        original = self.service.cancel_pairing
        calls = []

        def flaky_cancel(value):
            calls.append(value)
            if len(calls) == 1:
                raise RuntimeError("temporary store failure")
            return original(value)

        self.service.cancel_pairing = flaky_cancel
        self.addCleanup(setattr, self.service, "cancel_pairing", original)
        self.console.disconnect()
        self.wait_for(lambda: len(calls) >= 2)
        with self.assertRaises(ValueError):
            self.service.store.enroll(
                code,
                label="late",
                agent_version="lan-agent-v1",
                capabilities=["security.check"],
                remote_ip="127.0.0.1",
            )

    def enroll_reporting_pc(self):
        store = self.service.store
        store.enroll(store.create_pairing()["code"], label="测试电脑",
                     agent_version="lan-agent-v1", capabilities=["security.check"],
                     remote_ip="127.0.0.1")

    def test_disconnect_drops_queued_jobs_before_reconnecting(self):
        self.enroll_reporting_pc()
        started = threading.Event()
        release = threading.Event()
        original = self.console._ensure_service
        calls = []

        def blocked_service():
            calls.append(1)
            started.set()
            self.assertTrue(release.wait(3.0))
            return original()

        self.console._ensure_service = blocked_service
        self.console.open()
        self.assertTrue(started.wait(3.0))
        self.console.handle("刷新状态", now=1)
        self.console.disconnect()
        self.console.connect_generation(99)
        release.set()
        self.console._jobs.join()
        time.sleep(0.05)
        self.assertEqual(self.cards, [])
        self.assertEqual(len(calls), 1)

    def test_disconnect_during_check_creation_cancels_undelivered_command(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        enrolled = self.service.store.enroll(
            self.console._pairing[0],
            label="工作室电脑",
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip="127.0.0.1",
        )
        self.console.handle("刷新状态", now=2)
        self.deliver()
        original = self.service.store.create_command

        def create_then_disconnect(device_id, action, **kwargs):
            command = original(device_id, action, **kwargs)
            self.console.disconnect()
            return command

        self.service.store.create_command = create_then_disconnect
        self.addCleanup(
            setattr, self.service.store, "create_command", original)
        card_count = len(self.cards)
        self.console.handle(
            "立即检查", enrolled["device_id"], now=3)
        self.wait_for(
            lambda: self.service.store.pending_commands(
                enrolled["device_id"]) == [])
        self.assertEqual(len(self.cards), card_count)

    def test_disconnect_before_check_card_is_queued_cancels_command(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        enrolled = self.service.store.enroll(
            self.console._pairing[0],
            label="工作室电脑",
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip="127.0.0.1",
        )
        self.console.handle("刷新状态", now=2)
        self.deliver()
        original = self.console._detail_view

        def detail_then_disconnect(device_id):
            view = original(device_id)
            self.console.disconnect()
            return view

        self.console._detail_view = detail_then_disconnect
        self.addCleanup(setattr, self.console, "_detail_view", original)
        card_count = len(self.cards)
        self.console.handle(
            "立即检查", enrolled["device_id"], now=3)
        self.wait_for(
            lambda: self.service.store.pending_commands(
                enrolled["device_id"]) == [])
        self.assertEqual(len(self.cards), card_count)

    def test_failed_check_card_cancels_command_before_agent_claim(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        enrolled = self.service.store.enroll(
            self.console._pairing[0],
            label="工作室电脑",
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip="127.0.0.1",
        )
        self.console.handle("刷新状态", now=2)
        self.deliver()
        self.console.handle(
            "立即检查", enrolled["device_id"], now=3)
        card = self.take_card()
        self.console.mark_delivery(card, 7, "failed")
        self.wait_for(
            lambda: self.service.store.pending_commands(
                enrolled["device_id"]) == [])

    def test_replacing_an_undelivered_check_card_cancels_command(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        enrolled = self.service.store.enroll(
            self.console._pairing[0],
            label="工作室电脑",
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip="127.0.0.1",
        )
        self.console.handle("刷新状态", now=2)
        self.deliver()
        self.console.handle(
            "立即检查", enrolled["device_id"], now=3)
        self.take_card()
        self.console.open()
        self.wait_for(
            lambda: self.service.store.pending_commands(
                enrolled["device_id"]) == [])

    def test_close_stops_service_after_a_blocked_refresh_returns(self):
        self.enroll_reporting_pc()
        started = threading.Event()
        release = threading.Event()

        class BlockingService:
            running = True

            def __init__(self):
                self.stop_calls = 0

            def refresh_binding(self):
                started.set()
                release.wait(3.0)
                return True

            def stop(self):
                self.stop_calls += 1
                self.running = False

        service = BlockingService()
        service.store = self.service.store
        self.console._service = service
        self.console.open()
        self.assertTrue(started.wait(3.0))
        closer = threading.Thread(target=self.console.close, daemon=True)
        closer.start()
        self.wait_for(lambda: self.console._closed)
        release.set()
        closer.join(3.0)
        self.assertFalse(closer.is_alive())
        self.assertFalse(service.running)
        self.assertGreaterEqual(service.stop_calls, 1)

    def test_returning_from_pairing_revokes_unused_code(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        old_code = self.console._pairing[0]
        self.console.handle("返回列表", now=2)
        self.deliver()
        with self.assertRaises(ValueError):
            self.service.store.enroll(
                old_code,
                label="late",
                agent_version="lan-agent-v1",
                capabilities=["security.check"],
                remote_ip="127.0.0.1",
            )

    def test_real_outbound_agent_drives_card_through_loopback_http(self):
        self.console.open()
        self.deliver()
        self.console.handle("添加电脑", now=1)
        pairing = self.deliver()
        state = self.data_dir / "pc-agent.json"
        enrolled = enroll_agent(
            self.service.base_url,
            self.console._pairing[0],
            "工作室电脑",
            state,
        )
        checked = [int(time.time() * 1000)]
        agent = LanAgent(
            state,
            self.data_dir / "pc-baseline.json",
            runner=lambda _baseline, _save: _report(checked[0]),
            check_interval_ms=60_000,
        )
        self.assertEqual(agent.run_once()["status"], "reported")
        self.console.handle("刷新状态", now=2)
        listed = self.deliver()
        self.assertEqual(listed.view.rows[0].device_id,
                         enrolled["device_id"])

        self.console.handle(
            "立即检查", enrolled["device_id"], now=3)
        self.deliver()
        checked[0] += 1
        self.assertEqual(
            agent.run_once()["status"], "command_reported")
        self.console.step(checked[0] + 1)
        result = self.deliver()
        self.assertEqual(result.view.selected.finding, "unknown")


if __name__ == "__main__":
    unittest.main()

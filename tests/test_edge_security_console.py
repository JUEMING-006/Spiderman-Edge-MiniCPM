"""Feishu device card integration without a camera, SDK account or model."""
import json
from queue import Empty
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from board.edge.security_console import DeviceCard, SecurityConsole
from board.edge.security_lan import SecurityLanService
from board.edge.service import Commands, Link, Monitor
from spiderman.notifications.feishu_output import Receipt


def message(text, at=1000):
    return {
        "schema": "2.0",
        "header": {
            "app_id": "cli_example",
            "tenant_key": "test",
            "event_id": "device-text-" + str(at),
            "event_type": "im.message.receive_v1",
            "create_time": at,
        },
        "event": {
            "sender": {
                "sender_type": "user",
                "tenant_key": "test",
                "sender_id": {"open_id": "ou_test"},
            },
            "message": {
                "message_type": "text",
                "message_id": "fixture-" + str(at),
                "chat_id": "oc_test",
                "chat_type": "p2p",
                "create_time": at,
                "content": json.dumps({"text": text}),
            },
        },
    }


def click(value, *, at=1100, event_id="device-click"):
    return {
        "schema": "2.0",
        "header": {
            "app_id": "cli_example",
            "tenant_key": "test",
            "event_id": event_id,
            "event_type": "card.action.trigger",
            "create_time": at,
        },
        "event": {
            "operator": {
                "tenant_key": "test",
                "open_id": "ou_test",
            },
            "context": {
                "open_chat_id": "oc_test",
                "open_message_id": "om_device",
            },
            "action": {"tag": "button", "value": value},
        },
    }


class EdgeSecurityConsoleTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.service = SecurityLanService(
            folder.name, host="127.0.0.1", port=0)
        self.addCleanup(self.service.stop)
        config = {
            "open_id": "ou_test",
            "chat_id": "oc_test",
            "tenant_key": "test",
            "app_id": "cli_example",
            "max_event_age_ms": 60000,
        }
        self.commands = Commands(config, ":memory:", 900)
        self.addCleanup(self.commands.db.close)
        self.link = Link("oc_test")
        self.console = SecurityConsole(
            self.link.send,
            data_dir=folder.name,
            wall_clock=lambda: 1100,
            service_factory=lambda: self.service,
        )
        self.addCleanup(self.console.close)
        self.link.security_console = self.console
        self.read = Mock()
        self.sent = []
        self.monitor = Monitor(
            "test",
            lambda: None,
            self.read,
            self.sent.append,
            security_console=self.console,
        )
        self.monitor.menu = self.link.send
        self.addCleanup(self.monitor.close)
        self.link.output = Mock(disconnects=0, reconnected_at=0)
        self.link.output.is_connected.return_value = True
        self.link.output.send_card.return_value = Receipt(
            "accepted", "om_device")
        self.link.output.update_card.return_value = Receipt(
            "accepted", "om_device")
        self.link.output.send_text.return_value = Receipt(
            "accepted", "om_text")

    def deliver(self):
        deadline = time.monotonic() + 3.0
        while True:
            try:
                generation, start, item = self.link.outbox.get_nowait()
                break
            except Empty:
                if time.monotonic() >= deadline:
                    self.fail("device console did not queue a card")
                time.sleep(0.01)
        self.assertIsInstance(item, DeviceCard)
        self.link.deliver_one(generation, start, item)
        return item

    def test_status_devices_return_uses_one_message(self):
        from board.edge.service import Menu
        self.link.receive(message("状态"))
        self.link.poll(self.commands, self.monitor, 1100)
        self.link.outbox.get_nowait()
        menu = Menu("状态", ("设备安全",), self.monitor.menu_epoch, "edge-v3")
        self.link.deliver_one(0, time.monotonic(), menu)
        value = self.link.output.send_card.call_args.args[1]["elements"][1]["actions"][0]["value"]
        self.link.receive(click(value))
        self.link.poll(self.commands, self.monitor, 1100)
        page = self.deliver()
        self.assertTrue(page.patch)
        self.assertIsNone(self.link.sent_menu)
        card = self.link.output.update_card.call_args.args[1]
        back = next(b["value"] for e in card["elements"] for b in e.get("actions", ())
                    if b["value"]["command"] == "返回菜单")
        self.link.receive(click(back, at=1200, event_id="back"))
        self.link.poll(self.commands, self.monitor, 1200)
        generation, start, item = self.link.outbox.get(timeout=1)
        self.assertTrue(item.patch)
        self.assertIsNone(self.console.binding_for_generation(0))
        self.assertEqual(self.link.output.send_card.call_count, 1)
        self.read.assert_not_called()

    def test_expiry_only_patches_current_message_and_never_falls_back(self):
        clock = [10]
        self.console._monotonic = lambda: clock[0]
        for status in ("accepted", "failed", "unknown"):
            self.console.open("om_device")
            self.deliver()
            self.link.output.update_card.return_value = Receipt(status, "om_device")
            clock[0] += 900
            self.console.step()
            item = self.deliver()
            self.assertTrue(item.patch)
            self.assertEqual(item.view.kind, "expired")
            mid, body = self.link.output.update_card.call_args.args
            self.assertEqual(mid, "om_device")
            self.assertNotIn("actions", str(body))
            self.assertIsNone(self.console.binding_for_generation(0))
            self.assertIsNone(self.console._pending_delivery)
            self.link.output.send_text.assert_not_called()
            self.link.output.send_card.assert_not_called()
            self.link.output.update_card.return_value = Receipt("accepted", "om_device")

    def test_dismiss_cancels_queued_collapse(self):
        self.console._monotonic = lambda: 10
        self.console.open("om_device")
        self.deliver()
        self.console._monotonic = lambda: 910
        self.console.step()
        self.console.dismiss()
        self.deliver()
        self.link.output.update_card.assert_called_once()

    def test_empty_list_does_not_start_lan_service(self):
        self.console.open("om_device")
        card = self.deliver()
        self.assertEqual(card.view.kind, "list")
        self.assertEqual(card.view.rows, ())
        self.assertFalse(self.service.running)

    def test_center_alias_and_privacy_change_before_queued_click(self):
        self.link.receive(message("设备安全中心"))
        self.link.poll(self.commands, self.monitor, 1100)
        self.assertEqual(self.deliver().view.kind, "list")
        self.assertFalse(self.service.running)
        card = self.link.output.send_card.call_args.args[1]
        value = next(b["value"] for e in card["elements"] for b in e.get("actions", ())
                     if b["value"]["command"] == "添加电脑")
        self.assertEqual(self.link.receive_button(click(value))["type"], "info")
        self.monitor._private_latch = True
        self.link.poll(self.commands, self.monitor, 1100)
        self.assertIsNone(self.console.binding_for_generation(0))
        self.assertIsNone(self.console._pairing)
        self.read.assert_not_called()

    def test_bound_card_opens_pairing_without_camera_or_model(self):
        self.link.receive(message("设备安全"))
        self.link.poll(self.commands, self.monitor, 1100)
        first = self.deliver()
        self.assertEqual(first.view.kind, "list")
        sent_card = self.link.output.send_card.call_args.args[1]
        add = next(
            button
            for group in sent_card["elements"]
            if group.get("tag") == "action"
            for button in group["actions"]
            if button["value"]["command"] == "添加电脑"
        )
        payload = click(add["value"])
        self.assertEqual(self.link.receive_button(payload)["type"], "info")
        self.link.receive(payload)
        self.link.poll(self.commands, self.monitor, 1100)
        pairing = self.deliver()
        self.assertEqual(pairing.view.kind, "pairing")
        self.assertTrue(self.service.running)
        self.assertEqual(self.link.output.update_card.call_count, 1)
        self.read.assert_not_called()
        self.assertIsNone(self.monitor.watch)
        self.assertIsNone(self.monitor.live)
        self.assertEqual(self.sent, [])

    def test_old_card_and_cross_connection_are_rejected(self):
        self.link.receive(message("设备安全"))
        self.link.poll(self.commands, self.monitor, 1100)
        self.deliver()
        card = self.link.output.send_card.call_args.args[1]
        value = next(
            button["value"]
            for group in card["elements"]
            if group.get("tag") == "action"
            for button in group["actions"]
            if button["value"]["command"] == "刷新状态"
        )
        payload = click(value)
        self.link.receive(payload)
        self.link.poll(self.commands, self.monitor, 1100)
        self.deliver()
        old = click(value, at=1200, event_id="old-revision")
        self.assertEqual(
            self.link.receive_button(old)["type"], "warning")
        self.link.output.disconnects += 1
        self.link.output.is_connected.return_value = True
        self.link.poll(self.commands, self.monitor, 1300)
        self.assertEqual(
            self.link.receive_button(payload)["type"], "warning")

    def test_device_safety_is_builtin_and_read_only(self):
        self.assertTrue(Monitor.is_builtin_command("设备安全"))
        self.monitor.command("设备安全", 1000)
        self.read.assert_not_called()
        self.assertEqual(self.monitor.watch, None)
        self.assertEqual(self.monitor.live, None)

    def test_expired_queued_card_never_executes_or_stays_bound(self):
        self.link.receive(message("设备安全"))
        self.link.poll(self.commands, self.monitor, 1100)
        deadline = time.monotonic() + 3.0
        while True:
            try:
                generation, _start, item = self.link.outbox.get_nowait()
                break
            except Empty:
                if time.monotonic() >= deadline:
                    self.fail("device console did not queue a card")
                time.sleep(0.01)
        self.link.deliver_one(generation, time.monotonic() - 31, item)
        self.link.output.send_card.assert_not_called()
        self.assertIsNone(
            self.console.binding_for_generation(generation))


if __name__ == "__main__":
    unittest.main()

"""Offline P7.2 integration through board Feishu dispatch and Windows direct checks.

The test uses the real Link/Commands routing, SecurityConsole worker, and a
temporary WindowsDevices store with a synthetic probe. No network, device,
credential, Feishu account or repository-private data is used.
"""
from pathlib import Path
from queue import Empty
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock

from board.edge.security_console import DeviceCard, SecurityConsole
from board.edge.service import Commands, Link, Monitor
from board.edge.windows_devices import WindowsDevices
from spiderman.notifications.feishu_output import Receipt
from tests.test_edge_security_console import click, message
from tests.test_windows_console import _buttons, _text


NOW_MS = 1_800_000_000_000


class WindowsFeishuP72Tests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.data_dir = Path(self.root) / "security"
        self.now_ms = NOW_MS
        self.probe_calls = []

        self.windows = WindowsDevices(
            self.data_dir / "windows",
            probe=self._probe,
            wall_clock=lambda: self.now_ms / 1000.0,
        )
        pems = Path(self.root) / "pems"
        pems.mkdir()
        server_pem = pems / "server.pem"
        client_pem = pems / "client.pem"
        client_key = pems / "client.key"
        server_pem.write_bytes(
            b"-----BEGIN CERTIFICATE-----\nSERVER\n-----END CERTIFICATE-----\n"
        )
        client_pem.write_bytes(
            b"-----BEGIN CERTIFICATE-----\nCLIENT\n-----END CERTIFICATE-----\n"
        )
        client_key.write_bytes(b"synthetic probe placeholder")
        self.windows_id = self.windows.add(
            "工作室主机", "192.168.10.11", 5986,
            server_pem, client_pem, client_key,
            hostname="Studio-PC",
        )

        config = {
            "open_id": "ou_test",
            "chat_id": "oc_test",
            "tenant_key": "test",
            "app_id": "cli_example",
            "max_event_age_ms": 60000,
        }
        self.commands = Commands(config, ":memory:", self.now_ms - 1000)
        self.addCleanup(self.commands.db.close)

        self.link = Link("oc_test")
        self.console = SecurityConsole(
            self.link.send,
            data_dir=self.data_dir,
            wall_clock=lambda: self.now_ms,
            service_factory=lambda: None,
            windows_devices_factory=lambda: self.windows,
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
            menu=self.link.send,
            online=self.link.connected,
            security_console=self.console,
            wall_clock=lambda: self.now_ms,
        )
        self.addCleanup(self.monitor.close)

        self.sent_cards = []
        self.updated_cards = []
        self.output = Mock(disconnects=0, reconnected_at=0, reconnecting=False)
        self.output.is_connected.return_value = True
        self.output.send_card.side_effect = self._send_card
        self.output.update_card.side_effect = self._update_card
        self.output.send_text.return_value = Receipt("accepted", "om_text")
        self.link.output = self.output

    def _probe(self, host, port, server_cert, client_cert, client_key):
        self.probe_calls.append((
            host, port, threading.current_thread().name,
            server_cert, client_cert, client_key,
        ))
        return {
            "cpu_percent": 23.5,
            "memory_percent": 61.5,
            "disk_percent": 71.0,
            "boot_ms": self.now_ms - 7_200_000,
        }

    def _send_card(self, chat_id, card):
        self.sent_cards.append((chat_id, card))
        return Receipt("accepted", "om_device")

    def _update_card(self, message_id, card):
        self.updated_cards.append((message_id, card))
        return Receipt("accepted", message_id)

    def _poll(self, now=None):
        self.link.poll(
            self.commands, self.monitor,
            self.now_ms if now is None else now,
        )

    def _deliver_card(self):
        deadline = time.monotonic() + 3.0
        while True:
            try:
                generation, start, item = self.link.outbox.get_nowait()
                break
            except Empty:
                if time.monotonic() >= deadline:
                    self.fail("Windows device console did not queue a card")
                time.sleep(0.01)
        self.assertIsInstance(item, DeviceCard)
        self.link.deliver_one(generation, start, item)
        return item

    def _button_value(self, card, command, device_id=None):
        return next(
            button["value"]
            for button in _buttons(card)
            if button["value"]["command"] == command
            and (device_id is None or button["value"]["device"] == device_id)
        )

    def test_bound_chat_open_select_check_and_result_writeback_once(self):
        self.assertTrue(self.link.receive(
            message("设备安全中心", at=self.now_ms - 100)
        ))
        self._poll()
        opened = self._deliver_card()
        self.assertEqual(opened.view.kind, "list")
        self.assertEqual(len(self.sent_cards), 1)
        self.assertEqual(self.sent_cards[0][0], "oc_test")
        list_card = self.sent_cards[0][1]
        list_text = _text(list_card)
        self.assertIn("Studio-PC", list_text)
        self.assertIn("1 台电脑", list_text)
        self.assertNotIn(self.windows_id, list_text)
        self.assertNotIn("直查", list_text)
        self.assertNotIn("更新于", list_text)
        self.assertNotIn("第 1/", list_text)
        self.assertEqual(self.probe_calls, [])

        select_value = self._button_value(
            list_card, "选择设备", self.windows_id
        )
        select_payload = click(
            select_value, at=self.now_ms - 80, event_id="p72-select",
        )
        self.assertEqual(self.link.receive_button(select_payload)["type"], "info")
        self._poll()
        detail = self._deliver_card()
        self.assertEqual(detail.view.kind, "detail")
        self.assertEqual(detail.view.selected.device_id, self.windows_id)
        self.assertEqual(detail.view.selected.label, "Studio-PC")
        self.assertEqual(len(self.updated_cards), 1)
        self.assertEqual(self.updated_cards[0][0], "om_device")
        self.assertEqual(self.probe_calls, [])

        detail_card = self.updated_cards[-1][1]
        check_value = self._button_value(
            detail_card, "立即检查", self.windows_id
        )
        check_payload = click(
            check_value, at=self.now_ms - 60, event_id="p72-check",
        )
        self.assertEqual(self.link.receive_button(check_payload)["type"], "info")
        # A duplicate platform delivery before the main loop drains must not
        # cause a second probe for the same callback event.
        self.assertEqual(self.link.receive_button(check_payload)["type"], "info")
        self._poll()
        self._poll()
        result = self._deliver_card()

        self.assertEqual(result.view.kind, "detail")
        self.assertTrue(result.view.selected.fresh)
        self.assertEqual(result.view.selected.error, "")
        self.assertEqual(len(self.probe_calls), 1)
        host, port, thread_name, server, client, key = self.probe_calls[0]
        self.assertEqual((host, port), ("192.168.10.11", 5986))
        self.assertEqual(thread_name, "edge-security-console")
        self.assertTrue(server.is_file() and client.is_file() and key.is_file())
        self.assertEqual(len(self.sent_cards), 1)
        self.assertEqual(len(self.updated_cards), 2)
        self.assertEqual(self.updated_cards[-1][0], "om_device")

        result_card = self.updated_cards[-1][1]
        result_text = _text(result_card)
        self.assertIn("Studio-PC", result_text)
        self.assertIn("最近检查成功", result_text)
        self.assertIn("电脑读数", result_text)
        self.assertIn("CPU 23.5%", result_text)
        self.assertIn("内存 61.5%", result_text)
        self.assertIn("系统盘 71.0%", result_text)
        self.assertIn("启动 ", result_text)
        self.assertNotIn("启动 未知", result_text)
        self.assertNotIn("心跳", result_text)
        self.assertNotIn(self.windows_id, result_text)
        self.assertNotIn("直查", result_text)
        for private in ("192.168.10.11", "PRIVATE KEY", "CERTIFICATE"):
            self.assertNotIn(private, result_text)

        refresh_value = self._button_value(result_card, "刷新状态")
        refresh_payload = click(
            refresh_value, at=self.now_ms - 40, event_id="p72-refresh",
        )
        self.assertEqual(self.link.receive_button(refresh_payload)["type"], "info")
        self._poll()
        refreshed = self._deliver_card()
        self.assertEqual(refreshed.view.kind, "detail")
        self.assertEqual(refreshed.view.selected, result.view.selected)
        self.assertTrue(refreshed.view.selected.fresh)
        self.assertEqual(len(self.probe_calls), 1)
        self.assertEqual(len(self.sent_cards), 1)
        self.assertEqual(len(self.updated_cards), 3)
        self.assertEqual(self.updated_cards[-1][0], "om_device")
        refreshed_text = _text(self.updated_cards[-1][1])
        for expected in (
            "Studio-PC",
            "最近检查成功",
            "CPU 23.5%",
            "内存 61.5%",
            "系统盘 71.0%",
        ):
            self.assertIn(expected, refreshed_text)

        list_value = self._button_value(self.updated_cards[-1][1], "返回列表")
        list_payload = click(
            list_value, at=self.now_ms - 20, event_id="p72-list",
        )
        self.assertEqual(self.link.receive_button(list_payload)["type"], "info")
        self._poll()
        listed = self._deliver_card()
        self.assertEqual(listed.view.kind, "list")
        listed_row = next(
            row for row in listed.view.rows
            if row.device_id == self.windows_id
        )
        self.assertEqual(listed_row, result.view.selected)
        self.assertTrue(listed_row.fresh)
        self.assertEqual(len(self.probe_calls), 1)
        self.assertEqual(len(self.sent_cards), 1)
        self.assertEqual(len(self.updated_cards), 4)
        self.assertEqual(self.updated_cards[-1][0], "om_device")
        listed_text = _text(self.updated_cards[-1][1])
        self.assertIn("Studio-PC", listed_text)
        self.assertIn("1 台电脑", listed_text)
        self.assertIn("最近检查 ", listed_text)
        self.assertNotIn(self.windows_id, listed_text)
        self.assertNotIn("直查", listed_text)
        self.assertNotIn("更新于", listed_text)
        self.assertNotIn("第 1/", listed_text)
        cached, = self.windows.list_devices()
        self.assertEqual(cached["checked_at_ms"], result.view.selected.last_check_ms)
        self.assertEqual(cached["error"], "")
        self.assertEqual(cached["metrics"]["cpu_percent"], 23.5)
        self.output.send_text.assert_not_called()

        self.assertEqual(
            self.link.receive_button(check_payload)["type"], "warning"
        )
        self._poll()
        self.assertEqual(len(self.probe_calls), 1)
        self.assertEqual(len(self.updated_cards), 4)
        self.output.send_text.assert_not_called()
        self.read.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_stale_and_unauthorized_callbacks_do_not_probe_or_update(self):
        self.assertTrue(self.link.receive(
            message("设备安全", at=self.now_ms - 100)
        ))
        self._poll()
        self._deliver_card()
        list_card = self.sent_cards[0][1]
        old_check_value = self._button_value(
            list_card, "立即检查", self.windows_id
        )

        select_value = self._button_value(
            list_card, "选择设备", self.windows_id
        )
        self.assertEqual(
            self.link.receive_button(click(
                select_value, at=self.now_ms - 90, event_id="p72-select-2",
            ))["type"],
            "info",
        )
        self._poll()
        detail = self._deliver_card()
        self.assertEqual(detail.view.kind, "detail")
        detail_card = self.updated_cards[-1][1]
        current_check_value = self._button_value(
            detail_card, "立即检查", self.windows_id
        )
        self.assertEqual(self.probe_calls, [])
        self.assertEqual(len(self.updated_cards), 1)

        stale_payload = click(
            old_check_value, at=self.now_ms - 80,
            event_id="p72-stale-fast",
        )
        self.assertEqual(
            self.link.receive_button(stale_payload)["type"], "warning"
        )
        self.assertTrue(self.link.inbox.empty())

        # Even if a stale callback reaches the inbox without the toast check,
        # Commands.take must still reject it before SecurityConsole.handle.
        self.assertTrue(self.link.receive(click(
            old_check_value, at=self.now_ms - 70,
            event_id="p72-stale-full",
        )))
        self._poll()
        self.assertTrue(self.link.inbox.empty())
        self.assertEqual(self.probe_calls, [])
        self.assertEqual(len(self.updated_cards), 1)
        binding = self.console.binding_for_generation(0)
        self.assertIsNotNone(binding)
        self.assertEqual(binding.revision, 2)

        unauthorized = click(
            current_check_value, at=self.now_ms - 60,
            event_id="p72-unauthorized",
        )
        unauthorized["event"]["operator"]["open_id"] = "ou_other"
        self.link.receive_button(unauthorized)
        self._poll()
        self.assertEqual(self.probe_calls, [])
        self.assertEqual(len(self.updated_cards), 1)
        self.assertTrue(self.link.outbox.empty())
        self.assertTrue(self.link.inbox.empty())
        binding = self.console.binding_for_generation(0)
        self.assertIsNotNone(binding)
        self.assertEqual(binding.revision, 2)
        self.assertEqual(self.sent, [])
        self.read.assert_not_called()


if __name__ == "__main__":
    unittest.main()

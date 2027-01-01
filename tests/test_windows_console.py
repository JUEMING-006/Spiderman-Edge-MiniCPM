"""Offline P7.0 direct-Windows device console tests.

No real Windows host, certificate authority, LAN peer or model is used.
WindowsDevices runs against a synthetic probe and temporary dummy PEM files.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock

from board.edge.security_console import CARD_TTL_SECONDS, DeviceCard, SecurityConsole
from board.edge.security_lan import SecurityLanService
from board.edge.windows_devices import WindowsDevices
from board.edge.windows_probe import ProbeError
from spiderman.notifications.device_card import (
    DEVICE_VERSION,
    DeviceRow,
    DeviceView,
    device_allowed_actions,
    device_card,
    private_device_control,
)
from spiderman.notifications.feishu_scope import Scope


ERROR_TEXT = {
    "denied": "权限不足或未获授权",
    "identity": "身份或证书校验失败",
    "unreachable": "无法连接电脑，结果未知",
    "invalid": "返回数据无效，结果未知",
}


def _buttons(card):
    return [
        button
        for element in card["elements"]
        if element.get("tag") == "action"
        for button in element["actions"]
    ]


def _text(card):
    return "\n".join(
        node["content"]
        for node in _walk(card)
        if node.get("tag") in ("plain_text", "lark_md")
    )


def _walk(value):
    if isinstance(value, dict):
        if value.get("tag") in ("plain_text", "lark_md"):
            yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


class WindowsConsoleTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data_dir = self.root / "security-lan"
        self.now_ms = int(time.time() * 1000)
        self.service = SecurityLanService(
            self.data_dir, host="127.0.0.1", port=0)
        self.cards = Queue()
        self.probe_calls = []
        self.probe_error = None
        self.probe_metrics = None
        self.probe_started = threading.Event()
        self.probe_release = threading.Event()
        self.probe_release.set()
        self.windows = WindowsDevices(
            self.data_dir / "windows",
            probe=self._probe,
            wall_clock=lambda: self.now_ms / 1000.0,
        )
        self.console = SecurityConsole(
            self.cards.put,
            data_dir=self.data_dir,
            wall_clock=lambda: self.now_ms,
            service_factory=lambda: self.service,
            windows_devices_factory=lambda: self.windows,
        )
        self.addCleanup(self.service.stop)
        self.addCleanup(self.console.close)
        self.addCleanup(self.probe_release.set)
        self.pem = self.root / "pems"
        self.pem.mkdir()
        self.server_pem = self.pem / "server.pem"
        self.client_pem = self.pem / "client.pem"
        self.client_key = self.pem / "client.key"
        self.server_pem.write_bytes(b"-----BEGIN CERTIFICATE-----\nSERVER\n-----END CERTIFICATE-----\n")
        self.client_pem.write_bytes(b"-----BEGIN CERTIFICATE-----\nCLIENT\n-----END CERTIFICATE-----\n")
        self.client_key.write_bytes(b"synthetic probe placeholder")

    def _probe(self, host, port, server_cert, client_cert, client_key):
        self.probe_calls.append((
            host, port, threading.current_thread().name,
            server_cert, client_cert, client_key,
        ))
        self.probe_started.set()
        if not self.probe_release.wait(3.0):
            raise ProbeError("unreachable")
        if self.probe_error is not None:
            raise ProbeError(self.probe_error)
        if self.probe_metrics is not None:
            return dict(self.probe_metrics)
        return {
            "cpu_percent": 12.5,
            "memory_percent": 50.0,
            "disk_percent": 40.0,
            "boot_ms": self.now_ms - 3_600_000,
        }

    def add_windows(
        self, label="同名电脑", host="192.168.10.11", port=5986,
        *, hostname=None,
    ):
        return self.windows.add(
            label, host, port,
            self.server_pem, self.client_pem, self.client_key,
            hostname=hostname,
        )

    def add_legacy(self, label="同名电脑"):
        self.service.start()
        grant = self.service.create_pairing()
        return self.service.store.enroll(
            grant["code"],
            label=label,
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip="127.0.0.1",
        )["device_id"]

    def take(self, generation=1, message_id="om_device"):
        try:
            card = self.cards.get(timeout=3.0)
        except Empty:
            self.fail("device console did not queue a card")
        self.assertIsInstance(card, DeviceCard)
        self.console.mark_delivery(card, generation, "accepted", message_id)
        return card

    def open_list(self):
        self.console.open("om_device")
        card = self.take()
        self.assertEqual(card.view.kind, "list")
        return card

    def check(self, device_id):
        self.console.handle("立即检查", device_id, now=self.now_ms)
        return self.take()

    def test_usb_only_list_and_actions_do_not_open_legacy_sockets(self):
        uid = self.add_windows()
        self.service.start = Mock(wraps=self.service.start)
        self.open_list()
        for action, target in (("选择设备", uid), ("刷新状态", ""),
                               ("立即检查", uid), ("返回列表", "")):
            self.console.handle(action, target)
            self.take()
        self.assertEqual(len(self.probe_calls), 1)
        self.service.start.assert_not_called()
        self.assertFalse(self.service.running)
        self.console.handle("添加电脑")
        self.assertEqual(self.take().view.kind, "pairing")
        self.assertTrue(self.service.running)

    def test_broken_reporting_store_does_not_block_direct_device(self):
        uid = self.add_windows()
        self.service.store.list_devices = Mock(side_effect=OSError("fixture"))
        self.assertEqual(self.open_list().view.rows[0].device_id, uid)
        self.assertTrue(self.check(uid).view.selected.fresh)
        self.assertFalse(self.service.running)

    def test_empty_list_does_not_start_legacy_service(self):
        self.service.start = Mock(wraps=self.service.start)
        card = self.open_list()
        self.assertEqual(card.view.rows, ())
        self.service.start.assert_not_called()
        self.assertFalse(self.service.running)

    def test_direct_store_read_error_does_not_start_legacy_service(self):
        self.service.start = Mock(wraps=self.service.start)
        self.windows.list_devices = Mock(side_effect=OSError("fixture"))
        self.console.open("om_device")
        message = self.cards.get(timeout=3.0)
        self.assertIsInstance(message, str)
        self.assertIn("设备状态读取失败", message)
        self.service.start.assert_not_called()
        self.assertFalse(self.service.running)

    def test_registered_legacy_device_still_starts_in_mixed_mode(self):
        legacy_id = self.add_legacy("已登记电脑")
        self.service.stop()
        self.windows.list_devices = Mock(side_effect=OSError("fixture"))
        card = self.open_list()
        self.assertEqual(
            [row.device_id for row in card.view.rows], [legacy_id])
        self.assertEqual(card.view.rows[0].label, "已登记电脑")
        self.assertTrue(self.service.running)

    def test_windows_check_reads_direct_store_once(self):
        uid = self.add_windows("单次读取")
        self.open_list()
        self.windows.list_devices = Mock(wraps=self.windows.list_devices)
        card = self.check(uid)
        self.assertTrue(card.view.selected.fresh)
        self.assertEqual(self.windows.list_devices.call_count, 1)

    def test_reopening_center_discards_delayed_check_patch(self):
        uid = self.add_windows()
        self.open_list()
        self.probe_release.clear()
        self.console.handle("立即检查", uid)
        self.assertTrue(self.probe_started.wait(3))
        self.console.open("om_reopened")
        self.probe_release.set()
        card = self.take(message_id="om_reopened")
        self.assertEqual((card.message_id, card.view.kind), ("om_reopened", "list"))
        self.assertTrue(self.cards.empty())
        self.assertEqual(len(self.probe_calls), 1)

    def test_list_coexists_with_legacy_and_cache_never_probes(self):
        legacy_id = self.add_legacy("同名电脑")
        win_id = self.add_windows("同名电脑", hostname="Office-PC")
        card = self.open_list()
        rows = {row.device_id: row for row in card.view.rows}
        self.assertEqual(set(rows), {legacy_id, win_id})
        self.assertTrue(rows[win_id].direct)
        self.assertEqual(rows[win_id].status, "direct")
        self.assertEqual(rows[win_id].last_heartbeat_ms, 0)
        self.assertFalse(rows[win_id].alerts)
        self.assertEqual(rows[win_id].explanation, "")
        self.assertEqual(self.probe_calls, [])

        rendered = device_card(card.view, code="fixture", revision=1)
        rendered_text = _text(rendered)
        self.assertIn("2 台电脑", rendered_text)
        self.assertIn("同名电脑", rendered_text)
        self.assertIn("Office-PC", rendered_text)
        for forbidden in (
            legacy_id, win_id, "#" + legacy_id[-4:], "#" + win_id[-4:],
            "直查", "在线 1 台", "离线 1 台",
        ):
            self.assertNotIn(forbidden, rendered_text)
        self.assertIn(
            legacy_id,
            [button["value"]["device"] for button in _buttons(rendered)],
        )
        self.assertIn(
            win_id,
            [button["value"]["device"] for button in _buttons(rendered)],
        )

        self.console.handle("选择设备", win_id, now=self.now_ms)
        detail = self.take()
        self.assertEqual(detail.view.kind, "detail")
        row = detail.view.selected
        self.assertEqual(row.device_id, win_id)
        self.assertTrue(row.direct)
        self.assertEqual(row.last_heartbeat_ms, 0)
        self.assertFalse(row.alerts)
        self.assertEqual(row.explanation, "")
        self.assertEqual(self.probe_calls, [])
        detail_card = device_card(detail.view, code="fixture", revision=2)
        detail_text = _text(detail_card)
        self.assertEqual(
            detail_card["header"]["title"]["content"], "Office-PC"
        )
        self.assertIn("尚未检查", detail_text)
        self.assertNotIn("直查", detail_text)
        self.assertNotIn(win_id, detail_text)
        self.assertNotIn("心跳", detail_text)
        self.assertNotIn("只向绑定私聊展示摘要", detail_text)
        for forbidden in ("智能分析", "查看分析", "开启提醒", "关闭提醒"):
            self.assertNotIn(forbidden, detail_text)
        self.assertEqual(
            device_allowed_actions(detail.view),
            {
                ("立即检查", win_id),
                ("刷新状态", ""),
                ("返回列表", ""),
                ("移除电脑", win_id),
            },
        )

        self.console.handle("刷新状态", now=self.now_ms)
        refreshed = self.take()
        self.assertEqual(refreshed.view.kind, "detail")
        self.assertEqual(self.probe_calls, [])
        self.assertEqual(self.console._alert_rules, {})

    def test_worker_runs_probe_synchronously_and_sends_one_final_detail(self):
        win_id = self.add_windows("工作室主机", hostname="Work-PC")
        self.open_list()
        self.probe_release.clear()
        self.probe_started.clear()
        self.console.handle("立即检查", win_id, now=self.now_ms)
        self.assertTrue(self.probe_started.wait(3.0))
        self.assertTrue(self.cards.empty(), "pending card must not be sent")
        self.assertEqual(self.windows.list_devices()[0]["checked_at_ms"], 0)
        host, port, thread_name, server, client, key = self.probe_calls[0]
        self.assertEqual((host, port), ("192.168.10.11", 5986))
        self.assertEqual(thread_name, "edge-security-console")
        self.assertNotEqual(thread_name, threading.current_thread().name)
        self.assertTrue(server.is_file() and client.is_file() and key.is_file())

        self.now_ms += 1000
        self.probe_release.set()
        card = self.take()
        self.assertTrue(card.patch)
        self.assertEqual(card.message_id, "om_device")
        self.assertEqual(card.view.kind, "detail")
        self.assertTrue(self.cards.empty())
        row = card.view.selected
        self.assertEqual(row.error, "")
        self.assertEqual(row.last_check_ms, self.now_ms)
        self.assertTrue(row.fresh)
        rendered = device_card(card.view, code="fixture", revision=2)
        text = _text(rendered)
        self.assertIn("Work-PC", text)
        self.assertNotIn(win_id, text)
        self.assertNotIn("直查", text)
        self.assertIn("CPU 12.5%", text)
        self.assertIn("内存 50.0%", text)
        self.assertIn("系统盘 40.0%", text)
        self.assertIn("启动 ", text)
        self.assertNotIn("启动 未知", text)
        self.assertNotIn("心跳", text)
        self.assertIn(("立即检查", win_id), device_allowed_actions(card.view))
        self.assertEqual(len(self.probe_calls), 1)
        self.assertEqual(self.service.store.list_devices(), [])
        self.assertNotIn(win_id, self.console._details)

    def test_failures_keep_last_success_and_remain_retryable(self):
        win_id = self.add_windows("失败重试")
        self.open_list()
        first = self.check(win_id)
        first_checked = first.view.selected.last_check_ms
        first_metrics = self.windows.list_devices()[0]["metrics"]
        self.assertEqual(first.view.selected.error, "")
        for code, label in ERROR_TEXT.items():
            with self.subTest(code=code):
                self.now_ms += 1000
                self.probe_error = code
                card = self.check(win_id)
                row = card.view.selected
                self.assertEqual(row.error, code)
                self.assertEqual(row.last_check_ms, first_checked)
                self.assertFalse(row.fresh)
                self.assertEqual(row.finding, "unknown")
                self.assertEqual(
                    self.windows.list_devices()[0]["attempt_at_ms"],
                    self.now_ms,
                )
                self.assertEqual(self.windows.list_devices()[0]["metrics"],
                                 first_metrics)
                rendered = device_card(card.view, code="fixture", revision=3)
                text = _text(rendered)
                self.assertIn(label, text)
                self.assertIn("上次成功", text)
                self.assertIn("可点「检查」重试", text)
                self.assertIn("CPU 12.5%", text)
                self.assertIn(("立即检查", win_id),
                              device_allowed_actions(card.view))
                for forbidden in ("智能分析", "开启提醒", "关闭提醒"):
                    self.assertNotIn(forbidden, text)
        self.now_ms += 1000
        self.probe_error = None
        recovered = self.check(win_id)
        self.assertEqual(recovered.view.selected.error, "")
        self.assertEqual(recovered.view.selected.last_check_ms, self.now_ms)
        self.assertTrue(recovered.view.selected.fresh)
        self.assertEqual(recovered.view.selected.finding, "clean")

    def test_unexpected_check_exception_never_shows_cached_data_as_fresh(self):
        win_id = self.add_windows("异常保护")
        self.open_list()
        first = self.check(win_id)
        first_checked = first.view.selected.last_check_ms
        original = self.windows.check
        self.windows.check = Mock(side_effect=RuntimeError("boom"))
        self.addCleanup(setattr, self.windows, "check", original)
        self.now_ms += 1000
        card = self.check(win_id)
        row = card.view.selected
        self.assertEqual(row.error, "invalid")
        self.assertFalse(row.fresh)
        self.assertEqual(row.last_check_ms, first_checked)
        self.assertEqual(
            self.console._windows_errors[win_id][1], self.now_ms)
        text = _text(device_card(card.view, code="fixture", revision=4))
        self.assertIn("检查失败：返回数据无效，结果未知", text)
        self.assertIn("上次成功", text)
        self.assertIn("CPU 12.5%", text)
        self.assertNotIn("最近检查成功", text)
        self.assertIn(("立即检查", win_id),
                      device_allowed_actions(card.view))

    def test_missing_boot_or_metric_is_partial_not_clean(self):
        win_id = self.add_windows("部分缺失")
        self.open_list()
        self.probe_metrics = {
            "cpu_percent": 10.0,
            "memory_percent": None,
            "disk_percent": 30.0,
            "boot_ms": None,
        }
        card = self.check(win_id)
        row = card.view.selected
        self.assertEqual(row.finding, "unknown")
        self.assertEqual(row.error, "")
        text = _text(device_card(card.view, code="fixture", revision=5))
        self.assertIn("CPU 10.0%", text)
        self.assertIn("内存 未知", text)
        self.assertIn("系统盘 30.0%", text)
        self.assertIn("启动 未知", text)
        self.assertIn("部分指标未获取", text)
        self.assertIn("待核实", text)
        self.assertIn(("立即检查", win_id),
                      device_allowed_actions(card.view))

        self.probe_metrics = {
            "cpu_percent": None,
            "memory_percent": None,
            "disk_percent": None,
            "boot_ms": None,
        }
        self.now_ms += 1000
        card = self.check(win_id)
        self.assertEqual(card.view.selected.finding, "unknown")
        text = _text(device_card(card.view, code="fixture", revision=6))
        self.assertEqual(card.view.selected.error, "invalid")
        self.assertIn("返回数据无效", text)
        self.assertIn("CPU 10.0%", text)
        self.assertFalse(card.view.selected.fresh)
        self.assertIn(("立即检查", win_id),
                      device_allowed_actions(card.view))

    def test_expired_cache_and_future_skew_are_not_current(self):
        win_id = self.add_windows("过期检查")
        self.open_list()
        first = self.check(win_id)
        checked = first.view.selected.last_check_ms
        self.now_ms = checked + 121_000
        self.console.handle("刷新状态", now=self.now_ms)
        expired = self.take()
        row = expired.view.selected
        self.assertTrue(row.expired)
        self.assertFalse(row.fresh)
        text = _text(device_card(expired.view, code="fixture", revision=7))
        self.assertIn("已过期", text)
        self.assertIn("上次检查", text)
        self.assertEqual(len(self.probe_calls), 1)

        self.now_ms = checked - 10_000
        self.console.handle("刷新状态", now=self.now_ms)
        future = self.take()
        self.assertTrue(future.view.selected.expired)
        self.assertFalse(future.view.selected.fresh)
        self.assertIn("采样时间晚于当前时间",
                      future.view.selected.note)
        future_text = _text(device_card(future.view, code="fixture", revision=8))
        self.assertIn("已过期", future_text)
        self.assertIn("待核实", future_text)
        self.console.handle("返回列表", now=self.now_ms)
        listed = self.take()
        self.assertEqual(listed.view.kind, "list")
        list_text = _text(device_card(listed.view, code="fixture", revision=9))
        self.assertIn("已过期", list_text)

    def test_remove_requires_confirmation_and_explains_pc_side_revocation(self):
        win_id = self.add_windows("待移除电脑", hostname="Remove-PC")
        self.open_list()
        self.console.handle("移除电脑", win_id, now=self.now_ms)
        confirm = self.take()
        self.assertEqual(confirm.view.kind, "confirm_remove")
        self.assertEqual(len(self.windows.list_devices()), 1)
        rendered = device_card(confirm.view, code="fixture", revision=2)
        text = _text(rendered)
        self.assertIn("确认移除", text)
        self.assertIn("Remove-PC", text)
        self.assertIn("电脑端授权需另行撤销", text)
        self.assertNotIn("#" + win_id[-4:], text)
        self.assertNotIn(win_id, text)
        self.assertNotIn("WinRM", text)
        self.assertNotIn("证书", text)
        self.assertNotIn("防火墙", text)
        self.assertNotIn("设备令牌立即失效", text)
        self.assertEqual(
            device_allowed_actions(confirm.view),
            {("确认移除", win_id), ("取消移除", win_id)},
        )
        self.assertEqual(
            [(b["value"]["command"], b["value"]["device"])
             for b in _buttons(rendered)],
            [("确认移除", win_id), ("取消移除", win_id)],
        )

        self.console.handle("取消移除", win_id, now=self.now_ms)
        detail = self.take()
        self.assertEqual(detail.view.kind, "detail")
        self.assertEqual(len(self.windows.list_devices()), 1)

        self.console.handle("移除电脑", win_id, now=self.now_ms)
        self.take()
        self.console.handle("确认移除", win_id, now=self.now_ms)
        removed = self.take()
        self.assertEqual(removed.view.kind, "list")
        self.assertEqual(removed.view.rows, ())
        self.assertEqual(self.windows.list_devices(), [])
        self.assertFalse((self.data_dir / "windows" / win_id).exists())
        binding = self.console.binding_for_generation(1)
        self.assertEqual(binding.revision, removed.revision)
        self.assertFalse(any(uid == win_id for _, uid in binding.allowed_actions))
        self.assertIsNone(self.windows.check(win_id))

    def test_callback_auth_binding_and_expiry_reject_stale_actions(self):
        win_id = self.add_windows("鉴权电脑")
        card = self.open_list()
        binding = self.console.binding_for_generation(1)
        self.assertIsNotNone(binding)
        self.assertIn(("立即检查", win_id), binding.allowed_actions)
        for forbidden in (
            ("智能分析", win_id),
            ("查看分析", win_id),
            ("开启提醒", win_id),
            ("关闭提醒", win_id),
            ("确认移除", win_id),
        ):
            self.assertNotIn(forbidden, binding.allowed_actions)
        value = next(
            button["value"]
            for button in _buttons(device_card(card.view, code=binding.code,
                                               revision=binding.revision))
            if button["value"]["command"] == "立即检查"
        )
        scope = Scope("ou_test", "oc_test", "p2p", "edge", "watch")

        def payload(command="立即检查", device=win_id, code=binding.code,
                    revision=binding.revision, message="om_device"):
            return {
                "schema": "2.0",
                "header": {
                    "event_id": "ev_win_1",
                    "event_type": "card.action.trigger",
                    "app_id": "cli_example",
                    "tenant_key": "test",
                    "create_time": "1000",
                },
                "event": {
                    "operator": {"open_id": "ou_test", "tenant_key": "test"},
                    "context": {
                        "open_chat_id": "oc_test",
                        "open_message_id": message,
                    },
                    "action": {
                        "tag": "button",
                        "value": {
                            "version": DEVICE_VERSION,
                            "code": code,
                            "revision": revision,
                            "command": command,
                            "device": device,
                        },
                    },
                },
            }

        kwargs = dict(
            now_ms=1100, app_id="cli_example", tenant_key="test",
            scope=scope, max_age_ms=60000, message_id="om_device",
            code=binding.code, revision=binding.revision,
            allowed_actions=binding.allowed_actions,
        )
        accepted = private_device_control(payload(), **kwargs)
        self.assertEqual(accepted.command, "立即检查")
        self.assertEqual(accepted.device_id, win_id)
        for bad in (
            payload(command="智能分析"),
            payload(command="开启提醒"),
            payload(revision=binding.revision + 1),
            payload(code="other-code"),
            payload(device="win-ffffffff"),
            payload(message="om_other"),
        ):
            with self.subTest(bad=bad["event"]["action"]["value"]):
                with self.assertRaises(ValueError):
                    private_device_control(bad, **kwargs)
        self.assertTrue(self.console.quick_valid(payload(), 1))
        self.assertFalse(self.console.quick_valid(
            payload(command="智能分析"), 1))
        self.assertFalse(self.console.quick_valid(
            payload(revision=binding.revision + 1), 1))

        clock = [10.0]
        self.console._monotonic = lambda: clock[0]
        self.console.handle("选择设备", win_id, now=self.now_ms)
        detail = self.take()
        self.assertEqual(detail.view.kind, "detail")
        clock[0] += CARD_TTL_SECONDS
        self.console.step()
        expired = self.take()
        self.assertEqual(expired.view.kind, "expired")
        self.assertIsNone(self.console.binding_for_generation(1))
        self.assertFalse(self.console.quick_valid(payload(), 1))

    def test_late_probe_results_are_dropped_after_disconnect_or_removal(self):
        win_id = self.add_windows("迟到结果")
        self.open_list()
        self.probe_release.clear()
        self.probe_started.clear()
        self.console.handle("立即检查", win_id, now=self.now_ms)
        self.assertTrue(self.probe_started.wait(3.0))
        self.console.disconnect()
        self.probe_release.set()
        self.console._jobs.join()
        time.sleep(0.05)
        self.assertTrue(self.cards.empty())
        self.assertIsNone(self.console.binding_for_generation(1))

        self.console.connect_generation(2)
        self.console.open("om_device")
        self.take(generation=2)
        self.probe_release.clear()
        self.probe_started.clear()
        self.console.handle("立即检查", win_id, now=self.now_ms)
        self.assertTrue(self.probe_started.wait(3.0))
        self.assertTrue(self.windows.remove(win_id))
        self.probe_release.set()
        self.console._jobs.join()
        card = self.cards.get(timeout=3.0)
        self.console.mark_delivery(card, 2, "accepted", "om_device")
        self.assertEqual(card.view.kind, "list")
        self.assertEqual(card.view.rows, ())

    def test_cached_windows_list_is_viewable_without_lan_service(self):
        win_id = self.add_windows("仅缓存")
        cards = Queue()
        console = SecurityConsole(
            cards.put,
            data_dir=self.data_dir,
            wall_clock=lambda: self.now_ms,
            service_factory=lambda: None,
            windows_devices_factory=lambda: self.windows,
        )
        self.addCleanup(console.close)
        console.open("om_device")
        card = cards.get(timeout=3.0)
        console.mark_delivery(card, 1, "accepted", "om_device")
        self.assertEqual(card.view.kind, "list")
        self.assertEqual([row.device_id for row in card.view.rows], [win_id])
        self.assertEqual(self.probe_calls, [])

    def test_device_card_direct_validation_and_same_name_short_ids(self):
        legacy = DeviceRow(
            "pc-0000aaaa", "同名电脑", status="online",
            last_heartbeat_ms=1766673000000, last_check_ms=1766672990000,
            finding="clean",
        )
        direct = DeviceRow(
            "win-0000bbbb", "同名电脑", status="direct",
            last_check_ms=1766672990000, finding="clean",
            fresh=True, direct=True,
        )
        view = DeviceView.list_view((legacy, direct))
        card = device_card(view, code="fixture", revision=1)
        text = _text(card)
        self.assertIn("同名电脑", text)
        self.assertNotIn("#aaaa", text)
        self.assertNotIn("#bbbb", text)
        self.assertNotIn("pc-0000aaaa", text)
        self.assertNotIn("win-0000bbbb", text)
        actions = device_allowed_actions(view)
        self.assertIn(("立即检查", direct.device_id), actions)
        self.assertIn(("立即检查", legacy.device_id), actions)
        self.assertNotIn(("智能分析", direct.device_id), actions)
        self.assertNotIn(("开启提醒", direct.device_id), actions)

        for bad in (
            DeviceRow("win-0000bbbb", "电脑"),
            DeviceRow("win-0000bbbb", "电脑", status="online", direct=True),
            DeviceRow("win-0000bbbb", "电脑", status="direct", direct=True,
                      last_heartbeat_ms=1),
            DeviceRow("win-0000bbbb", "电脑", status="direct", direct=True,
                      alerts=True),
            DeviceRow("win-0000bbbb", "电脑", status="direct", direct=True,
                      explanation="x"),
            DeviceRow("win-0000bbbb", "电脑", status="direct", direct=True,
                      error="bogus"),
            DeviceRow("win-0000bbbb", "电脑", status="direct", direct=True,
                      finding="events"),
            DeviceRow("pc-0000aaaa", "电脑", status="direct", direct=True),
            DeviceRow("pc-0000aaaa", "电脑", error="denied"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                device_card(DeviceView.detail_view(bad), code="fixture", revision=1)

        expired = DeviceRow(
            "win-0000cccc", "过期电脑", status="direct",
            last_check_ms=1766672990000, finding="clean", direct=True,
            expired=True,
        )
        expired_text = _text(device_card(
            DeviceView.detail_view(expired), code="fixture", revision=2))
        self.assertIn("已过期", expired_text)
        self.assertIn("过期电脑", expired_text)
        self.assertNotIn("#cccc", expired_text)
        self.assertNotIn("心跳", expired_text)


if __name__ == "__main__":
    unittest.main()

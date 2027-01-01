"""Offline tests for user-facing Windows device names in the console."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from board.edge.security_console import SecurityConsole
from board.edge.windows_devices import WindowsDevices
from spiderman.notifications.device_card import (
    MAX_LABEL_CHARS,
    DeviceView,
    device_allowed_actions,
    device_card,
)


WALL_MS = 1_700_000_100_000
REPORT_MS = 1_700_000_050_000


def _report(checked_at_ms=REPORT_MS):
    return {
        "version": "security-v1",
        "checked_at_ms": checked_at_ms,
        "summary": {
            "normal": False,
            "events": 1,
            "warning": 1,
            "critical": 0,
            "unknown": 0,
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
            "evidence": {"collector": "host"},
            "limitations": [],
        }],
        "limitations": [],
    }


class _FakeStore:
    def __init__(self, devices):
        self._devices = devices

    def list_devices(self):
        return list(self._devices)

    def cancel_command(self, device_id, command_id):
        pass


class _FakeService:
    def __init__(self, devices):
        self.store = _FakeStore(devices)
        self.running = True

    def start(self):
        self.running = True
        return self

    def refresh_binding(self):
        return True

    def stop(self):
        self.running = False


class WindowsIdentityConsoleTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data_dir = self.root / "security-lan"
        self.pem = self.root / "pems"
        self.pem.mkdir()
        self.server_cert = self.pem / "server.pem"
        self.client_cert = self.pem / "client.pem"
        self.client_key = self.pem / "client.key"
        self.server_cert.write_bytes(b"server certificate fixture")
        self.client_cert.write_bytes(b"client certificate fixture")
        self.client_key.write_bytes(b"client key fixture")
        self.windows = WindowsDevices(
            self.data_dir / "windows",
            probe=lambda *args: {},
            wall_clock=lambda: WALL_MS / 1000.0,
        )
        self.console = SecurityConsole(
            lambda card: True,
            data_dir=self.data_dir,
            wall_clock=lambda: WALL_MS,
            monotonic=lambda: 1.0,
            service_factory=lambda: None,
            windows_devices_factory=lambda: self.windows,
        )
        self.addCleanup(self.console.close)

    def add_windows(self, label, host, hostname=None):
        return self.windows.add(
            label,
            host,
            5986,
            self.server_cert,
            self.client_cert,
            self.client_key,
            hostname=hostname,
        )

    def test_direct_rows_prefer_hostname_and_use_persisted_order(self):
        first = self.add_windows(
            "Windows USB", "192.168.10.11", hostname="Studio-PC")
        second = self.add_windows("Windows USB", "192.168.10.12")
        third = self.add_windows("raw-win-label", "192.168.10.13")

        rows = self.console._windows_rows()
        self.assertEqual(
            [row.label for row in rows],
            ["Studio-PC", "电脑 2", "电脑 3"],
        )
        self.assertEqual(
            [row.device_id for row in rows],
            [first, second, third],
        )
        for row in rows:
            self.assertNotIn("Windows USB", row.label)
            self.assertNotIn("raw-win-label", row.label)
            self.assertNotIn("win-", row.label)

        self.assertTrue(self.windows.remove(first))
        remaining = self.console._windows_rows()
        self.assertEqual(
            [row.label for row in remaining],
            ["电脑 2", "电脑 3"],
        )

        view = DeviceView.list_view(remaining, updated_ms=WALL_MS)
        actions = device_allowed_actions(view)
        for device_id in (second, third):
            self.assertIn(("选择设备", device_id), actions)
            self.assertIn(("立即检查", device_id), actions)

    def test_real_hostname_pattern_and_display_cleanup_are_allowed(self):
        device_id = self.add_windows(
            "Windows USB", "192.168.10.11", hostname="win-12345678")
        row = self.console._windows_rows()[0]
        self.assertEqual(row.device_id, device_id)
        self.assertEqual(row.label, "win-12345678")
        self.assertNotIn("win-12345678", (row.device_id,))

        spaced = self.console._windows_row(
            {
                "device_id": "win-00000001",
                "hostname": "  bad   name  ",
                "checked_at_ms": 0,
                "attempt_at_ms": 0,
                "error": "",
                "metrics": {},
            },
            position=1,
        )
        self.assertEqual(spaced.label, "bad name")

        long_name = "A" * 40
        long_row = self.console._windows_row(
            {
                "device_id": "win-00000002",
                "hostname": long_name,
                "checked_at_ms": 0,
                "attempt_at_ms": 0,
                "error": "",
                "metrics": {},
            },
            position=2,
        )
        self.assertEqual(len(long_row.label), MAX_LABEL_CHARS)
        self.assertTrue(long_row.label.endswith("…"))

        ordered = self.console._windows_row(
            {
                "device_id": "win-00000003",
                "hostname": None,
                "order": 7,
                "checked_at_ms": 0,
                "attempt_at_ms": 0,
                "error": "",
                "metrics": {},
            },
            position=1,
        )
        self.assertEqual(ordered.label, "电脑 7")

    def test_duplicate_names_and_legacy_auto_labels_are_disambiguated(self):
        first = self.add_windows(
            "Windows USB", "192.168.10.11", hostname="同名电脑")
        second = self.add_windows(
            "Windows USB", "192.168.10.12", hostname="同名电脑")
        legacy = [
            {"device_id": "pc-00000001", "label": "同名电脑", "online": True},
            {"device_id": "pc-00000002", "label": "电脑-0123456789", "online": True},
            {"device_id": "pc-00000003", "label": "工作室电脑", "online": True},
            {"device_id": "pc-00000004", "label": "Windows USB", "online": True},
            {"device_id": "pc-00000005", "label": "win-12345678", "online": True},
        ]
        self.console._service = _FakeService(legacy)

        view = self.console._list_view()
        labels = {row.device_id: row.label for row in view.rows}
        self.assertEqual(labels[first], "同名电脑")
        self.assertEqual(labels[second], "同名电脑 2")
        self.assertEqual(labels["pc-00000001"], "同名电脑 3")
        self.assertEqual(labels["pc-00000002"], "电脑 3")
        self.assertEqual(labels["pc-00000003"], "工作室电脑")
        self.assertEqual(labels["pc-00000004"], "电脑 4")
        self.assertEqual(labels["pc-00000005"], "电脑 5")
        self.assertEqual(len(set(labels.values())), len(labels))
        for label in labels.values():
            self.assertNotIn("pc-", label)
            self.assertNotIn("win-", label)
            self.assertNotIn("电脑-", label)
            self.assertNotIn("Windows USB", label)
            self.assertLessEqual(len(label), MAX_LABEL_CHARS)

        detail = self.console._detail_view("pc-00000001")
        self.assertEqual(detail.selected.label, "同名电脑 3")

    def test_truncated_duplicate_names_remain_distinct_within_limit(self):
        prefix = "A" * 40
        first = self.add_windows(
            "Windows USB", "192.168.10.11", hostname=prefix + "1")
        second = self.add_windows(
            "Windows USB", "192.168.10.12", hostname=prefix + "2")
        rows = {row.device_id: row for row in self.console._windows_rows()}
        self.assertNotEqual(rows[first].label, rows[second].label)
        self.assertLessEqual(len(rows[first].label), MAX_LABEL_CHARS)
        self.assertLessEqual(len(rows[second].label), MAX_LABEL_CHARS)
        self.assertTrue(rows[first].label.endswith("…"))
        self.assertTrue(rows[second].label.endswith("… 2"))

    def test_detail_confirm_analysis_and_alert_reuse_labels(self):
        direct_id = self.add_windows(
            "Windows USB", "192.168.10.11", hostname="同名电脑")
        legacy_id = "pc-00000001"
        legacy = {
            "device_id": legacy_id,
            "label": "同名电脑",
            "online": True,
            "last_seen_at_ms": REPORT_MS,
            "last_checked_at_ms": REPORT_MS,
            "last_report": _report(),
            "previous_report": None,
        }
        self.console._service = _FakeService([legacy])

        view = self.console._list_view()
        labels = {row.device_id: row.label for row in view.rows}
        self.assertEqual(labels[direct_id], "同名电脑")
        self.assertEqual(labels[legacy_id], "同名电脑 2")

        detail = self.console._detail_view(legacy_id)
        self.assertEqual(detail.selected.label, "同名电脑 2")
        self.assertTrue(detail.selected.fresh)

        self.console._view = detail
        self.console._job_epoch = self.console._epoch
        try:
            self.console._handle_now("移除电脑", legacy_id, now=WALL_MS)
            self.assertEqual(self.console._view.kind, "confirm_remove")
            self.assertEqual(
                self.console._view.selected.label, "同名电脑 2")

            self.console._analyze(detail, legacy_id)
            self.assertEqual(self.console._view.kind, "analysis")
            self.assertEqual(
                self.console._view.selected.label, "同名电脑 2")

            messages = []
            self.console._menu = messages.append
            self.console._alert_rules = {
                legacy_id: (REPORT_MS - 1000, set(), 0),
            }
            self.console._alerts(
                {legacy_id: legacy}, WALL_MS)
            self.assertEqual(len(messages), 1)
            self.assertIn("同名电脑 2 新增 1 项待核实", messages[0])
            self.assertNotIn(legacy_id, messages[0])
        finally:
            self.console._job_epoch = None

    def test_attempt_timestamp_still_controls_freshness_without_row_field(self):
        device = {
            "device_id": "win-00000001",
            "hostname": "Fresh-PC",
            "checked_at_ms": WALL_MS - 1000,
            "attempt_at_ms": WALL_MS,
            "error": "",
            "metrics": {
                "cpu_percent": 12.5,
                "memory_percent": 50.0,
                "disk_percent": 40.0,
                "boot_ms": WALL_MS - 3_600_000,
            },
        }
        row = self.console._windows_row(device)
        self.assertEqual(row.error, "invalid")
        self.assertFalse(row.fresh)
        self.assertEqual(row.finding, "unknown")
        self.assertFalse(hasattr(row, "attempt_ms"))

        device["attempt_at_ms"] = WALL_MS - 1000
        fresh = self.console._windows_row(device)
        self.assertEqual(fresh.error, "")
        self.assertTrue(fresh.fresh)
        self.assertEqual(fresh.finding, "clean")

    def test_legacy_and_direct_views_keep_actions_bound(self):
        first = self.add_windows(
            "Windows USB", "192.168.10.11", hostname="Studio-PC")
        legacy = [
            {"device_id": "pc-00000001", "label": "电脑-0123456789", "online": True},
            {"device_id": "pc-00000002", "label": "工作室电脑", "online": True},
        ]
        self.console._service = _FakeService(legacy)
        view = self.console._list_view()
        rendered = device_card(view, code="fixture", revision=1)
        text = "\n".join(
            node["content"]
            for node in self._text_nodes(rendered)
        )
        self.assertIn("Studio-PC", text)
        self.assertIn("电脑 2", text)
        self.assertIn("工作室电脑", text)
        self.assertNotIn("电脑-0123456789", text)
        actions = device_allowed_actions(view)
        self.assertIn(("选择设备", first), actions)
        self.assertIn(("立即检查", "pc-00000002"), actions)

    @staticmethod
    def _text_nodes(value):
        if isinstance(value, dict):
            if value.get("tag") in ("plain_text", "lark_md"):
                yield value
            for child in value.values():
                yield from WindowsIdentityConsoleTests._text_nodes(child)
        elif isinstance(value, list):
            for child in value:
                yield from WindowsIdentityConsoleTests._text_nodes(child)


if __name__ == "__main__":
    unittest.main()

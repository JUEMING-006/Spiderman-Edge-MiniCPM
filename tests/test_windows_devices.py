"""Offline tests for private Windows device authorization persistence."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from board.edge import windows_devices as windows_devices_module
from board.edge import windows_probe as windows_probe_module
from board.edge.windows_devices import WindowsDevices


class FakeProbeError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class FakeProbe:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, host, port, server_cert, client_cert, client_key):
        self.calls.append((host, port, server_cert, client_cert, client_key))
        if not self.results:
            raise AssertionError("unexpected probe call")
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            return result()
        return result


def metrics(cpu=12.5, memory=33.0, disk=44.5, boot_ms=1_700_000_000_000):
    return {
        "cpu_percent": cpu,
        "memory_percent": memory,
        "disk_percent": disk,
        "boot_ms": boot_ms,
    }


def named_metrics(hostname, **kwargs):
    return dict(metrics(**kwargs), hostname=hostname)


class WindowsDevicesTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "data" / "windows"
        self.pem_dir = self.base / "pending"
        self.pem_dir.mkdir()
        self.server_cert = self.pem_dir / "server.pem"
        self.client_cert = self.pem_dir / "client.pem"
        self.client_key = self.pem_dir / "client.key"
        self.server_cert.write_bytes(b"server certificate fixture")
        self.client_cert.write_bytes(b"client certificate fixture")
        self.client_key.write_bytes(b"client key fixture")
        self.clock = [1_700_000_000.0]

    def wall_clock(self):
        return self.clock[0]

    def add(
        self, devices, label="Studio PC", host="192.168.10.20",
        port=5986, hostname=None,
    ):
        return devices.add(
            label, host, port,
            self.server_cert, self.client_cert, self.client_key,
            hostname=hostname,
        )

    def test_add_persists_private_copy_and_default_row(self):
        probe = FakeProbe(metrics(cpu=7, memory=None, disk=61, boot_ms=None))
        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)

        device_id = self.add(devices, label="  Studio PC  ")
        self.assertRegex(device_id, r"^win-[0-9a-f]{8}$")
        rows = devices.list_devices()
        self.assertEqual(rows, [{
            "device_id": device_id,
            "order": 1,
            "label": "Studio PC",
            "hostname": None,
            "checked_at_ms": 0,
            "attempt_at_ms": 0,
            "error": "",
            "metrics": {},
        }])
        self.assertEqual(set(rows[0]), {
            "device_id", "order", "label", "hostname", "checked_at_ms",
            "attempt_at_ms", "error", "metrics",
        })

        folder = self.root / device_id
        metadata = json.loads((folder / "device.json").read_text("utf8"))
        self.assertEqual(metadata["version"], "windows-device-2")
        self.assertIsNone(metadata["hostname"])
        self.assertEqual(metadata["host"], "192.168.10.20")
        self.assertEqual(metadata["port"], 5986)
        self.assertNotIn(str(self.server_cert), json.dumps(metadata))
        self.assertEqual((folder / "server.pem").read_bytes(),
                         self.server_cert.read_bytes())
        self.assertEqual((folder / "client.pem").read_bytes(),
                         self.client_cert.read_bytes())
        self.assertEqual((folder / "client.key").read_bytes(),
                         self.client_key.read_bytes())

        if os.name == "posix":
            self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            for path in folder.iterdir():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        self.server_cert.unlink()
        self.client_cert.unlink()
        self.client_key.unlink()
        reloaded = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        self.assertEqual(reloaded.list_devices(), rows)

        checked = reloaded.check(device_id)
        self.assertEqual(checked["error"], "")
        self.assertEqual(checked["checked_at_ms"], 1_700_000_000_000)
        self.assertEqual(checked["attempt_at_ms"], 1_700_000_000_000)
        self.assertEqual(checked["metrics"], {
            "cpu_percent": 7.0,
            "memory_percent": None,
            "disk_percent": 61.0,
            "boot_ms": None,
        })
        self.assertEqual(len(probe.calls), 1)
        host, port, server, client, key = probe.calls[0]
        self.assertEqual((host, port), ("192.168.10.20", 5986))
        for path in (server, client, key):
            self.assertIsInstance(path, Path)
            self.assertTrue(path.is_file())
            self.assertEqual(path.parent, folder)

    def test_public_rows_return_persisted_order(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        first_id = self.add(devices, label="First", host="192.168.10.20")
        second_id = self.add(devices, label="Second", host="192.168.10.21")
        rows = devices.list_devices()
        self.assertEqual(
            [(row["device_id"], row["order"]) for row in rows],
            [(first_id, 1), (second_id, 2)],
        )

        metadata_path = self.root / second_id / "device.json"
        metadata = json.loads(metadata_path.read_text("utf8"))
        metadata["order"] = 7
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False), encoding="utf8")
        reloaded = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        self.assertEqual(
            {row["device_id"]: row["order"]
             for row in reloaded.list_devices()},
            {first_id: 1, second_id: 7},
        )

    def test_success_then_failures_preserve_last_success(self):
        probe = FakeProbe(
            metrics(),
            FakeProbeError("denied"),
            FakeProbeError("identity"),
            FakeProbeError("unreachable"),
            FakeProbeError("invalid"),
        )
        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)
        first = devices.check(device_id)
        self.assertEqual(first["checked_at_ms"], 1_700_000_000_000)
        self.assertEqual(first["metrics"], metrics())
        first["metrics"]["cpu_percent"] = 99.0
        self.assertEqual(devices.list_devices()[0]["metrics"]["cpu_percent"],
                         12.5)

        for offset, code in enumerate(
                ("denied", "identity", "unreachable", "invalid"), start=1):
            self.clock[0] = 1_700_000_000.0 + offset
            row = devices.check(device_id)
            self.assertEqual(row["error"], code)
            self.assertEqual(row["checked_at_ms"], 1_700_000_000_000)
            self.assertEqual(row["attempt_at_ms"],
                             int(self.clock[0] * 1000))
            self.assertEqual(row["metrics"], metrics())

    def test_invalid_probe_result_keeps_last_success(self):
        bad_results = (
            None,
            {},
            dict(metrics(), extra=True),
            metrics(cpu=-1),
            metrics(cpu=101),
            metrics(cpu=float("nan")),
            metrics(cpu=True),
            metrics(memory="40"),
            metrics(boot_ms=1.5),
            metrics(boot_ms=-1),
        )
        probe = FakeProbe(metrics(), *bad_results)
        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)
        devices.check(device_id)
        for bad in bad_results:
            with self.subTest(bad=bad):
                probe.results.insert(0, bad)
                self.clock[0] += 1
                row = devices.check(device_id)
                self.assertEqual(row["error"], "invalid")
                self.assertEqual(row["metrics"], metrics())
                self.assertEqual(row["checked_at_ms"], 1_700_000_000_000)

    def test_hostname_updates_and_is_preserved_on_missing_none_or_failure(self):
        probe = FakeProbe(
            named_metrics("Studio-PC", cpu=10),
            metrics(cpu=11),
            dict(metrics(cpu=12), hostname=None),
            named_metrics("Renamed-PC", cpu=13),
            dict(metrics(cpu=99), hostname=""),
            dict(metrics(cpu=99), hostname="bad name"),
            dict(metrics(cpu=99), hostname="A" * 64),
            dict(metrics(cpu=99), hostname=7),
            dict(
                hostname="Only-Hostname",
                cpu_percent=None,
                memory_percent=None,
                disk_percent=None,
                boot_ms=None,
            ),
            FakeProbeError("denied"),
        )
        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)

        first = devices.check(device_id)
        self.assertEqual(first["hostname"], "Studio-PC")
        self.assertEqual(first["metrics"]["cpu_percent"], 10.0)
        self.clock[0] += 1
        second = devices.check(device_id)
        self.assertEqual(second["hostname"], "Studio-PC")
        self.assertEqual(second["metrics"]["cpu_percent"], 11.0)
        self.clock[0] += 1
        third = devices.check(device_id)
        self.assertEqual(third["hostname"], "Studio-PC")
        self.assertEqual(third["metrics"]["cpu_percent"], 12.0)
        self.clock[0] += 1
        renamed = devices.check(device_id)
        self.assertEqual(renamed["hostname"], "Renamed-PC")
        self.assertEqual(renamed["metrics"]["cpu_percent"], 13.0)
        last_metrics = dict(renamed["metrics"])
        last_checked = renamed["checked_at_ms"]

        for _ in range(6):
            self.clock[0] += 1
            failed = devices.check(device_id)
            self.assertEqual(failed["error"], "invalid" if _ < 5 else "denied")
            self.assertEqual(failed["hostname"], "Renamed-PC")
            self.assertEqual(failed["metrics"], last_metrics)
            self.assertEqual(failed["checked_at_ms"], last_checked)

    def test_add_accepts_hostname_and_rejects_invalid(self):
        self.assertIs(
            windows_devices_module.normalize_hostname,
            windows_probe_module.normalize_hostname,
        )
        devices = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        device_id = self.add(devices, hostname="  Studio-PC  ")
        row = devices.list_devices()[0]
        self.assertEqual(row["device_id"], device_id)
        self.assertEqual(row["hostname"], "Studio-PC")
        metadata = json.loads(
            (self.root / device_id / "device.json").read_text("utf8"))
        self.assertEqual(metadata["hostname"], "Studio-PC")

        for bad in ("", "   ", "bad name", "bad\nname", "A" * 64, 7, True):
            with self.subTest(hostname=bad), self.assertRaises(ValueError):
                self.add(devices, hostname=bad)
        self.assertEqual(len(devices.list_devices()), 1)

    def test_v1_metadata_loads_and_migrates_on_later_save(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(named_metrics("Old-PC", cpu=7)),
            wall_clock=self.wall_clock)
        device_id = self.add(devices, label="Paired label", hostname="Old-PC")
        first = devices.check(device_id)
        metadata_path = self.root / device_id / "device.json"
        metadata = json.loads(metadata_path.read_text("utf8"))
        metadata["version"] = "windows-device-1"
        metadata.pop("hostname")
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False), encoding="utf8")

        reloaded = WindowsDevices(
            self.root, probe=FakeProbe(metrics(cpu=8)),
            wall_clock=self.wall_clock)
        loaded = reloaded.list_devices()[0]
        self.assertEqual(loaded["device_id"], device_id)
        self.assertEqual(loaded["label"], "Paired label")
        self.assertIsNone(loaded["hostname"])
        self.assertEqual(loaded["metrics"], first["metrics"])
        self.assertEqual(loaded["checked_at_ms"], first["checked_at_ms"])
        self.assertEqual(loaded["attempt_at_ms"], first["attempt_at_ms"])
        self.assertEqual(loaded["order"], first["order"])
        self.assertEqual(loaded["error"], "")
        self.assertEqual(
            json.loads(metadata_path.read_text("utf8"))["version"],
            "windows-device-1",
        )

        self.clock[0] += 5
        checked = reloaded.check(device_id)
        self.assertEqual(checked["error"], "")
        self.assertIsNone(checked["hostname"])
        self.assertEqual(checked["metrics"]["cpu_percent"], 8.0)
        migrated = json.loads(metadata_path.read_text("utf8"))
        self.assertEqual(migrated["version"], "windows-device-2")
        self.assertIsNone(migrated["hostname"])
        self.assertEqual(migrated["label"], "Paired label")
        self.assertEqual(migrated["order"], first["order"])
        self.assertEqual(migrated["metrics"], checked["metrics"])

    def test_metadata_rejects_extra_fields_and_invalid_hostname(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(named_metrics("Studio-PC")),
            wall_clock=self.wall_clock)
        device_id = self.add(devices, hostname="Studio-PC")
        devices.check(device_id)
        metadata_path = self.root / device_id / "device.json"
        original = json.loads(metadata_path.read_text("utf8"))
        cases = (
            dict(original, extra=True),
            {key: value for key, value in original.items() if key != "hostname"},
            dict(original, hostname="bad name"),
            dict(
                {key: value for key, value in original.items()
                 if key != "hostname"},
                version="windows-device-1",
                hostname="unexpected",
            ),
        )
        for metadata in cases:
            with self.subTest(metadata=metadata):
                metadata_path.write_text(
                    json.dumps(metadata, ensure_ascii=False), encoding="utf8")
                reloaded = WindowsDevices(
                    self.root, probe=FakeProbe(),
                    wall_clock=self.wall_clock)
                self.assertEqual(reloaded.list_devices(), [])

    def test_checked_at_is_completion_time_and_attempt_is_start_time(self):
        started = self.clock[0]

        def probe_result():
            self.clock[0] += 2.5
            return metrics()

        devices = WindowsDevices(
            self.root, probe=FakeProbe(probe_result),
            wall_clock=self.wall_clock)
        device_id = self.add(devices)
        row = devices.check(device_id)
        self.assertEqual(row["attempt_at_ms"], int(started * 1000))
        self.assertEqual(row["checked_at_ms"], int((started + 2.5) * 1000))

    def test_input_limits_and_pem_path_safety(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        bad_hosts = (
            "8.8.8.8", "127.0.0.1", "169.254.1.2", "0.0.0.0",
            "::1", "192.168.1.999", "192.168.001.001",
            "example.local", " 192.168.1.2", "192.168.1.2\n",
        )
        for host in bad_hosts:
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.add(devices, host=host)
        for port in (0, 65536, True, "5986", 5986.0):
            with self.subTest(port=port), self.assertRaises(ValueError):
                self.add(devices, port=port)
        for label in ("", "   ", "bad\nlabel", "x" * 41, 7):
            with self.subTest(label=label), self.assertRaises(ValueError):
                self.add(devices, label=label)

        outside = self.base / "outside.pem"
        outside.write_bytes(b"outside")
        traversal = Path(
            str(self.pem_dir) + os.sep + ".." + os.sep + "outside.pem")
        empty = self.base / "empty.pem"
        empty.write_bytes(b"")
        oversized = self.base / "oversized.pem"
        oversized.write_bytes(b"x" * (64 * 1024 + 1))
        directory = self.base / "directory.pem"
        directory.mkdir()
        missing = self.base / "missing.pem"
        bad_paths = (
            str(self.server_cert),
            Path("relative.pem"),
            traversal,
            missing,
            directory,
            empty,
            oversized,
        )
        for bad in bad_paths:
            with self.subTest(path=bad), self.assertRaises(ValueError):
                devices.add(
                    "PC", "192.168.1.2", 5986,
                    bad, self.client_cert, self.client_key,
                )

        link = self.base / "linked.pem"
        try:
            link.symlink_to(self.server_cert)
        except (OSError, NotImplementedError):
            pass
        else:
            with self.assertRaises(ValueError):
                devices.add(
                    "PC", "192.168.1.2", 5986,
                    link, self.client_cert, self.client_key,
                )

        self.assertEqual(devices.list_devices(), [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_private_pem_fails_closed_without_probe(self):
        probe = FakeProbe(metrics())
        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)
        devices.check(device_id)
        self.clock[0] += 5
        (self.root / device_id / "client.key").unlink()
        row = devices.check(device_id)
        self.assertEqual(row["error"], "identity")
        self.assertEqual(row["checked_at_ms"], 1_700_000_000_000)
        self.assertEqual(row["attempt_at_ms"], int(self.clock[0] * 1000))
        self.assertEqual(row["metrics"], metrics())
        self.assertEqual(len(probe.calls), 1)

    def test_remove_cleans_private_files_and_rejects_traversal(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        device_id = self.add(devices)
        sentinel = self.base / "sentinel.txt"
        sentinel.write_text("keep", encoding="utf8")

        for bad in (
                None, "", "win-1234567", "WIN-12345678",
                "../sentinel.txt", "win-../../sentinel.txt",
                "win-12345678/../sentinel.txt"):
            self.assertFalse(devices.remove(bad))
            self.assertIsNone(devices.check(bad))
        self.assertTrue(sentinel.is_file())

        self.assertTrue(devices.remove(device_id))
        self.assertFalse(devices.remove(device_id))
        self.assertIsNone(devices.check(device_id))
        self.assertFalse((self.root / device_id).exists())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(
            WindowsDevices(
                self.root, probe=FakeProbe(), wall_clock=self.wall_clock
            ).list_devices(),
            [],
        )

    def test_late_result_after_remove_is_discarded(self):
        entered = threading.Event()
        release = threading.Event()

        def probe(*args):
            entered.set()
            release.wait(5)
            return metrics()

        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(devices.check(device_id)),
            daemon=True,
        )
        worker.start()
        self.assertTrue(entered.wait(5))
        self.assertTrue(devices.remove(device_id))
        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, [None])
        self.assertEqual(devices.list_devices(), [])
        self.assertFalse((self.root / device_id).exists())

    def test_concurrent_checks_do_not_let_older_result_win(self):
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()
        calls = []
        lock = threading.Lock()

        def probe(*args):
            with lock:
                calls.append(args)
                number = len(calls)
            if number == 1:
                first_entered.set()
                release_first.wait(5)
                return metrics(cpu=10)
            second_entered.set()
            release_second.wait(5)
            return metrics(cpu=20)

        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)
        older = []
        newer = []
        first = threading.Thread(
            target=lambda: older.append(devices.check(device_id)),
            daemon=True,
        )
        first.start()
        self.assertTrue(first_entered.wait(5))
        self.clock[0] += 10
        second = threading.Thread(
            target=lambda: newer.append(devices.check(device_id)),
            daemon=True,
        )
        second.start()
        self.assertTrue(second_entered.wait(5))
        release_second.set()
        second.join(5)
        self.assertFalse(second.is_alive())
        release_first.set()
        first.join(5)
        self.assertFalse(first.is_alive())

        self.assertEqual(newer[0]["metrics"]["cpu_percent"], 20.0)
        self.assertEqual(older[0]["metrics"]["cpu_percent"], 20.0)
        row = devices.list_devices()[0]
        self.assertEqual(row["metrics"]["cpu_percent"], 20.0)
        self.assertEqual(row["attempt_at_ms"], int((1_700_000_010.0) * 1000))
        self.assertEqual(row["checked_at_ms"], int((1_700_000_010.0) * 1000))

    def test_checks_on_different_devices_can_probe_concurrently(self):
        barrier = threading.Barrier(2, timeout=5)

        def probe(*args):
            barrier.wait()
            return metrics()

        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        first_id = self.add(devices, label="First", host="192.168.1.10")
        second_id = self.add(devices, label="Second", host="192.168.1.11")
        results = {}

        def run(device_id):
            results[device_id] = devices.check(device_id)

        workers = [
            threading.Thread(target=run, args=(device_id,), daemon=True)
            for device_id in (first_id, second_id)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(set(results), {first_id, second_id})
        self.assertTrue(all(row["error"] == "" for row in results.values()))

    def test_check_reloads_only_target_metadata(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(metrics()), wall_clock=self.wall_clock)
        target_id = self.add(devices, label="Target", host="192.168.10.20")
        self.add(devices, label="Other", host="192.168.10.21")

        with patch.object(
            windows_devices_module,
            "_load_one",
            wraps=windows_devices_module._load_one,
        ) as load_one:
            row = devices.check(target_id)

        self.assertEqual(row["error"], "")
        self.assertEqual(
            [call.args[0] for call in load_one.call_args_list],
            [self.root / target_id, self.root / target_id],
        )

    def test_running_instance_sees_device_added_by_second_instance(self):
        first_probe = FakeProbe(metrics(cpu=8))
        first = WindowsDevices(
            self.root, probe=first_probe, wall_clock=self.wall_clock)
        self.assertEqual(first.list_devices(), [])

        second = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        device_id = self.add(second, label="Paired elsewhere")

        rows = first.list_devices()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["device_id"], device_id)
        self.assertEqual(rows[0]["label"], "Paired elsewhere")
        checked = first.check(device_id)
        self.assertEqual(checked["metrics"]["cpu_percent"], 8.0)
        self.assertEqual(
            second.list_devices()[0]["metrics"]["cpu_percent"], 8.0)

    def test_second_instance_add_preserves_inflight_attempt(self):
        entered = threading.Event()
        release = threading.Event()

        def probe(*args):
            entered.set()
            release.wait(5)
            return metrics(cpu=5)

        first = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(first)
        second = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(first.check(device_id)),
            daemon=True,
        )
        worker.start()
        self.assertTrue(entered.wait(5))

        other_id = self.add(
            second, label="Other", host="192.168.10.21")
        visible = {row["device_id"]: row for row in first.list_devices()}
        self.assertEqual(set(visible), {device_id, other_id})
        self.assertEqual(visible[device_id]["attempt_at_ms"],
                         1_700_000_000_000)
        self.assertEqual(visible[device_id]["checked_at_ms"], 0)

        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome[0]["metrics"]["cpu_percent"], 5.0)
        final = {row["device_id"]: row for row in first.list_devices()}
        self.assertEqual(final[device_id]["metrics"]["cpu_percent"], 5.0)
        self.assertEqual(final[device_id]["checked_at_ms"],
                         1_700_000_000_000)
        self.assertEqual(final[other_id]["metrics"], {})

    def test_second_instance_check_supersedes_inflight_result(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_probe(*args):
            entered.set()
            release.wait(5)
            return metrics(cpu=1)

        first = WindowsDevices(
            self.root, probe=slow_probe, wall_clock=self.wall_clock)
        device_id = self.add(first)
        second = WindowsDevices(
            self.root, probe=FakeProbe(metrics(cpu=99)),
            wall_clock=self.wall_clock)
        older = []
        worker = threading.Thread(
            target=lambda: older.append(first.check(device_id)),
            daemon=True,
        )
        worker.start()
        self.assertTrue(entered.wait(5))
        self.clock[0] += 10
        newer = second.check(device_id)
        self.assertEqual(newer["metrics"]["cpu_percent"], 99.0)
        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())

        self.assertEqual(older[0]["metrics"]["cpu_percent"], 99.0)
        self.assertEqual(
            first.list_devices()[0]["metrics"]["cpu_percent"], 99.0)
        self.assertEqual(
            WindowsDevices(
                self.root, probe=FakeProbe(), wall_clock=self.wall_clock
            ).list_devices()[0]["metrics"]["cpu_percent"],
            99.0,
        )

    def test_second_instance_remove_discards_inflight_result(self):
        entered = threading.Event()
        release = threading.Event()

        def probe(*args):
            entered.set()
            release.wait(5)
            return metrics()

        first = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(first)
        second = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        outcome = []
        worker = threading.Thread(
            target=lambda: outcome.append(first.check(device_id)),
            daemon=True,
        )
        worker.start()
        self.assertTrue(entered.wait(5))
        self.assertTrue(second.remove(device_id))
        self.assertEqual(first.list_devices(), [])
        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, [None])
        self.assertFalse((self.root / device_id).exists())

    def test_clock_rollback_never_moves_timestamps_backward(self):
        probe = FakeProbe(
            metrics(cpu=1),
            FakeProbeError("unreachable"),
            metrics(cpu=2),
            FakeProbeError("denied"),
            metrics(cpu=3),
        )
        devices = WindowsDevices(
            self.root, probe=probe, wall_clock=self.wall_clock)
        device_id = self.add(devices)
        first = devices.check(device_id)
        high_checked = first["checked_at_ms"]
        high_attempt = first["attempt_at_ms"]

        self.clock[0] -= 100
        failed = devices.check(device_id)
        self.assertEqual(failed["checked_at_ms"], high_checked)
        self.assertGreaterEqual(failed["attempt_at_ms"], high_attempt)

        self.clock[0] -= 100
        success = devices.check(device_id)
        self.assertGreaterEqual(success["checked_at_ms"], high_checked)
        self.assertGreaterEqual(success["attempt_at_ms"], high_attempt)
        self.assertEqual(success["metrics"]["cpu_percent"], 2.0)

        self.clock[0] = 1_700_000_100.0
        failed_again = devices.check(device_id)
        self.assertEqual(failed_again["checked_at_ms"], success["checked_at_ms"])
        self.assertGreater(failed_again["attempt_at_ms"],
                           success["attempt_at_ms"])

        self.clock[0] = 1_700_000_050.0
        final = devices.check(device_id)
        self.assertGreaterEqual(final["attempt_at_ms"],
                                failed_again["attempt_at_ms"])
        self.assertGreaterEqual(final["checked_at_ms"],
                                failed_again["attempt_at_ms"])

    def test_corrupt_metadata_is_ignored_on_reload(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        first_id = self.add(devices, label="First", host="192.168.1.10")
        second_id = self.add(devices, label="Second", host="192.168.1.11")
        (self.root / first_id / "device.json").write_text(
            "{", encoding="utf8")

        reloaded = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        self.assertEqual(
            [row["device_id"] for row in reloaded.list_devices()],
            [second_id],
        )

    def test_atomic_write_failure_preserves_previous_state(self):
        devices = WindowsDevices(
            self.root, probe=FakeProbe(metrics(cpu=1)),
            wall_clock=self.wall_clock)
        device_id = self.add(devices)
        before = devices.check(device_id)
        self.clock[0] += 10
        with patch("board.edge.windows_devices.os.replace",
                   side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                devices.check(device_id)
        self.assertEqual(devices.list_devices()[0], before)
        self.assertEqual(
            [path.name for path in (self.root / device_id).glob(".device-*.tmp")],
            [],
        )
        reloaded = WindowsDevices(
            self.root, probe=FakeProbe(), wall_clock=self.wall_clock)
        self.assertEqual(reloaded.list_devices()[0], before)

    def test_flat_import_supports_injected_probe(self):
        module_path = (
            Path(__file__).resolve().parents[1] / "board" / "edge"
            / "windows_devices.py")
        with patch.dict(sys.modules):
            sys.path.insert(0, str(module_path.parent))
            try:
                spec = importlib.util.spec_from_file_location(
                    "windows_devices_flat_test", module_path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            finally:
                sys.path.pop(0)
            self.assertEqual(module.__package__, "")
            devices = module.WindowsDevices(
                self.root, probe=FakeProbe(metrics()),
                wall_clock=self.wall_clock)
            device_id = self.add(devices)
            self.assertTrue(re.fullmatch(r"win-[0-9a-f]{8}", device_id))
            self.assertEqual(devices.check(device_id)["error"], "")


if __name__ == "__main__":
    unittest.main()

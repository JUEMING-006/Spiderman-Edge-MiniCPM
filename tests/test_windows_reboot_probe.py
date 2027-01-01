"""Offline tests for the bounded board-side Windows reboot probe."""
import json
from io import StringIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from board.edge.windows_devices import WindowsDevices
from tools import windows_reboot_probe as probe


DEVICE_ID = "win-0123abcd"
SENSITIVE = "192.168.123.45 private-label certificate-secret"


class Clock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeDevices:
    def __init__(self, rows, check_result, *, on_check=None):
        self.rows = list(rows)
        self.check_result = check_result
        self.on_check = on_check
        self.checks = []

    def list_devices(self):
        return list(self.rows)

    def check(self, device_id):
        self.checks.append(device_id)
        if self.on_check is not None:
            self.on_check(self)
        result = self.check_result
        return result(self) if callable(result) else result


def row(**overrides):
    value = {
        "device_id": DEVICE_ID,
        "label": "private-label",
        "host": "192.168.123.45",
        "port": 5986,
        "certificate": "certificate-secret",
        "checked_at_ms": 1000,
        "attempt_at_ms": 1100,
        "error": "",
        "metrics": {
            "cpu_percent": 12.5,
            "memory_percent": 33.0,
            "disk_percent": 44.5,
            "boot_ms": 900,
            "secret": "private-label",
        },
    }
    value.update(overrides)
    return value


def invoke(devices, *extra, clock=None):
    clock = clock or Clock()
    output = StringIO()
    code = probe.main(
        [DEVICE_ID, "--duration", "5", "--interval", "2", *extra],
        devices_factory=lambda root: devices,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        output=output,
    )
    lines = [json.loads(line) for line in output.getvalue().splitlines()]
    return code, lines, clock, output.getvalue()


class WindowsRebootProbeTests(unittest.TestCase):
    def test_cli_defaults_match_board_contract(self):
        args = probe._parser().parse_args([DEVICE_ID])
        self.assertEqual(args.device_id, DEVICE_ID)
        self.assertEqual(
            args.app_dir, "/maixapp/apps/spiderman_edge"
        )
        self.assertEqual(
            args.root, "/root/.spiderman-edge/security-lan/windows"
        )
        self.assertEqual(args.duration, 1200.0)
        self.assertEqual(args.interval, 30.0)

    def test_bounded_checks_emit_only_whitelisted_fields(self):
        devices = FakeDevices([row()], row(error="private-error"))
        code, lines, clock, raw = invoke(devices)

        self.assertEqual(code, 0)
        self.assertEqual(devices.checks, [DEVICE_ID] * 3)
        self.assertEqual(clock.sleeps, [2.0, 2.0, 1.0])
        self.assertEqual(
            [line["event"] for line in lines],
            ["start", "check", "check", "check", "expired"],
        )
        allowed = {
            "event", "checked_at_ms", "attempt_at_ms", "error", "metrics"
        }
        for line in lines:
            self.assertLessEqual(set(line), allowed)
        sample = lines[1]
        self.assertEqual(
            set(sample["metrics"]),
            {"cpu_percent", "memory_percent", "disk_percent", "boot_ms"},
        )
        self.assertEqual(sample["error"], "invalid")
        self.assertEqual(sample["checked_at_ms"], 1000)
        self.assertEqual(sample["attempt_at_ms"], 1100)
        for secret in (DEVICE_ID, SENSITIVE, "private-error"):
            self.assertNotIn(secret, raw)

    def test_missing_device_never_checks(self):
        devices = FakeDevices([], row())
        code, lines, clock, raw = invoke(devices)

        self.assertEqual(code, 1)
        self.assertEqual(devices.checks, [])
        self.assertEqual(lines, [{"event": "missing"}])
        self.assertEqual(clock.sleeps, [])
        self.assertNotIn(DEVICE_ID, raw)

    def test_revocation_during_check_exits_immediately(self):
        def revoke(devices):
            devices.rows.clear()

        devices = FakeDevices(
            [row()], None, on_check=revoke
        )
        code, lines, clock, _ = invoke(devices)

        self.assertEqual(code, 0)
        self.assertEqual(devices.checks, [DEVICE_ID])
        self.assertEqual(
            [line["event"] for line in lines], ["start", "removed"]
        )
        self.assertEqual(clock.sleeps, [])

    def test_revocation_between_checks_exits_without_sleeping_again(self):
        clock = Clock()
        devices = FakeDevices([row()], row())
        output = StringIO()
        original_sleep = clock.sleep

        def sleep_then_remove(seconds):
            original_sleep(seconds)
            devices.rows.clear()

        code = probe.main(
            [DEVICE_ID, "--duration", "5", "--interval", "2"],
            devices_factory=lambda root: devices,
            monotonic=clock.monotonic,
            sleep=sleep_then_remove,
            output=output,
        )
        lines = [
            json.loads(line) for line in output.getvalue().splitlines()
        ]
        self.assertEqual(code, 0)
        self.assertEqual(
            [line["event"] for line in lines], ["start", "check", "removed"]
        )

    def test_exception_text_is_never_emitted(self):
        def fail(_devices):
            raise RuntimeError(SENSITIVE)

        devices = FakeDevices([row()], fail)
        code, lines, _, raw = invoke(devices)

        self.assertEqual(code, 1)
        self.assertEqual(lines[-1], {"event": "error", "error": "invalid"})
        self.assertNotIn(SENSITIVE, raw)

    def test_probe_failure_keeps_last_success_time_and_metrics(self):
        class ProbeError(Exception):
            code = "unreachable"

        calls = []

        def synthetic_probe(*_args):
            calls.append(True)
            if len(calls) == 1:
                return {
                    "cpu_percent": 12.5,
                    "memory_percent": 33.0,
                    "disk_percent": 44.5,
                    "boot_ms": 900,
                }
            raise ProbeError()

        with TemporaryDirectory() as temp:
            base = Path(temp)
            pem = []
            for name in ("server.pem", "client.pem", "client.key"):
                path = base / name
                path.write_bytes(b"synthetic fixture")
                pem.append(path)
            wall = [1_700_000_000.0]
            devices = WindowsDevices(
                base / "windows",
                probe=synthetic_probe,
                wall_clock=lambda: wall[0],
            )
            device_id = devices.add(
                "Studio PC", "192.168.10.20", 5986, *pem
            )
            clock = Clock()

            def advance_wall(seconds):
                clock.sleep(seconds)
                wall[0] += 10

            output = StringIO()
            code = probe.main(
                [device_id, "--duration", "2", "--interval", "1"],
                devices_factory=lambda _root: devices,
                monotonic=clock.monotonic,
                sleep=advance_wall,
                output=output,
            )
        lines = [
            json.loads(line) for line in output.getvalue().splitlines()
        ]
        self.assertEqual(code, 0)
        success, failed = lines[1], lines[2]
        self.assertEqual(success["error"], "")
        self.assertEqual(failed["error"], "unreachable")
        self.assertEqual(failed["checked_at_ms"], success["checked_at_ms"])
        self.assertGreater(failed["attempt_at_ms"], success["attempt_at_ms"])
        self.assertEqual(failed["metrics"], success["metrics"])

    def test_flat_cli_loads_windows_devices_from_app_dir(self):
        module = (
            "class WindowsDevices:\n"
            "    def __init__(self, root):\n"
            "        self.root = root\n"
            "    def list_devices(self):\n"
            f"        return [{{'device_id': {DEVICE_ID!r}}}]\n"
            "    def check(self, device_id):\n"
            "        return {'device_id': device_id, 'label': 'private-label',"
            " 'host': '192.168.123.45', 'checked_at_ms': 1000,"
            " 'attempt_at_ms': 1100, 'error': '',"
            " 'metrics': {'cpu_percent': 12.5, 'boot_ms': 900}}\n"
        )
        with TemporaryDirectory() as temp:
            app_dir = Path(temp) / "app"
            app_dir.mkdir()
            (app_dir / "windows_devices.py").write_text(
                module, encoding="utf-8"
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(Path(probe.__file__).resolve()),
                    DEVICE_ID,
                    "--app-dir",
                    str(app_dir),
                    "--root",
                    str(Path(temp) / "private"),
                    "--duration",
                    "0.04",
                    "--interval",
                    "0.02",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = [
            json.loads(line) for line in completed.stdout.splitlines()
        ]
        self.assertEqual(lines[0]["event"], "start")
        self.assertGreaterEqual(
            sum(line["event"] == "check" for line in lines), 1
        )
        self.assertEqual(lines[-1]["event"], "expired")
        for line in lines:
            self.assertLessEqual(
                set(line),
                {"event", "checked_at_ms", "attempt_at_ms", "error", "metrics"},
            )
        self.assertNotIn(DEVICE_ID, completed.stdout)
        self.assertNotIn(SENSITIVE, completed.stdout)


if __name__ == "__main__":
    unittest.main()

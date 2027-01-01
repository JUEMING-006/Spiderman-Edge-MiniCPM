"""Offline CLI acceptance for the Windows reboot trial."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import windows_reboot as reboot


DEVICE = "win-0123abcd"
RUN = "0123456789abcdef01234567"
OLD_BOOT = 1_699_999_000_000
NEW_BOOT = 1_700_100_000_000
PASS_CODE = "boot-change-and-autonomous-samples-confirmed"


def sample(boot, attempt, *, error="", checked=None):
    return {
        "event": "check",
        "attempt_at_ms": attempt,
        "checked_at_ms": attempt + 500 if checked is None else checked,
        "error": error,
        "metrics": {
            "boot_ms": boot,
            "cpu_percent": 12.5,
            "memory_percent": 33.0,
            "disk_percent": 44.5,
        },
    }


class WindowsRebootCliTests(unittest.TestCase):
    def invoke(self, root, action, *, now_ms, status, response):
        output = io.StringIO()
        with patch.object(reboot, "LOCAL", root), \
                patch.object(reboot, "exchange", return_value=response) as exchange, \
                patch.object(
                    reboot.subprocess,
                    "check_output",
                    return_value=json.dumps(status).encode("ascii"),
                ) as check_output, \
                patch.object(
                    reboot.subprocess,
                    "Popen",
                    side_effect=AssertionError("real process or device access"),
                ) as popen, \
                patch.object(
                    reboot.subprocess,
                    "run",
                    side_effect=AssertionError("real process or device access"),
                ) as run, \
                patch(
                    "socket.socket",
                    side_effect=AssertionError("real network access"),
                ) as socket_ctor, \
                patch.object(
                    reboot.time,
                    "time_ns",
                    return_value=now_ms * 1_000_000,
                ), \
                patch.object(
                    reboot.time,
                    "time",
                    return_value=now_ms / 1000,
                ), \
                patch("secrets.token_hex", return_value=RUN), \
                patch.object(sys, "argv", ["windows_reboot", action]), \
                redirect_stdout(output):
            try:
                reboot.main()
                error = None
            except SystemExit as exc:
                error = exc.code

        check_output.assert_called_once_with(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                reboot.LOCAL_STATUS,
            ],
            timeout=20,
            stderr=subprocess.DEVNULL,
        )
        popen.assert_not_called()
        run.assert_not_called()
        socket_ctor.assert_not_called()
        return output.getvalue(), error, exchange

    def write_device(self, root):
        root.mkdir(parents=True, exist_ok=True)
        (root / "device.json").write_text(
            json.dumps({"device_id": DEVICE}),
            encoding="ascii",
        )

    def test_start_and_verify_confirm_two_new_checks_after_reboot(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_device(root)
            start_ms = 1_700_000_000_000
            first = sample(OLD_BOOT, start_ms - 1000)
            start_status = {"boot": OLD_BOOT, "agents": 0, "ready": True}
            start_response = {
                "run": RUN,
                "epoch": start_ms / 1000,
                "events": [{"event": "start"}, first],
            }

            output, error, exchange = self.invoke(
                root,
                "start",
                now_ms=start_ms,
                status=start_status,
                response=start_response,
            )

            self.assertIsNone(error)
            self.assertEqual(
                output,
                "Baseline saved. Observer runs on board for 20 minutes.\n",
            )
            baseline = json.loads(
                (root / "baseline.json").read_text(encoding="ascii")
            )
            self.assertEqual(
                baseline,
                {
                    "boot": OLD_BOOT,
                    "started": start_ms - 5000,
                    "run": RUN,
                    "first": first,
                },
            )
            exchange.assert_called_once_with(
                {
                    "action": "start",
                    "device": DEVICE,
                    "run": RUN,
                    "entered": start_ms,
                    "boot": OLD_BOOT,
                },
                reboot.BOARD,
            )

            verify_ms = NEW_BOOT + 100_000
            events = [
                {"event": "start"},
                first,
                sample(NEW_BOOT, NEW_BOOT + 20_000),
                sample(NEW_BOOT, NEW_BOOT + 40_000),
            ]
            verify_response = {
                "run": RUN,
                "epoch": verify_ms / 1000,
                "events": events,
            }
            output, error, exchange = self.invoke(
                root,
                "verify",
                now_ms=verify_ms,
                status={"boot": NEW_BOOT, "agents": 0, "ready": True},
                response=verify_response,
            )

            self.assertIsNone(error)
            self.assertEqual(
                output,
                PASS_CODE
                + "\nNo project PC agent observed at either endpoint. "
                + "Confirm the reboot procedure separately.\n",
            )
            exchange.assert_called_once_with(
                {"action": "verify", "device": DEVICE, "run": RUN},
                reboot.BOARD,
            )

    def test_verify_rejects_expired_cached_metrics(self):
        stale_rows = (
            sample(
                OLD_BOOT,
                NEW_BOOT + 40_000,
                checked=NEW_BOOT + 20_500,
                error="unreachable",
            ),
            sample(OLD_BOOT, NEW_BOOT + 40_000),
        )
        for cached in stale_rows:
            with self.subTest(cached=cached), TemporaryDirectory() as folder:
                root = Path(folder)
                self.write_device(root)
                baseline_start = OLD_BOOT + 10_000
                first = sample(OLD_BOOT, baseline_start + 1000)
                baseline = {
                    "boot": OLD_BOOT,
                    "started": baseline_start,
                    "run": RUN,
                    "first": first,
                }
                (root / "baseline.json").write_text(
                    json.dumps(baseline),
                    encoding="ascii",
                )
                verify_ms = NEW_BOOT + 100_000
                events = [
                    {"event": "start"},
                    first,
                    sample(NEW_BOOT, NEW_BOOT + 20_000),
                    cached,
                ]

                output, error, exchange = self.invoke(
                    root,
                    "verify",
                    now_ms=verify_ms,
                    status={"boot": NEW_BOOT, "agents": 0, "ready": True},
                    response={
                        "run": RUN,
                        "epoch": verify_ms / 1000,
                        "events": events,
                    },
                )

                self.assertEqual(error, "insufficient-independent-samples")
                self.assertEqual(output, "")
                exchange.assert_called_once_with(
                    {"action": "verify", "device": DEVICE, "run": RUN},
                    reboot.BOARD,
                )

    def test_failed_baseline_stays_pending_and_blocks_verify(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_device(root)
            start_ms = 1_700_000_000_000
            failed = sample(OLD_BOOT, start_ms - 1000, error="unreachable")

            output, error, exchange = self.invoke(
                root,
                "start",
                now_ms=start_ms,
                status={"boot": OLD_BOOT, "agents": 0, "ready": True},
                response={
                    "run": RUN,
                    "epoch": start_ms / 1000,
                    "events": [{"event": "start"}, failed],
                },
            )

            self.assertEqual(error, "Missing complete first sample. Do not reboot.")
            self.assertEqual(output, "")
            exchange.assert_called_once()
            pending = json.loads(
                (root / "baseline.json").read_text(encoding="ascii")
            )
            self.assertEqual(pending, {"run": RUN, "pending": True})

            verify_ms = NEW_BOOT + 100_000
            output, error, exchange = self.invoke(
                root,
                "verify",
                now_ms=verify_ms,
                status={"boot": NEW_BOOT, "agents": 0, "ready": True},
                response={"run": RUN, "epoch": verify_ms / 1000, "events": []},
            )

            self.assertEqual(error, "Baseline not confirmed. Do not reboot.")
            self.assertEqual(output, "")
            exchange.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""No SSH or Windows service changes. Exercise the before/after evidence rules."""
import unittest
from subprocess import TimeoutExpired
from unittest.mock import patch
from tools.windows_reboot import assess, complete, BOARD
from tools.windows_usb_trial import REMOTE, exchange


def sample(boot, attempt):
    return dict(event="check", checked_at_ms=attempt+500, attempt_at_ms=attempt, error="",
                metrics=dict(boot_ms=boot, cpu_percent=12, memory_percent=45, disk_percent=34))


class RebootEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.first = sample(100000, 200000)
        self.state = dict(first=self.first, boot=100000, started=180000)
        self.events = [dict(event="start"), self.first,
                       dict(self.first, error="unreachable", attempt_at_ms=220000),
                       sample(300000, 380000), sample(300000, 401000)]
        self.pass_code = "boot-change-and-autonomous-samples-confirmed"

    def test_live_before_and_two_samples_before_reader(self):
        self.assertEqual(assess(self.events, self.state, 300000, 410000), self.pass_code)
        self.assertNotEqual(assess(self.events, self.state, 300000, 400000), self.pass_code)

    def test_no_reboot_stale_failed_replayed_or_mixed_run(self):
        self.assertNotEqual(assess(self.events, self.state, 100000, 410000), self.pass_code)
        for last in (self.first, self.events[-2], dict(self.events[-1], error="denied"),
                     sample(100000, 401000), dict(event="removed"), dict(event="start")):
            with self.subTest(last=last):
                self.assertNotEqual(assess(self.events[:-1]+[last], self.state, 300000, 410000),
                                    self.pass_code)
        self.assertNotEqual(assess(self.events, dict(self.state, first=sample(100000, 210000)),
                                   300000, 410000), self.pass_code)

    def test_incomplete_or_time_reversed_samples(self):
        valid = self.events[-1]
        for metric in valid["metrics"]:
            self.assertFalse(complete(dict(valid, metrics={**valid["metrics"], metric: None}),
                                      300000, 300000, 410000))
        self.assertFalse(complete(dict(valid, attempt_at_ms=405000), 300000, 300000, 410000))

    def test_board_programs_compile(self):
        for script in (BOARD, REMOTE):
            compile(script, "remote", "exec")

    def test_pinned_ssh_timeout_is_redacted(self):
        with patch("tools.windows_usb_trial.connection", return_value=(
                "fixture", ["ssh", "root@192.168.123.8"], {})), \
                patch("tools.windows_usb_trial.usb", return_value=("192.168.123.8", "192.168.123.7")), \
                patch("tools.windows_usb_trial.subprocess.run",
                      side_effect=TimeoutExpired("private-command", 240)) as run, \
                self.assertRaises(SystemExit) as error:
            exchange({"action": "identity"})
        self.assertNotIn("private-command", str(error.exception))
        self.assertEqual(run.call_args.args[0][1:4], ["-b", "192.168.123.7", "root@192.168.123.8"])

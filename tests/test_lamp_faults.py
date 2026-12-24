import unittest
from unittest.mock import patch

from spiderman.mocks.lamp_faults import exercise_faults
from spiderman.notifications.feishu import FeishuReplay


class LampFaultTests(unittest.TestCase):
    def test_deterministic_anonymous_rechecks(self):
        report = exercise_faults()
        self.assertEqual(report, exercise_faults())
        self.assertEqual(set(report), {"mode", "passed", "cases"})
        self.assertEqual(report["mode"], "synthetic")
        self.assertIs(report["passed"], True)
        expected = {
            "stale_frame": ("capture_unavailable", 0, 0),
            "wrong_source": ("capture_unavailable", 0, 0),
            "device_offline": ("capture_unavailable", 0, 0),
            "model_timeout": ("timeout", 1, 1),
            "duplicate_callback": ("duplicate_ignored", 1, 1),
        }
        self.assertEqual(report["cases"].keys(), expected.keys())
        for fault, (outcome, models, observations) in expected.items():
            with self.subTest(fault=fault):
                self.assertEqual(report["cases"][fault], {
                    "passed": True, "state": "awaiting_verification", "outcome": outcome,
                    "capture_calls": 1, "model_calls": models, "reply_calls": 1,
                    "new_evidence": observations,
                })

    def test_lost_reservation_fails_the_exercise(self):
        with patch.object(FeishuReplay, "_reserve", return_value=True):
            report = exercise_faults()
        self.assertIs(report["passed"], False)
        duplicate = report["cases"]["duplicate_callback"]
        self.assertIs(duplicate["passed"], False)
        self.assertEqual(duplicate["outcome"], "duplicate_processed")
        for key in ("capture_calls", "model_calls", "reply_calls", "new_evidence"):
            self.assertEqual(duplicate[key], 2)

"""Sanitized board/LAN-web metrics. No real device values are required."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import threading
import unittest

from board.edge.telemetry import Metrics


class Clock:
    def __init__(self):
        self.now = 10.0

    def __call__(self):
        return self.now


class MetricsTests(unittest.TestCase):
    def test_stages_are_once_only_and_missing_values_stay_missing(self):
        clock = Clock()
        m = Metrics(clock=clock)
        clock.now = 10.25
        m.mark("feishu_sdk")
        clock.now = 11.5
        m.mark("feishu_sdk")
        m.mark("web_ready", at=12.0)
        snap = m.snapshot()
        self.assertEqual(snap["stages_ms"], {"feishu_sdk": 250.0, "web_ready": 2000.0})
        self.assertNotIn("first_frame", snap["stages_ms"])
        self.assertEqual(snap["counters"], {})

    def test_counters_and_timers_aggregate_without_sample_lists(self):
        m = Metrics(clock=lambda: 0.0)
        m.count("frames_served")
        m.count("frames_served", 4)
        for value in (10, 20.5, 9.5):
            m.observe("first_frame", value)
        snap = m.snapshot()
        self.assertEqual(snap["counters"], {"frames_served": 5})
        self.assertEqual(snap["timers"]["first_frame"],
                         {"count": 3, "last_ms": 9.5, "min_ms": 9.5, "max_ms": 20.5, "mean_ms": 13.3})

    def test_names_and_values_cannot_carry_identifiers_or_free_text(self):
        m = Metrics(clock=lambda: 0.0)
        for bad in ("", "A", "has space", "https://x", "用户", "a" * 41, 3, None):
            with self.assertRaises(ValueError):
                m.count(bad)
        for bad in (float("nan"), float("inf"), "12", True, None):
            with self.assertRaises(ValueError):
                m.observe("frame_ms", bad)
        with self.assertRaises(ValueError):
            m.count("frames", -1)
        with self.assertRaises(ValueError):
            m.observe("bad name", 1)

    def test_write_is_atomic_private_and_contains_only_numeric_data(self):
        m = Metrics(clock=lambda: 0.0)
        m.mark("web_ready", at=0.5)
        m.count("photos")
        m.observe("frame_ms", 12.34)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.json"
            self.assertTrue(m.write(path))
            data = json.loads(path.read_text("ascii"))
            self.assertEqual(data["counters"], {"photos": 1})
            self.assertEqual(data["timers"]["frame_ms"]["count"], 1)
            text = path.read_text("ascii")
            for possible_secret in ("ou_", "http", "chat", "token"):
                self.assertNotIn(possible_secret, text)
            if __import__("os").name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            # replacing an existing file also succeeds
            m.count("photos")
            self.assertTrue(m.write(path))
            self.assertEqual(json.loads(path.read_text("ascii"))["counters"], {"photos": 2})

    def test_concurrent_updates_do_not_lose_counts(self):
        m = Metrics(clock=lambda: 0.0)
        def worker():
            for _ in range(200):
                m.count("frames")
                m.observe("frame_ms", 1.0)
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        snap = m.snapshot()
        self.assertEqual(snap["counters"]["frames"], 800)
        self.assertEqual(snap["timers"]["frame_ms"]["count"], 800)


if __name__ == "__main__":
    unittest.main()

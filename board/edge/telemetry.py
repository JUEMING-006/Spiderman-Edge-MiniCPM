"""Sanitized local timings and counters for the LAN web center and board app.

Only numeric measurements under fixed, lower-case ASCII names are accepted.
No identifiers, URLs, messages, photos, audio or invitation values can be stored.
Missing measurements stay missing; they are never reported as zero.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import threading
import time


NAME_MAX = 40
_ALLOWED = set("abcdefghijklmnopqrstuvwxyz0123456789_.-")


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= NAME_MAX
            or any(ch not in _ALLOWED for ch in value)):
        raise ValueError("invalid metric name")
    return value


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise ValueError("metric value must be finite")
    if value in (float("inf"), float("-inf")):
        raise ValueError("metric value must be finite")
    return value


class Metrics:
    """Bounded per-name aggregates: no unbounded sample lists and no free text."""

    def __init__(self, *, clock=time.monotonic, started=None):
        self.clock = clock
        self.started = clock() if started is None else _number(started)
        self.lock = threading.Lock()
        self.stages = {}
        self.counters = {}
        self.timers = {}
        self._next_sample = self.started
        self._resources = {}

    def sample_resources(self, proc=Path("/proc")):
        """One main-loop sample per minute. No identifiers or raw proc data."""
        now = self.clock()
        if now < self._next_sample:
            return
        self._next_sample = now + 60
        values = {}
        for path, fields in (
            ("self/status", (("rss_kib", rb"^VmRSS:\s+(\d+)\s+kB"),
                             ("threads", rb"^Threads:\s+(\d+)"))),
            ("meminfo", (("available_kib", rb"^MemAvailable:\s+(\d+)\s+kB"),)),
            ("ax_proc/mem_cmm_info", (("cmm_free_kib", rb"remain=(\d+)KB"),)),
        ):
            try:
                with (proc / path).open("rb") as handle:
                    data = handle.read(16384)
                for name, pattern in fields:
                    match = re.search(pattern, data, re.M)
                    if match:
                        values[name] = int(match[1])
            except (OSError, ValueError):
                continue
        try:
            with os.scandir(proc / "self/fd") as entries:
                values["fds"] = sum(1 for _ in entries)
        except OSError:
            pass
        with self.lock:
            for name, value in values.items():
                item = self._resources.setdefault(name, dict(
                    first=value, min=value, max=value, count=0))
                item["count"] += 1
                item["last"] = value
                item["min"] = min(item["min"], value)
                item["max"] = max(item["max"], value)

    def mark(self, name, *, at=None):
        """Record elapsed milliseconds once for a startup/lifecycle stage."""
        name = _name(name)
        moment = self.clock() if at is None else _number(at)
        with self.lock:
            if name not in self.stages:
                self.stages[name] = round(max(0.0, (moment - self.started) * 1000), 1)

    def count(self, name, delta=1):
        name = _name(name)
        if isinstance(delta, bool) or not isinstance(delta, int) or delta < 0:
            raise ValueError("counter delta must be a non-negative integer")
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + delta

    def observe(self, name, milliseconds):
        name = _name(name)
        value = max(0.0, float(_number(milliseconds)))
        with self.lock:
            item = self.timers.get(name)
            if item is None:
                self.timers[name] = dict(count=1, sum=value, last=value, low=value, high=value)
            else:
                item["count"] += 1
                item["sum"] += value
                item["last"] = value
                item["low"] = min(item["low"], value)
                item["high"] = max(item["high"], value)

    def snapshot(self):
        with self.lock:
            stages = dict(sorted(self.stages.items()))
            counters = dict(sorted(self.counters.items()))
            timers = {}
            for name, item in sorted(self.timers.items()):
                count = item["count"]
                timers[name] = {
                    "count": count,
                    "last_ms": round(item["last"], 1),
                    "min_ms": round(item["low"], 1),
                    "max_ms": round(item["high"], 1),
                    "mean_ms": round(item["sum"] / count, 1),
                }
            resources = {name: dict(item) for name, item in self._resources.items()}
        report = {"version": 1, "stages_ms": stages, "counters": counters, "timers": timers}
        if resources:
            report["resources"] = resources
        return report

    def write(self, path):
        """Atomically replace the local metrics file with mode 0600."""
        path = Path(path)
        data = json.dumps(self.snapshot(), ensure_ascii=True, separators=(",", ":")).encode("ascii")
        tmp = None
        try:
            with NamedTemporaryFile("wb", dir=path.parent, delete=False) as f:
                tmp = Path(f.name)
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
            return True
        except OSError:
            return False
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

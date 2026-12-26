"""Isolated keyword-listener lifecycle tests.

The production runtime must not keep Maix-Speech's native decoder in the UI
process. These tests use a deterministic process double so they do not touch a
microphone and do not depend on wall-clock races.
"""
from __future__ import annotations

import ast
from collections import deque
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from board.edge.speech_wake import MaixSpeechRuntime, SpeechConfig
from tools.install_edge import FILES


class ForbiddenSpeech:
    calls = 0

    def __init__(self, *_args, **_kwargs):
        type(self).calls += 1
        raise AssertionError("native KWS must run in the isolated worker")


class FakeNN:
    Speech = ForbiddenSpeech

    class SpeechDevice:
        DEVICE_MIC = "mic"

    class SpeechDecoder:
        DECODER_KWS = "kws"


class FakeKwsProcess:
    """Small process-shaped double implementing the worker protocol."""

    def __init__(self, messages=(), stop_results=(True,)):
        self.messages = Queue()
        for message in messages:
            self.messages.put(message)
        self.stop_results = deque(stop_results)
        self.stop_calls = 0
        self.started = False
        self.stop_entered = threading.Event()
        self.stop_gate = None

    def start(self):
        self.started = True
        return True

    def receive(self, timeout):
        try:
            return self.messages.get(timeout=timeout)
        except Empty:
            return None

    def feed(self, kind, value=None):
        self.messages.put((kind, value))

    def stop(self, timeout=None):
        self.stop_calls += 1
        self.stop_entered.set()
        if self.stop_gate is not None:
            self.stop_gate.wait(timeout if timeout is not None else 2)
        if self.stop_results:
            return self.stop_results.popleft()
        return True


class IsolatedKwsProcessTests(unittest.TestCase):
    def make_runtime(self, worker):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        kws = root / "am.mud"
        kws.write_bytes(b"fixture")
        sense = root / "model.mud"
        sense.write_bytes(b"fixture")
        return MaixSpeechRuntime(
            FakeNN,
            config=SpeechConfig(
                kws_model=str(kws),
                sensevoice_model=str(sense),
                resource_wait_ms=500,
            ),
            isolated_kws=True,
            kws_process_factory=lambda: worker,
        )

    def wait_for(self, runtime, kind, timeout=2.0):
        deadline = time.monotonic() + timeout
        events = []
        while time.monotonic() < deadline:
            events.extend(runtime.drain())
            if any(item[0] == kind for item in events):
                return events
            time.sleep(0.005)
        self.fail(
            f"runtime did not emit {kind}: "
            f"state={runtime.view()} events={events}"
        )

    def test_ready_comes_from_worker_without_opening_native_kws_in_parent(self):
        worker = FakeKwsProcess([("ready", None)])
        runtime = self.make_runtime(worker)
        try:
            self.assertTrue(runtime.start())
            self.assertIn(("ready", ""), self.wait_for(runtime, "ready"))
            self.assertEqual(runtime.view()["state"], "idle")
            self.assertTrue(worker.started)
            self.assertEqual(ForbiddenSpeech.calls, 0)
        finally:
            self.assertTrue(runtime.stop())
        self.assertGreaterEqual(worker.stop_calls, 1)

    def test_hit_waits_for_worker_release_before_waiting_for_resources(self):
        worker = FakeKwsProcess(
            [("ready", None), ("score", 0.95)],
            stop_results=(True, True),
        )
        worker.stop_gate = threading.Event()
        runtime = self.make_runtime(worker)
        try:
            self.assertTrue(runtime.start())
            self.wait_for(runtime, "ready")
            self.assertTrue(worker.stop_entered.wait(1))
            self.assertEqual(runtime.view()["state"], "idle")
            self.assertNotIn("woke", [kind for kind, _ in runtime.drain()])
            worker.stop_gate.set()
            self.assertIn(("woke", ""), self.wait_for(runtime, "woke"))
            self.assertEqual(runtime.view()["state"], "waiting_resource")
        finally:
            self.assertTrue(runtime.stop())

    def test_worker_eof_fails_closed_and_never_announces_wake(self):
        worker = FakeKwsProcess(
            [("ready", None), ("eof", None)],
            stop_results=(True, True),
        )
        runtime = self.make_runtime(worker)
        try:
            self.assertTrue(runtime.start())
            events = self.wait_for(runtime, "failed")
            self.assertNotIn("woke", [kind for kind, _ in events])
            view = runtime.view()
            self.assertEqual(view["state"], "failed")
            self.assertTrue(view["code"])
        finally:
            self.assertTrue(runtime.stop())

    def test_stop_failure_keeps_worker_owned_until_retry_confirms_release(self):
        worker = FakeKwsProcess(
            [("ready", None)],
            stop_results=(False, True),
        )
        runtime = self.make_runtime(worker)
        self.assertTrue(runtime.start())
        self.wait_for(runtime, "ready")
        self.assertFalse(runtime.stop(timeout_s=2))
        self.assertEqual(runtime.view()["state"], "release_required")
        self.assertEqual(runtime.view()["code"], "microphone_release_failed")
        self.assertTrue(runtime.stop(timeout_s=2))
        self.assertEqual(runtime.view()["state"], "stopped")
        self.assertGreaterEqual(worker.stop_calls, 2)

    def test_release_failure_prevents_restart_before_a_successful_retry(self):
        worker = FakeKwsProcess(
            [("ready", None)],
            stop_results=(False, True),
        )
        runtime = self.make_runtime(worker)
        self.assertTrue(runtime.start())
        self.wait_for(runtime, "ready")
        self.assertFalse(runtime.stop(timeout_s=2))
        self.assertFalse(runtime.start())
        self.assertEqual(runtime.view()["state"], "release_required")
        self.assertTrue(runtime.stop(timeout_s=2))
        self.assertEqual(runtime.view()["state"], "stopped")

    def test_release_worker_is_packaged_and_main_enables_isolation(self):
        self.assertEqual(
            FILES.get("kws_worker.py"),
            "board/edge/kws_worker.py",
        )
        self.assertTrue(Path("board/edge/kws_worker.py").is_file())
        tree = ast.parse(Path("board/edge/main.py").read_text("utf-8"))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "MaixSpeechRuntime"
        ]
        self.assertTrue(calls)
        self.assertTrue(
            any(
                keyword.arg == "isolated_kws"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for call in calls
                for keyword in call.keywords
            )
        )


if __name__ == "__main__":
    unittest.main()

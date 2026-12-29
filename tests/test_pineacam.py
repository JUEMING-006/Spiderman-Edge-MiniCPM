"""Exercise the board producer and host consumer with no camera or SSH connection."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from board.pineacam import main as board
from spiderman.device_adapter.pineacam import PineaCAM, SSHCapture


SOURCE = "simulated-pineacam"
JPEG = b"\xff\xd8\xff\xe0synthetic\xff\xd9"  # Transport fixture only.


class CaptureTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.busy = Path(directory) / "busy"
        self.enterContext(patch.object(board, "BUSY", self.busy))
        self.maix = Mock()
        self.enterContext(patch.dict("sys.modules", {"maix": self.maix}))
        self.camera = self.maix.camera.Camera.return_value
        self.camera.is_closed.return_value = True
        self.image = self.camera.read.return_value
        self.image.to_jpeg.return_value.to_bytes.return_value = JPEG

    def run_board(self, task_id):
        data = board.capture(task_id, SOURCE)
        self.assertFalse(self.busy.exists())
        return json.dumps(data).encode()

    def test_native_and_python_logs_cannot_pollute_the_frame_stream(self):
        # Run in a child because the standalone board command redirects fd 1.
        driver = """
import os, sys
from pathlib import Path
from unittest.mock import Mock
from board.pineacam import main as board
board.BUSY = Path(sys.argv.pop())
board.SOURCE = board.BUSY.with_name("source_id.txt")
camera = Mock()
sys.modules["maix"] = Mock(camera=camera)
def read(**kwargs):
    print("python_log")
    os.write(1, b"native_log")
    image = Mock()
    image.to_jpeg.return_value.to_bytes.return_value = bytes.fromhex("ffd8ffe00002ffd9")
    return image
camera.Camera.return_value.read.side_effect = read
board.main()
"""
        self.busy.with_name("source_id.txt").write_text(SOURCE, encoding="ascii")
        result = subprocess.run(
            [sys.executable, "-c", driver, "cli", str(self.busy)], capture_output=True, check=True,
        )
        self.assertIn(b"native_log", result.stderr)
        self.assertIn(b"python_log", result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        frame = PineaCAM(SOURCE, lambda task: result.stdout).capture("cli")
        self.assertEqual(frame.jpeg.hex(), "ffd8ffe00002ffd9")

    def test_independent_shots_preserve_board_time_and_release_before_return(self):
        def on_read(**kwargs):
            self.assertEqual(self.busy.read_text(), str(os.getpid()))
            return self.image

        self.camera.read.side_effect = on_read
        adapter = PineaCAM(SOURCE, self.run_board)
        with patch.object(board.time, "time_ns", side_effect=[1_000_123_456, 2_000_000_000]):
            first = adapter.capture("task-1")
            second = adapter.capture("task-2")
        self.assertEqual((first.observed_at_ms, second.observed_at_ms), (1000, 2000))
        self.assertEqual((first.source_id, first.task_id, first.jpeg), (SOURCE, "task-1", JPEG))
        self.assertNotEqual(first.evidence_id, second.evidence_id)
        self.assertNotIn("synthetic", repr(first))
        self.assertEqual(self.camera.mock_calls, [
            call.skip_frames(5), call.clear_buff(), call.read(block_ms=2000),
            call.read().to_jpeg(), call.read().to_jpeg().to_bytes(copy=True),
            call.close(), call.is_closed(),
        ] * 2)

    def test_does_not_take_over_or_clear_another_marker(self):
        self.busy.write_text("other")
        with self.assertRaises(FileExistsError):
            self.run_board("busy")
        self.assertEqual(self.busy.read_text(), "other")
        self.maix.camera.Camera.assert_not_called()
        self.busy.unlink()
        self.camera.close.side_effect = lambda: self.busy.write_text("new-owner")
        with self.assertRaisesRegex(OSError, "ownership"):
            board.capture("owner-change", SOURCE)
        self.assertEqual(self.busy.read_text(), "new-owner")

    def test_open_failure_and_timeout_allow_retry(self):
        self.maix.camera.Camera.side_effect = [OSError(), self.camera, self.camera]
        self.camera.read.side_effect = [None, self.image]
        adapter = PineaCAM(SOURCE, self.run_board)
        for task, error in [("open", OSError), ("timeout", TimeoutError)]:
            with self.assertRaises(error):
                adapter.capture(task)
            self.assertFalse(self.busy.exists())
        self.assertEqual(adapter.capture("retry").task_id, "retry")
        self.assertEqual(self.camera.close.call_count, 2)

    def test_encoding_and_close_failures_do_not_produce_a_frame(self):
        self.image.to_jpeg.side_effect = OSError()
        with self.assertRaises(OSError):
            self.run_board("encode")
        self.camera.close.assert_called_once()
        self.assertFalse(self.busy.exists())
        self.image.to_jpeg.side_effect = None
        self.camera.is_closed.return_value = False
        with self.assertRaises(OSError):
            self.run_board("close")
        self.assertFalse(self.busy.exists())

    def test_wrong_binding_or_bad_output_is_rejected(self):
        data = board.capture("expected", SOURCE)
        invalid = [
            {"version": "2"}, {"task_id": "old"}, {"source_id": "other"},
            {"evidence_id": ""}, {"observed_at_ms": True}, {"observed_at_ms": 0},
            {"jpeg_base64": "bad!"}, {"jpeg_base64": "bm90LWpwZWc="},
            {"extra": "untrusted"},
        ]
        payloads = [json.dumps(data | change).encode() for change in invalid]
        good = json.dumps(data).encode()
        payloads.extend([b"", good[:-1], good + good, b'{"version":"1",' + good[1:]])
        runner = Mock(side_effect=payloads)
        for index in range(len(payloads)):
            with self.subTest(index=index), self.assertRaises(ValueError):
                PineaCAM(SOURCE, runner).capture("expected")

    @patch("spiderman.device_adapter.pineacam.subprocess.run")
    def test_invalid_identifiers_are_rejected_before_any_io(self, run):
        for invalid in ["", "-option", "contains space", "a\n", "a" * 81]:
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                PineaCAM(SOURCE, SSHCapture("board")).capture(invalid)
            with self.assertRaises(ValueError):
                SSHCapture(invalid)("task")
            with self.assertRaises(ValueError):
                board.capture("task", invalid)
        run.assert_not_called()
        self.maix.camera.Camera.assert_not_called()

    @patch("spiderman.device_adapter.pineacam.subprocess.run")
    def test_one_shot_ssh_failure_never_reuses_previous_image(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, self.run_board("new")),
            subprocess.TimeoutExpired([], 20),
            subprocess.CalledProcessError(1, []),
        ]
        adapter = PineaCAM(SOURCE, SSHCapture("board"))
        self.assertEqual(adapter.capture("new").jpeg, JPEG)
        self.assertEqual(run.call_args.args[0][-4:], ["python3", "-B", "spiderman-pineacam/main.py", "new"])
        self.assertTrue(run.call_args.kwargs["check"])
        with self.assertRaises(TimeoutError):
            adapter.capture("timeout")
        with self.assertRaises(OSError):
            adapter.capture("offline")

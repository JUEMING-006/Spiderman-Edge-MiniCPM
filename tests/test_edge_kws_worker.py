"""Boundary tests for the isolated Maix-Speech keyword worker."""
from __future__ import annotations

from io import BytesIO
import os
from types import SimpleNamespace
import sys
import threading
import unittest

from board.edge.kws_worker import KwsProcess, serve


class _Speech:
    def __init__(self, path):
        self.path = path
        self.decoder = None
        self.released = False

    def init(self, device):
        self.device = device
        return 0

    def kws(self, words, gates, callback, similar):
        self.callback = callback
        return 0

    def run(self, frames):
        self.callback((0.2,), 1)
        return frames

    def dec_deinit(self, decoder):
        self.decoder = decoder
        return 0

    def deinit(self):
        self.released = True
        return 0


class _NN:
    Speech = _Speech

    class SpeechDevice:
        DEVICE_MIC = "mic"

    class SpeechDecoder:
        DECODER_KWS = "kws"


class WorkerProtocolTests(unittest.TestCase):
    def config(self):
        return SimpleNamespace(
            kws_model="/model.mud",
            keyword="xiao3 xun2",
            decoder_gate=0.1,
        )

    def test_worker_reports_ready_scores_and_releases_before_exit(self):
        stop = threading.Event()
        output = BytesIO()
        instance = []

        class FakeSpeech(_Speech):
            def __init__(self, path):
                super().__init__(path)
                instance.append(self)

            def run(self, frames):
                result = super().run(frames)
                stop.set()
                return result

        class NN(_NN):
            Speech = FakeSpeech

        code = serve(
            NN,
            self.config(),
            BytesIO(),
            output,
            stop_event=stop,
            command_thread=False,
        )
        lines = output.getvalue().decode("ascii").splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], "SPIDERMAN-KWS1 READY")
        self.assertTrue(lines[1].startswith("SPIDERMAN-KWS1 SCORE "))
        self.assertEqual(lines[-1], "SPIDERMAN-KWS1 RELEASED")
        self.assertEqual(instance[0].decoder, "kws")
        self.assertTrue(instance[0].released)

    def test_worker_never_reports_ready_when_microphone_init_fails(self):
        class FakeSpeech(_Speech):
            def init(self, device):
                return -1

        class NN(_NN):
            Speech = FakeSpeech

        output = BytesIO()
        code = serve(
            NN,
            self.config(),
            BytesIO(),
            output,
            stop_event=threading.Event(),
            command_thread=False,
        )
        lines = output.getvalue().decode("ascii").splitlines()
        self.assertEqual(code, 2)
        self.assertNotIn("SPIDERMAN-KWS1 READY", lines)
        self.assertIn("SPIDERMAN-KWS1 FAILED mic_init_failed", lines)

    def test_stop_before_start_does_not_open_the_microphone(self):
        opened = []

        class FakeSpeech(_Speech):
            def __init__(self, path):
                opened.append(path)
                super().__init__(path)

        class NN(_NN):
            Speech = FakeSpeech

        stop = threading.Event()
        stop.set()
        output = BytesIO()
        code = serve(
            NN,
            self.config(),
            BytesIO(),
            output,
            stop_event=stop,
            command_thread=False,
        )
        self.assertEqual(code, 0)
        self.assertEqual(opened, [])
        self.assertNotIn(b"READY", output.getvalue())

    def test_deinit_failure_is_reported_as_a_nonzero_worker_exit(self):
        class FakeSpeech(_Speech):
            def deinit(self):
                self.released = True
                return -1

        stop = threading.Event()
        output = BytesIO()

        class StoppingSpeech(FakeSpeech):
            def run(self, frames):
                stop.set()
                return frames

        class StoppingNN(_NN):
            Speech = StoppingSpeech

        code = serve(
            StoppingNN,
            self.config(),
            BytesIO(),
            output,
            stop_event=stop,
            command_thread=False,
        )
        self.assertEqual(code, 3)
        self.assertTrue(
            output.getvalue().endswith(
                b"SPIDERMAN-KWS1 FAILED microphone_release_failed\n"
            )
        )


class KwsProcessTests(unittest.TestCase):
    def config(self):
        return SimpleNamespace(
            kws_model="/model.mud",
            keyword="xiao3 xun2",
            decoder_gate=0.1,
        )

    def test_process_wrapper_ignores_native_noise_and_confirms_stop(self):
        script = (
            "import sys;"
            "sys.stdout.write('native log\\nSPIDERMAN-KWS1 READY\\n');"
            "sys.stdout.flush();"
            "sys.stdin.readline();"
            "sys.stdout.write('SPIDERMAN-KWS1 RELEASED\\n');"
            "sys.stdout.flush()"
        )
        process = KwsProcess(
            self.config(),
            command=[sys.executable, "-u", "-c", script],
            separate_event_fd=False,
        )
        self.assertTrue(process.start())
        self.assertEqual(process.receive(2), ("ready", None))
        self.assertTrue(process.stop(timeout=2))
        self.assertIsNone(process.process)

    def test_process_wrapper_reports_eof_instead_of_a_false_ready(self):
        script = (
            "import sys;"
            "sys.stdout.write('SPIDERMAN-KWS1 READY\\n');"
            "sys.stdout.flush()"
        )
        process = KwsProcess(
            self.config(),
            command=[sys.executable, "-u", "-c", script],
            separate_event_fd=False,
        )
        self.assertTrue(process.start())
        self.assertEqual(process.receive(2), ("ready", None))
        self.assertEqual(process.receive(2), ("eof", None))
        self.assertTrue(process.stop(timeout=2))

    def test_process_wrapper_reaps_a_worker_that_ignores_stop(self):
        script = (
            "import sys,time;"
            "sys.stdout.write('SPIDERMAN-KWS1 READY\\n');"
            "sys.stdout.flush();"
            "time.sleep(30)"
        )
        process = KwsProcess(
            self.config(),
            command=[sys.executable, "-u", "-c", script],
            separate_event_fd=False,
        )
        self.assertTrue(process.start())
        self.assertEqual(process.receive(2), ("ready", None))
        self.assertTrue(process.stop(timeout=0.05))
        self.assertIsNone(process.process)

    def test_process_wrapper_retains_native_release_error_as_diagnostics(self):
        script = (
            "import sys;"
            "sys.stdout.write('SPIDERMAN-KWS1 READY\\n');"
            "sys.stdout.flush();"
            "sys.stdin.readline();"
            "sys.stdout.write('SPIDERMAN-KWS1 FAILED "
            "microphone_release_failed\\n');"
            "sys.stdout.flush();"
            "raise SystemExit(3)"
        )
        process = KwsProcess(
            self.config(),
            command=[sys.executable, "-u", "-c", script],
            separate_event_fd=False,
        )
        self.assertTrue(process.start())
        self.assertEqual(process.receive(2), ("ready", None))
        self.assertTrue(process.stop(timeout=2))
        self.assertEqual(
            process.last_release_error,
            "microphone_release_failed",
        )

    @unittest.skipUnless(os.name == "posix", "dedicated event FD requires POSIX")
    def test_posix_process_uses_dedicated_event_fd(self):
        script = (
            "import argparse,os,sys;"
            "p=argparse.ArgumentParser();p.add_argument('--event-fd',type=int);"
            "a=p.parse_args();"
            "out=os.fdopen(a.event_fd,'wb',buffering=0);"
            "out.write(b'SPIDERMAN-KWS1 READY\\n');"
            "sys.stdin.readline();"
            "out.write(b'SPIDERMAN-KWS1 RELEASED\\n')"
        )
        process = KwsProcess(
            self.config(),
            command=[sys.executable, "-u", "-c", script],
            separate_event_fd=True,
        )
        self.assertTrue(process.start())
        self.assertEqual(process.receive(2), ("ready", None))
        self.assertTrue(process.stop(timeout=2))


if __name__ == "__main__":
    unittest.main()

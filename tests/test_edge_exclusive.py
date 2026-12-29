"""Runtime ownership checks for the board application's busy marker."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from board.pineacam import main as board_main
from board.pineacam.main import busy


class _FailingHandle:
    def __init__(self, handle, method):
        self._handle = handle
        self._method = method

    def write(self, data):
        if self._method == "write":
            raise OSError("synthetic disk full")
        return self._handle.write(data)

    def flush(self):
        if self._method == "flush":
            raise OSError("synthetic disk full")
        return self._handle.flush()

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self._handle.__exit__(exc_type, exc, traceback)


class ExclusiveLeaseTests(unittest.TestCase):
    def test_lease_remains_valid_and_removes_only_its_own_marker(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "busy"
            with busy(marker) as lease:
                self.assertTrue(lease.valid())
                self.assertEqual(marker.read_bytes(), str(lease.pid, "ascii").encode())
            self.assertFalse(marker.exists())

            with self.assertRaisesRegex(OSError, "ownership"):
                with busy(marker) as lease:
                    marker.write_bytes(b"replacement-owner")
                    self.assertFalse(lease.valid())
            self.assertEqual(marker.read_bytes(), b"replacement-owner")

    def test_failed_release_stays_failed_on_repeated_context_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "busy"
            context = busy(marker)
            context.__enter__()
            marker.write_bytes(b"replacement-owner")

            with self.assertRaisesRegex(OSError, "ownership"):
                context.__exit__(None, None, None)
            # A closed generator used to make the second exit look successful.
            with self.assertRaisesRegex(OSError, "ownership"):
                context.__exit__(None, None, None)
            self.assertEqual(marker.read_bytes(), b"replacement-owner")

    def test_write_or_flush_failure_removes_only_the_new_marker(self):
        original_open = Path.open
        for method in ("write", "flush"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as folder:
                marker = Path(folder) / "busy"

                def failing_open(path, mode="r", *args, **kwargs):
                    handle = original_open(path, mode, *args, **kwargs)
                    return _FailingHandle(handle, method)

                with patch.object(Path, "open", failing_open):
                    with self.assertRaisesRegex(OSError, "synthetic disk full"):
                        with busy(marker):
                            self.fail("write/flush failure must not enter the body")
                self.assertFalse(marker.exists())

    @unittest.skipIf(os.name == "nt", "Windows cannot replace an open marker")
    def test_replacement_inode_is_never_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "busy"
            with self.assertRaisesRegex(OSError, "ownership"):
                with busy(marker) as lease:
                    marker.unlink()
                    # Even an identical PID in a new inode is not our marker.
                    marker.write_bytes(lease.pid)
                    self.assertFalse(lease.valid())
            self.assertEqual(marker.read_bytes(), lease.pid)

    @unittest.skipIf(os.name == "nt", "Windows cannot unlink an open marker")
    def test_release_unlinks_before_closing_the_owned_descriptor(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "busy"
            context = busy(marker)
            lease = context.__enter__()
            original_unlink = Path.unlink
            descriptor_open_during_unlink = []

            def observing_unlink(path, *args, **kwargs):
                if path == marker:
                    descriptor_open_during_unlink.append(
                        not lease.marker.closed
                    )
                return original_unlink(path, *args, **kwargs)

            try:
                with patch.object(Path, "unlink", observing_unlink):
                    context.__exit__(None, None, None)
            finally:
                if not lease.marker.closed:
                    lease.marker.close()

            self.assertEqual([True], descriptor_open_during_unlink)
            self.assertFalse(marker.exists())

    def test_posix_discard_closes_descriptor_after_unlink(self):
        identity = SimpleNamespace(st_dev=1, st_ino=2)
        events = []

        class Marker:
            closed = False

            def fileno(self):
                return 7

            def close(self):
                events.append("close")
                self.closed = True

        class PathStub:
            def lstat(self):
                events.append("lstat")
                return identity

            def unlink(self):
                events.append("unlink")

        marker = Marker()
        with patch.object(board_main.os, "name", "posix"), patch.object(
            board_main.os, "fstat", return_value=identity
        ):
            board_main._discard_created(PathStub(), marker)

        self.assertTrue(marker.closed)
        self.assertEqual(["lstat", "unlink", "close"], events)


if __name__ == "__main__":
    unittest.main()

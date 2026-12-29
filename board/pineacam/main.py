"""Single-shot PineaCAM utility. Only this directory goes to the device."""
import base64
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from uuid import uuid4


BUSY = Path("/maixapp/modelbest/run/busy")
SOURCE = Path(__file__).with_name("source_id.txt")


class _ExclusiveLease:
    def __init__(self, path, marker, pid):
        self.path = path
        self.marker = marker
        self.pid = pid
        self.identity = os.fstat(marker.fileno())

    def valid(self):
        try:
            self.marker.seek(0)
            same_owner = self.marker.read(len(self.pid) + 1) == self.pid
            path_stat = self.path.lstat()
            file_stat = os.fstat(self.marker.fileno())
            return same_owner and _same_identity(path_stat, file_stat)
        except (AttributeError, OSError, ValueError):
            return False

    def release(self):
        """Unlink our marker while its descriptor still proves ownership."""
        try:
            if not self.valid():
                return False
            if os.name == "posix":
                # POSIX keeps the inode alive while the descriptor remains
                # open.  POSIX has no unlink-if-inode primitive, so keep the
                # check immediately before unlink and never close in between.
                # Cooperating writers must still honor O_EXCL marker creation.
                self.path.unlink()
                return True
            # Windows cannot unlink an open file.  Keep the original stat and
            # recheck it after closing to reject an obvious replacement.
            self.marker.close()
            if not _same_identity(self.path.lstat(), self.identity):
                return False
            if self.path.read_bytes() != self.pid:
                return False
            self.path.unlink()
            return True
        except (FileNotFoundError, ValueError):
            return False
        finally:
            if not self.marker.closed:
                self.marker.close()


def _same_identity(path_stat, file_stat):
    same_stat = getattr(os.path, "samestat", None)
    return (
        same_stat(path_stat, file_stat) if callable(same_stat)
        else (path_stat.st_dev, path_stat.st_ino)
        == (file_stat.st_dev, file_stat.st_ino)
    )


def _discard_created(path, marker):
    """Remove only the marker created by this failed initialization."""
    identity = os.fstat(marker.fileno())
    try:
        if os.name != "posix":
            marker.close()
        try:
            if _same_identity(path.lstat(), identity):
                path.unlink()
        except FileNotFoundError:
            pass
    finally:
        if not marker.closed:
            marker.close()


class _BusyContext:
    """Own one marker for the full lifetime of a caller's lease.

    A failed release is latched.  Retrying the same context must not look
    successful merely because a generator-backed context has already closed.
    """

    def __init__(self, path):
        self.path = path
        self.marker = None
        self.lease = None
        self.closed = False
        self.failed = False

    def __enter__(self):
        if self.marker is not None or self.closed:
            raise RuntimeError("busy lease cannot be entered twice")
        pid = str(os.getpid()).encode("ascii")
        marker = self.path.open("x+b")
        try:
            marker.write(pid)
            marker.flush()
            lease = _ExclusiveLease(self.path, marker, pid)
        except BaseException:
            try:
                _discard_created(self.path, marker)
            except OSError:
                pass
            raise
        self.marker = marker
        self.lease = lease
        return lease

    def __exit__(self, exc_type, exc, traceback):
        if self.failed:
            raise OSError("busy marker ownership changed")
        if self.closed:
            return False
        marker = self.marker
        lease = self.lease
        try:
            if lease is not None:
                if not lease.release():
                    raise OSError("busy marker ownership changed")
            elif marker is not None and not marker.closed:
                marker.close()
        except OSError:
            self.closed = True
            self.failed = True
            if exc_type is None:
                raise
            return False
        self.closed = True
        return False


def busy(path):
    """Never take over a pre-existing marker or clear a replacement."""
    return _BusyContext(path)


def capture(task_id, source_id):
    for value in (task_id, source_id):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value):
            raise ValueError("invalid capture identifier")

    with busy(BUSY):
        from maix import camera

        cam = camera.Camera(640, 480)
        try:
            cam.skip_frames(5)
            cam.clear_buff()
            # Board clock at the start of the fresh read, before encoding or I/O.
            observed_at_ms = time.time_ns() // 1_000_000
            image = cam.read(block_ms=2000)
            if image is None:
                raise TimeoutError("camera read failed")
            try:
                jpeg = bytes(image.to_jpeg().to_bytes(copy=True))
            finally:
                del image
        finally:
            cam.close()
        if not cam.is_closed():
            raise OSError("camera release failed")

    return {
        "version": "1",
        "task_id": task_id,
        "source_id": source_id,
        "evidence_id": uuid4().hex,
        "observed_at_ms": observed_at_ms,
        "jpeg_base64": base64.b64encode(jpeg).decode("ascii"),
    }


def stop(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    # MaixPy and native drivers can write startup messages directly to fd 1.
    with os.fdopen(os.dup(1), "w", encoding="ascii") as output:
        os.dup2(2, 1)
        task, = sys.argv[1:]
        frame = capture(task, SOURCE.read_text(encoding="ascii").strip())
        print(json.dumps(frame, separators=(",", ":")), file=output)


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGTERM, stop)
    main()

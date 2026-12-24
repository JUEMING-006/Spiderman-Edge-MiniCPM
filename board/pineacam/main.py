"""Single-shot PineaCAM utility. Only this directory goes to the device."""
import base64
from contextlib import contextmanager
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


@contextmanager
def busy(path):
    """Never take over a pre-existing marker or clear a replacement."""
    pid = str(os.getpid()).encode("ascii")
    with path.open("x+b") as marker:
        try:
            marker.write(pid)
            marker.flush()
            yield
        finally:
            marker.seek(0)
            try:
                if (marker.read(len(pid) + 1) == pid
                        and os.path.samestat(path.lstat(), os.fstat(marker.fileno()))):
                    marker.close()
                    path.unlink()
            except FileNotFoundError:
                pass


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

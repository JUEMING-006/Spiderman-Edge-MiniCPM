"""Process guards and opt-in startup of the local watch window."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys


class AlreadyRunning(Exception):
    pass


@contextmanager
def single_instance(path):
    """An OS lock is released on exit, including after a crash. Keep the inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AlreadyRunning from None
        yield


def receiver_lock(app_id):
    folder = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
    return single_instance(folder / "Spiderman-Edge" / (sha256(app_id.encode()).hexdigest() + ".lock"))


def watch_lock(folder, replay):
    return single_instance(folder / ("watch-replay.lock" if replay else "watch.lock"))


def watch_ready():
    try:
        from PIL import ImageTk
        from ..agent.people import People
        People()
    except Exception:
        return False
    return True


def open_watch(folder, replay):
    # The child also locks before creating a window so two concurrent launches
    # cannot become two producers for the same database.
    try:
        with watch_lock(folder, replay):
            pass
    except AlreadyRunning:
        return False
    python = Path(sys.executable)
    if os.name == "nt" and python.with_name("pythonw.exe").is_file():
        python = python.with_name("pythonw.exe")
    args = [str(python), "-m", "spiderman.app.watch_window"]
    if replay:
        args.append("--replay")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("FEISHU_", "MODELBEST_", "SPIDERMAN_"))}
    subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return True

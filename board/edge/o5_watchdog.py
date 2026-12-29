"""Minimal supervisor that reaps an owned O5 process group if its parent dies.

This file is launched with ``python -I -S`` by ``o5_session.py``.  It keeps no
credentials, accepts one command line from its parent, and then waits on the
parent's pipe.  Closing that pipe, sending SIGTERM, or losing the parent causes
every process in this supervisor's process group to be terminated.
"""
import ctypes
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time


_VERSION = "o5-watchdog-v1"
_PROCESS_VERSION = "o5-voice-process-v1"
_MAX_REQUEST = 65536
_GRACE_SECONDS = 3.0
_PR_SET_CHILD_SUBREAPER = 36
_LIBC = ctypes.CDLL(None, use_errno=True) if os.name == "posix" else None
if _LIBC is not None and hasattr(_LIBC, "prctl"):
    _LIBC.prctl.argtypes = [
        ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
        ctypes.c_ulong, ctypes.c_ulong,
    ]
    _LIBC.prctl.restype = ctypes.c_int
else:
    _LIBC = None


def _stat_tail(pid, proc=Path("/proc")):
    raw = (proc / str(pid) / "stat").read_text("ascii")
    return raw.rsplit(") ", 1)[1].split()


def process_start(pid, proc=Path("/proc")):
    return _stat_tail(pid, proc)[19]


def process_group(pid, proc=Path("/proc")):
    return int(_stat_tail(pid, proc)[2])


def group_members(pgid, proc=Path("/proc")):
    members = set()
    with os.scandir(proc) as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                pid = int(entry.name)
                tail = _stat_tail(pid, proc)
                if tail[0] not in ("Z", "X") and int(tail[2]) == pgid:
                    members.add(pid)
            except (FileNotFoundError, IndexError, OSError, ValueError):
                continue
    return members


def _owned_peers(pgid, proc=Path("/proc")):
    """Return our process-group peers and all descendants adopted by us."""
    live = {}
    children = {}
    with os.scandir(proc) as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                tail = _stat_tail(pid, proc)
            except (FileNotFoundError, IndexError, OSError, ValueError):
                continue
            if tail[0] in ("Z", "X"):
                continue
            live[pid] = tail
            children.setdefault(int(tail[1]), set()).add(pid)
    descendants = set()
    pending = [os.getpid()]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, ()):
            if child not in descendants:
                descendants.add(child)
                pending.append(child)
    group = {
        pid for pid, tail in live.items() if int(tail[2]) == pgid
    }
    return (group | descendants) - {os.getpid()}


def _reap_adopted():
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except (ChildProcessError, OSError):
            return
        if pid <= 0:
            return


def terminate_group(
    pgid,
    *,
    grace=_GRACE_SECONDS,
    proc=Path("/proc"),
    monotonic=time.monotonic,
    sleep=time.sleep,
):
    """Terminate group peers without signalling this supervisor itself."""
    def signal_remaining(signum):
        for pid in _owned_peers(pgid, proc):
            try:
                os.kill(pid, signum)
            except (FileNotFoundError, ProcessLookupError):
                pass

    signal_remaining(signal.SIGTERM)
    deadline = monotonic() + max(0.0, float(grace))
    while monotonic() < deadline:
        if not _owned_peers(pgid, proc):
            return True
        sleep(0.05)
    signal_remaining(signal.SIGKILL)
    deadline = monotonic() + 1.0
    while monotonic() < deadline:
        if not _owned_peers(pgid, proc):
            return True
        sleep(0.05)
    return not _owned_peers(pgid, proc)


def _read_line(fd, limit):
    data = bytearray()
    while len(data) <= limit:
        chunk = os.read(fd, 1)
        if not chunk:
            return bytes(data)
        if chunk == b"\n":
            return bytes(data)
        data.extend(chunk)
    raise ValueError


def _parse_request(raw):
    if not raw or len(raw) > _MAX_REQUEST:
        raise ValueError
    value = json.loads(raw.decode("utf-8"))
    if (not isinstance(value, dict)
            or set(value) != {"version", "command", "cwd", "runtime_dir"}
            or value.get("version") != _VERSION):
        raise ValueError
    command = value.get("command")
    cwd = value.get("cwd")
    runtime_dir = value.get("runtime_dir")
    runtime_name = (
        Path(runtime_dir).name if isinstance(runtime_dir, str) else ""
    )
    runtime_ok = (
        runtime_name.startswith(".o5-voice-")
        and len(runtime_name) == 26
        and all(char in "0123456789abcdef" for char in runtime_name[10:])
    )
    if (not isinstance(command, list) or not 1 <= len(command) <= 32
            or any(not isinstance(item, str) or not item or "\0" in item
                   for item in command)
            or not isinstance(cwd, str) or not cwd or "\0" in cwd
            or not isinstance(runtime_dir, str) or not runtime_dir
            or "\0" in runtime_dir or not os.path.isabs(runtime_dir)
            or not runtime_ok):
        raise ValueError
    return command, cwd, runtime_dir


def _make_child_guard(parent_pid):
    def guard():
        if _LIBC is None or _LIBC.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
            os._exit(126)
        if os.getppid() != parent_pid:
            os._exit(125)

    return guard


def _write_ready(record):
    data = json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    ) + b"\n"
    while data:
        written = os.write(1, data)
        if written <= 0:
            raise OSError
        data = data[written:]


def _write_process_identity(runtime_dir, child_pid, child_start):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip()
    record = {
        "version": _PROCESS_VERSION,
        "boot_id": boot,
        "supervisor_pid": os.getpid(),
        "supervisor_starttime": process_start(os.getpid()),
        "official_pid": child_pid,
        "official_starttime": child_start,
    }
    data = json.dumps(
        record, ensure_ascii=True, separators=(",", ":")
    ).encode("ascii")
    path = Path(runtime_dir) / "process.json"
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    identity = os.fstat(descriptor)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
            descriptor = None
        try:
            current = path.lstat()
            if (current.st_dev, current.st_ino) == (
                    identity.st_dev, identity.st_ino):
                path.unlink()
        except OSError:
            pass
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return identity.st_dev, identity.st_ino


def _same_identity(path_stat, identity):
    return (
        identity is not None
        and (path_stat.st_dev, path_stat.st_ino) == tuple(identity)
    )


def _finish_cleanup(child, runtime_dir, marker_identity=None):
    """Reap the whole owned group before removing its crash identity."""
    try:
        cleaned = bool(terminate_group(os.getpid()))
    except Exception:
        cleaned = False
    if child is not None:
        try:
            child.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
    _reap_adopted()
    if not cleaned or (child is not None and child.poll() is None):
        return 1
    marker = Path(runtime_dir) / "process.json"
    try:
        current = marker.lstat()
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    if not _same_identity(current, marker_identity):
        return 1
    try:
        marker.unlink()
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    return 0


def _enable_subreaper():
    if os.name != "posix" or _LIBC is None:
        return False
    try:
        return _LIBC.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except Exception:
        return False


def _in_voice_scope(runtime_dir, membership):
    name = Path(runtime_dir).name
    suffix = name.removeprefix(".o5-voice-")
    if (suffix == name or len(suffix) != 16
            or any(c not in "0123456789abcdef" for c in suffix)):
        return False
    expected = "0::/system.slice/spiderman-o5-" + suffix + ".scope"
    return membership.splitlines() == [expected]


def main():
    stopping = [False]

    def stop(_signum, _frame):
        stopping[0] = True

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, stop)
    # Orphaned official helpers must be reparented to us instead of init so
    # helpers that call setsid remain discoverable during cleanup.
    if not _enable_subreaper():
        return 1

    child = None
    runtime_dir = None
    marker_identity = None
    try:
        command, cwd, runtime_dir = _parse_request(
            _read_line(0, _MAX_REQUEST)
        )
        if Path(command[0]).name == "o5-harness-rs":
            # Verify placement *before* exec. A post-start check is too late
            # to protect the desktop. EOF without a ready message rejects it.
            membership = Path("/proc/self/cgroup").read_text("ascii")
            if not _in_voice_scope(runtime_dir, membership):
                return 0
        parent_pid = os.getpid()
        child = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            preexec_fn=_make_child_guard(parent_pid),
        )
        starttime = process_start(child.pid)
        marker_identity = _write_process_identity(
            runtime_dir, child.pid, starttime
        )
        _write_ready({
            "version": _VERSION,
            "pid": child.pid,
            "starttime": starttime,
        })
    except Exception:
        if child is None:
            # No official process was spawned, so cleanup is trivially proven.
            return 0
        if runtime_dir is None:
            return 1
        try:
            cleaned = _finish_cleanup(
                child, runtime_dir, marker_identity=marker_identity
            )
        except Exception:
            return 1
        return 0 if cleaned == 0 else 1

    try:
        while not stopping[0] and child.poll() is None:
            try:
                readable, _, _ = select.select([0], [], [], 0.1)
            except InterruptedError:
                continue
            if readable:
                try:
                    chunk = os.read(0, 64)
                except OSError:
                    chunk = b""
                if not chunk or b"STOP" in chunk:
                    stopping[0] = True
        return _finish_cleanup(
            child, runtime_dir, marker_identity=marker_identity
        )
    except Exception:
        try:
            return _finish_cleanup(
                child, runtime_dir, marker_identity=marker_identity
            )
        except Exception:
            return 1


if __name__ == "__main__":
    raise SystemExit(main())

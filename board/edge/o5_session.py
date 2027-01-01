"""Lifecycle for one locally requested headless MiniCPM-O5 voice session."""
import copy
import errno
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import time

if __package__:
    from . import studio_analysis
    from .o5_tools import LiveStudioReader, StudioToolBridge
else:
    import studio_analysis
    from o5_tools import LiveStudioReader, StudioToolBridge


_MAX_TEMPLATE = 131072
_MAX_LOG = 1048576
_AUDIO_STATS = re.compile(
    rb"\binfo [\w.-]+\.audio\.[\w.-]+: hwref: stats [^\n]{1,384}?"
    rb"\balsa_fill=[^\n]{1,192}?\bxruns=(\d{1,10}) underruns=(\d{1,10}) slips=(\d{1,10})\s*$",
    re.IGNORECASE,
)
_STOP_REASONS = ("manual", "permission", "authorization", "ownership", "timeout",
                 "start_failed", "low_memory")
_START_LIMIT = 30.0
_SESSION_LIMIT = 180.0
_STOP_LIMIT = 6.0
_SIGNAL_WAIT_LIMIT = 1.5
_IDLE_RETRY_INTERVAL = 1.0
_MAX_STALE_RUNTIMES = 32
_RUNTIME_NAME = re.compile(r"\.o5-voice-[0-9a-f]{16}\Z")
_INIT_NAME = re.compile(r"\.o5-init-[0-9a-f]{16}\Z")
_RUNTIME_MARKER = "owner.json"
_PROCESS_MARKER = "process.json"
_RUNTIME_VERSION = "o5-voice-runtime-v1"
_PROCESS_VERSION = "o5-voice-process-v1"
_WATCHDOG_VERSION = "o5-watchdog-v1"
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_OPTIONAL_TOOL_FIELDS = (
    "tavilyApiKey",
    "serperApiKey",
    "braveApiKey",
    "amapApiKey",
    "amapServiceHost",
)


def _regular(path, *, directory=False, maximum=None):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind:
        raise PermissionError
    if maximum is not None and info.st_size > maximum:
        raise ValueError
    if os.name == "posix" and info.st_mode & 0o022:
        raise PermissionError
    return info


def _private_file(path, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _process_stat(pid):
    raw = Path("/proc", str(pid), "stat").read_text("ascii")
    return raw.rsplit(") ", 1)[1].split()


def _process_start(pid):
    tail = _process_stat(pid)
    value = tail[19]
    if not value.isdigit():
        raise ValueError
    return value


def _live_group_members(pgid):
    members = set()
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                tail = _process_stat(pid)
                if tail[0] not in ("Z", "X") and int(tail[2]) == pgid:
                    members.add(pid)
            except (FileNotFoundError, IndexError, OSError, ValueError):
                continue
    return members


def _boot_id():
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip()
    except OSError:
        return None
    return value if re.fullmatch(r"[0-9a-f-]{36}", value) else None


def _watchdog_command(binary, runtime_dir, watchdog):
    argv = [sys.executable, "-I", "-S", str(watchdog)]
    if Path(binary).name != "o5-harness-rs":
        return argv  # Standalone test processes don't require systemd.
    # Firmware 1.1.14 takes over the desktop if the native O5 binary inherits
    # launcher.service. --scope keeps the watchdog PID, parent pipe and PGID.
    if not _RUNTIME_NAME.fullmatch(runtime_dir.name):
        raise ValueError
    unit = "spiderman-o5-" + runtime_dir.name[-16:] + ".scope"
    return ["/usr/bin/systemd-run", "--scope", "--quiet", "--unit=" + unit, "--", *argv]


def _spawn(command, cwd):
    if os.name != "posix":
        raise OSError("official O5 voice requires POSIX process supervision")
    watchdog = Path(__file__).with_name("o5_watchdog.py")
    _regular(watchdog)
    try:
        runtime_dir = Path(command[command.index("--config") + 1]).parent
    except (IndexError, ValueError):
        raise ValueError
    if _RUNTIME_NAME.fullmatch(runtime_dir.name) is None:
        raise ValueError
    request = json.dumps(
        {
            "version": _WATCHDOG_VERSION,
            "command": list(command),
            "cwd": str(cwd),
            "runtime_dir": str(runtime_dir),
        },
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii") + b"\n"
    if len(request) > 65536:
        raise ValueError
    process = subprocess.Popen(
        _watchdog_command(command[0], runtime_dir, watchdog),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    try:
        supervisor_start = str(_process_start(process.pid))
        if not supervisor_start.isdigit():
            raise ValueError
        process._spiderman_supervisor_starttime = supervisor_start
        process.stdin.write(request)
        process.stdin.flush()
        readable, _, _ = select.select([process.stdout], [], [], 5.0)
        if not readable:
            raise TimeoutError
        raw = process.stdout.readline(4097)
        if not raw or len(raw) > 4096:
            raise OSError
        ready = json.loads(raw.decode("ascii"))
        if (not isinstance(ready, dict)
                or set(ready) != {"version", "pid", "starttime"}
                or ready.get("version") != _WATCHDOG_VERSION
                or type(ready.get("pid")) is not int
                or ready["pid"] <= 1
                or not isinstance(ready.get("starttime"), str)
                or not ready["starttime"].isdigit()):
            raise ValueError
        process._spiderman_official_pid = ready["pid"]
        process._spiderman_official_starttime = ready["starttime"]
        process.stdout.close()
        return process
    except Exception as exc:
        cleanup_error = None
        try:
            exited = _request_stop(process, _signal_group)
            marker = runtime_dir / _PROCESS_MARKER
            if (not exited or process.poll() != 0
                    or os.path.lexists(marker)):
                cleanup_error = OSError(
                    "official O5 voice cleanup did not complete"
                )
        except Exception:
            cleanup_error = OSError(
                "official O5 voice cleanup did not complete"
            )
        finally:
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()
                except Exception:
                    pass
        if cleanup_error is not None:
            cleanup_error._spiderman_process = process
            cleanup_error._spiderman_cleanup_unproven = True
            process._spiderman_cleanup_unproven = True
            raise cleanup_error from exc
        raise


def _signal_group(process, signum):
    os.killpg(process.pid, signum)


def _request_stop(
    process,
    signal_group,
    *,
    wait_timeout=_STOP_LIMIT,
    kill_timeout=_SIGNAL_WAIT_LIMIT,
):
    """Ask the watchdog to clean its group, escalating only after timeout."""
    wait = getattr(process, "wait", None)
    stdin = getattr(process, "stdin", None)
    if stdin is not None:
        if process.poll() is None:
            try:
                stdin.write(b"STOP\n")
                stdin.flush()
            except Exception:
                pass
        try:
            stdin.close()
        except Exception:
            pass
        if callable(wait):
            try:
                wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                pass
        if process.poll() is None:
            signal_group(process, _SIGKILL)
            if callable(wait):
                try:
                    wait(timeout=kill_timeout)
                except subprocess.TimeoutExpired:
                    pass
        return process.poll() is not None

    if process.poll() is None:
        signal_group(process, signal.SIGTERM)
        if callable(wait):
            try:
                wait(timeout=kill_timeout)
            except subprocess.TimeoutExpired:
                pass
    if process.poll() is None:
        signal_group(process, _SIGKILL)
        if callable(wait):
            try:
                wait(timeout=kill_timeout)
            except subprocess.TimeoutExpired:
                pass
    return process.poll() is not None


def _request_stop_async(process, signal_group):
    """Start watchdog cleanup without blocking the UI event loop."""
    stdin = getattr(process, "stdin", None)
    if stdin is None:
        signal_group(process, signal.SIGTERM)
        return
    try:
        if process.poll() is None:
            stdin.write(b"STOP\n")
            stdin.flush()
    except Exception:
        pass
    finally:
        try:
            stdin.close()
        except Exception:
            pass


def _reap_owned_group(
    process,
    *,
    posix=None,
    killpg=None,
    kill_pid=None,
    members=None,
    sleep=time.sleep,
):
    """Reap only a group whose recorded supervisor or official still matches."""
    if posix is None:
        posix = os.name == "posix"
    if not posix or process is None:
        return True
    pid = getattr(process, "pid", None)
    if type(pid) is not int or pid <= 1:
        return True

    def matching_tail(target_pid, expected_start):
        if (type(target_pid) is not int or target_pid <= 1
                or not isinstance(expected_start, str)
                or not expected_start.isdigit()):
            return None
        try:
            tail = _process_stat(target_pid)
        except FileNotFoundError:
            return None
        if tail[0] in ("Z", "X"):
            return None
        return tail if tail[19] == expected_start else None

    supervisor_tail = matching_tail(
        pid,
        getattr(process, "_spiderman_supervisor_starttime", None),
    )
    official_pid = getattr(process, "_spiderman_official_pid", None)
    official_tail = matching_tail(
        official_pid,
        getattr(process, "_spiderman_official_starttime", None),
    )
    verified_group = bool(
        (supervisor_tail is not None
         and int(supervisor_tail[2]) == pid)
        or (official_tail is not None
            and int(official_tail[2]) == pid)
    )
    detached_official = bool(
        official_tail is not None
        and official_pid != pid
        and int(official_tail[2]) != pid
    )

    group_members = members or _live_group_members
    if verified_group:
        signal_group = killpg or os.killpg
        try:
            signal_group(pid, _SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            if exc.errno != errno.ESRCH:
                raise
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            if not group_members(pid):
                break
            sleep(0.02)
        else:
            raise OSError

    if detached_official:
        signal_pid = kill_pid or os.kill
        try:
            signal_pid(official_pid, _SIGKILL)
        except ProcessLookupError:
            return True
        except OSError as exc:
            if exc.errno != errno.ESRCH:
                raise
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            if matching_tail(
                official_pid,
                getattr(process, "_spiderman_official_starttime", None),
            ) is None:
                return True
            sleep(0.02)
        raise OSError
    return True


class _DeviceOnlyReader:
    """Fallback used by unit callers that do not inject the full reader."""

    def __init__(self, home, snapshot):
        self.reader = LiveStudioReader(
            home, "local-o5-voice", "local-o5-voice", snapshot
        )

    def query(self, path):
        if path != "/device":
            raise OSError
        return self.reader.query(path)


class OfficialVoiceSession:
    """Own at most one directly spawned official Harness process."""

    def __init__(
        self,
        home,
        *,
        binary=Path(
            "/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs"
        ),
        example=Path(
            "/maixapp/modelbest/current/apps/map_omni_cam2/config.example.json"
        ),
        official_binding=Path("/root/.config/modelbest/binding.json"),
        snapshot=lambda: {},
        permitted=lambda: True,
        memory_ok=lambda: True,
        reader=None,
        metrics=None,
        owner=None,
        bridge_factory=None,
        spawn=_spawn,
        signal_group=_signal_group,
        process_start=_process_start,
        remove_tree=lambda path: shutil.rmtree(path),
        monotonic=time.monotonic,
        wall_clock=lambda: time.time_ns() // 1000000,
        sleep=time.sleep,
        owner_pid=None,
        owner_start=None,
        boot_id=_boot_id,
    ):
        self.home = Path(home)
        self.binary = Path(binary)
        self.example = Path(example)
        self.official_binding = Path(official_binding)
        self._snapshot = snapshot
        self._permitted = permitted
        self._memory_ok = memory_ok
        self._reader = reader or _DeviceOnlyReader(self.home, snapshot)
        self.metrics = metrics
        self._requested_at = 0.0
        self._owner_override = owner
        self._bridge_factory = bridge_factory
        self._spawn = spawn
        self._signal_group = signal_group
        self._process_start = process_start
        self._remove_tree = remove_tree
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._owner_pid = os.getpid() if owner_pid is None else owner_pid
        if type(self._owner_pid) is not int or self._owner_pid <= 1:
            raise ValueError
        if owner_start is None:
            try:
                owner_start = process_start(self._owner_pid)
            except Exception:
                owner_start = None
        self._owner_start = (
            str(owner_start) if owner_start is not None else None
        )
        try:
            self._boot_id = boot_id() if callable(boot_id) else boot_id
        except Exception:
            self._boot_id = None
        self._state = "idle"
        self._notice_code = ""
        self._process = None
        self._started_pid = None
        self._starttime = None
        self._bridge = None
        self.runtime_path = None
        self.config_path = None
        self.log_path = None
        self._log_offset = 0
        self._log_tail = b""
        self._deadline = 0.0
        self._stop_deadline = 0.0
        self._pending_notice = ""
        self._next_resource_check = 0.0
        self._base_ready = self._paths_ready()
        self._available = self._base_ready
        self._idle_retry_needed = not self._base_ready
        self._next_idle_retry = (
            self._monotonic() + _IDLE_RETRY_INTERVAL
            if self._idle_retry_needed else 0.0
        )

    def _paths_ready(self):
        if os.name != "posix" and self._spawn is _spawn:
            return False
        try:
            home = _regular(self.home, directory=True)
            if os.name == "posix" and (
                    home.st_uid != os.geteuid()
                    or home.st_mode & 0o077):
                return False
            _regular(self.binary)
            _regular(self.example, maximum=_MAX_TEMPLATE)
            binding = _regular(self.official_binding, maximum=4096)
            if os.name == "posix" and (
                    binding.st_uid != os.geteuid()
                    or binding.st_mode & 0o077):
                return False
            return True
        except (OSError, ValueError):
            return False

    def view(self):
        if self._state == "idle" and self._idle_retry_needed:
            self._refresh_idle_retry_if_due()
        state = self._state
        if state == "idle" and not self._base_ready:
            state = "unavailable"
        available = bool(
            self._base_ready and self._available
            and self._state in ("idle", "starting", "active")
        )
        can_toggle = bool(
            (self._state == "idle" and available)
            or self._state in ("starting", "active")
        )
        code = self._notice_code
        notice = {
            "starting": "正在连接官方语音",
            "ended": "对话已结束",
            "start_failed": "官方语音未启动，请稍后再试",
            "cleanup_failed": "语音资源尚未释放，请退出检查",
            "unavailable": "官方语音暂不可用",
            "timeout": "对话已结束",
        }.get(code, "")
        return {
            "configured": True,
            "available": available,
            "fallback": False,
            "state": state,
            "can_toggle": can_toggle,
            "notice_code": code,
            "notice": notice,
        }

    def busy(self):
        if self._state in ("starting", "active", "stopping", "fault"):
            return True
        return False

    def _metric(self, name, elapsed=None):
        if self.metrics is None:
            return
        try:
            if elapsed is None:
                self.metrics.count(name)
            else:
                self.metrics.observe(name, elapsed * 1000)
        except Exception:
            pass

    def _note_tool_writes(self, bridge):
        # The bridge is closed. Persist only counts, never paths or payloads.
        if self.metrics is None:
            return
        names = {"/device": "o5_tool_device_sent", "/history": "o5_tool_history_sent",
                 "/computer": "o5_tool_computer_sent", "/brief": "o5_tool_brief_sent"}
        try:
            for row in bridge.audit():
                name = names.get(row.get("path"))
                if (name and row.get("official") is True and row.get("sent") is True
                        and row.get("status") == 200):
                    self._metric(name)
        except Exception:
            pass

    def start(self):
        if self._state != "idle":
            return False
        self._requested_at = self._monotonic()
        self._metric("o5_requested")
        self._base_ready = self._paths_ready()
        allowed = enough = False
        if self._base_ready:
            try:
                allowed = bool(self._permitted())
                enough = bool(self._memory_ok())
            except Exception:
                allowed = enough = False
        self._available = bool(
            self._base_ready and allowed and enough
        )
        if not self._available:
            self._metric("o5_unavailable")
            self._notice_code = "unavailable"
            self._idle_retry_needed = True
            self._next_idle_retry = self._monotonic()
            return False
        self._idle_retry_needed = False
        self._next_idle_retry = 0.0
        try:
            self._create_runtime()
            self._bridge = (
                self._bridge_factory(self._reader)
                if self._bridge_factory is not None
                else StudioToolBridge(
                    self._reader, owner=self._owns_peer, clock=self._monotonic
                )
            )
            self._bridge.start()
            config = self._session_config(self._bridge.specs())
            _private_file(
                self.config_path,
                json.dumps(config, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            command = [
                str(self.binary),
                "--config",
                str(self.config_path),
                "--headless",
                "--mode",
                "audio",
                "--log-file",
                str(self.log_path),
            ]
            process = self._spawn(command, self.binary.parent)
            pid = process.pid
            if type(pid) is not int or pid <= 1:
                raise OSError
            self._process = process
            self._started_pid = pid
            starttime = self._process_start(pid)
            if starttime is None:
                raise OSError
            self._starttime = str(starttime)
            self._state = "starting"
            self._notice_code = "starting"
            started = self._monotonic()
            self._deadline = started + _START_LIMIT
            self._next_resource_check = started
            return True
        except Exception as exc:
            process = getattr(exc, "_spiderman_process", None)
            if process is not None and self._process is None:
                self._process = process
                pid = getattr(process, "pid", None)
                self._started_pid = pid if type(pid) is int else None
                if getattr(exc, "_spiderman_cleanup_unproven", False):
                    process._spiderman_cleanup_unproven = True
            self._discard_failed_start()
            self._metric("o5_start_failed")
            if self._state != "fault":
                self._notice_code = "start_failed"
            return False

    def _create_runtime(self):
        _regular(self.home, directory=True)
        identity = self._runtime_identity()
        for _attempt in range(8):
            suffix = secrets.token_hex(8)
            staging = self.home / f".o5-init-{suffix}"
            path = self.home / f".o5-voice-{suffix}"
            created = False
            try:
                staging.mkdir(mode=0o700)
                created = True
                if os.name == "posix":
                    staging.chmod(0o700)
                _private_file(
                    staging / _RUNTIME_MARKER,
                    json.dumps(
                        identity,
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ).encode("ascii"),
                )
                _private_file(staging / "session.log", b"")
                os.rename(staging, path)
                self.runtime_path = path
                self.config_path = path / "config.json"
                self.log_path = path / "session.log"
                return
            except FileExistsError:
                if created:
                    try:
                        self._remove_tree(staging)
                    except Exception as cleanup:
                        self.runtime_path = staging
                        raise cleanup
                continue
            except Exception:
                if created:
                    try:
                        self._remove_tree(staging)
                    except Exception as cleanup:
                        self.runtime_path = staging
                        raise cleanup
                raise
        raise OSError

    def _runtime_identity(self):
        if (self._owner_start is None
                or not str(self._owner_start).isdigit()
                or not isinstance(self._boot_id, str)
                or not 16 <= len(self._boot_id) <= 64
                or re.fullmatch(r"[0-9a-f-]+", self._boot_id) is None):
            raise OSError
        return {
            "version": _RUNTIME_VERSION,
            "pid": self._owner_pid,
            "starttime": self._owner_start,
            "boot_id": self._boot_id,
        }

    def _runtime_dir(self, path):
        info = _regular(path, directory=True)
        if os.name == "posix" and (
                info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise PermissionError
        return info

    def _read_runtime_identity(self, path):
        marker = path / _RUNTIME_MARKER
        info = _regular(marker, maximum=1024)
        if os.name == "posix" and (
                info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise PermissionError
        with marker.open("rb") as handle:
            same_stat = getattr(os.path, "samestat", None)
            file_info = os.fstat(handle.fileno())
            same_file = (
                same_stat(info, file_info) if callable(same_stat)
                else (info.st_dev, info.st_ino)
                == (file_info.st_dev, file_info.st_ino)
            )
            if not same_file:
                raise PermissionError
            raw = handle.read(1025)
        if len(raw) > 1024:
            raise ValueError
        record = json.loads(raw.decode("ascii"))
        if (not isinstance(record, dict)
                or set(record) != {"version", "pid", "starttime", "boot_id"}
                or record.get("version") != _RUNTIME_VERSION
                or type(record.get("pid")) is not int
                or record["pid"] <= 1
                or not isinstance(record.get("starttime"), str)
                or not record["starttime"].isdigit()
                or not isinstance(record.get("boot_id"), str)
                or not 16 <= len(record["boot_id"]) <= 64
                or re.fullmatch(r"[0-9a-f-]+", record["boot_id"]) is None):
            raise ValueError
        return record

    def _read_process_identity(self, path):
        marker = path / _PROCESS_MARKER
        try:
            info = _regular(marker, maximum=2048)
        except FileNotFoundError:
            return None
        if os.name == "posix" and (
                info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise PermissionError
        with marker.open("rb") as handle:
            same_stat = getattr(os.path, "samestat", None)
            file_info = os.fstat(handle.fileno())
            same_file = (
                same_stat(info, file_info) if callable(same_stat)
                else (info.st_dev, info.st_ino)
                == (file_info.st_dev, file_info.st_ino)
            )
            if not same_file:
                raise PermissionError
            raw = handle.read(2049)
        if len(raw) > 2048:
            raise ValueError
        record = json.loads(raw.decode("ascii"))
        required = {
            "version", "boot_id", "supervisor_pid",
            "supervisor_starttime", "official_pid", "official_starttime",
        }
        if (not isinstance(record, dict)
                or set(record) != required
                or record.get("version") != _PROCESS_VERSION
                or not isinstance(record.get("boot_id"), str)
                or not 16 <= len(record["boot_id"]) <= 64
                or re.fullmatch(r"[0-9a-f-]+", record["boot_id"]) is None
                or any(type(record.get(key)) is not int or record[key] <= 1
                       for key in ("supervisor_pid", "official_pid"))
                or any(not isinstance(record.get(key), str)
                       or not record[key].isdigit()
                       for key in (
                           "supervisor_starttime", "official_starttime"
                       ))):
            raise ValueError
        return record

    @staticmethod
    def _verified_recorded_group(record):
        supervisor = record["supervisor_pid"]
        try:
            tail = _process_stat(supervisor)
            if (tail[0] not in ("Z", "X")
                    and int(tail[2]) == supervisor
                    and tail[19] == record["supervisor_starttime"]):
                return True
        except (FileNotFoundError, IndexError, OSError, ValueError):
            pass
        try:
            tail = _process_stat(record["official_pid"])
            if (tail[0] not in ("Z", "X")
                    and int(tail[2]) == supervisor
                    and tail[19] == record["official_starttime"]):
                return True
        except (FileNotFoundError, IndexError, OSError, ValueError):
            pass
        return False

    @staticmethod
    def _recorded_process_alive(record):
        for pid_key, start_key in (
            ("supervisor_pid", "supervisor_starttime"),
            ("official_pid", "official_starttime"),
        ):
            try:
                tail = _process_stat(record[pid_key])
            except FileNotFoundError:
                continue
            except (IndexError, OSError, ValueError):
                # An unreadable process record is not proof of cleanup.
                return True
            if (tail[0] not in ("Z", "X")
                    and tail[19] == record[start_key]):
                return True
        return False

    def _terminate_verified_group(self, pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        deadline = self._monotonic() + _STOP_LIMIT
        while self._monotonic() < deadline:
            if not _live_group_members(pgid):
                return True
            self._sleep(0.05)
        try:
            os.killpg(pgid, _SIGKILL)
        except ProcessLookupError:
            return True
        deadline = self._monotonic() + 1.0
        while self._monotonic() < deadline:
            if not _live_group_members(pgid):
                return True
            self._sleep(0.05)
        return not _live_group_members(pgid)

    def _recover_recorded_processes(self, path):
        record = self._read_process_identity(path)
        if record is None:
            # A config or nonempty log proves startup was attempted.  Without
            # process.json there is no cleanup proof, so preserve the runtime.
            return not self._startup_attempted(path)
        if record["boot_id"] != self._boot_id:
            return True
        if os.name != "posix":
            return False
        pgid = record["supervisor_pid"]
        if self._verified_recorded_group(record):
            if not self._terminate_verified_group(pgid):
                return False
        elif self._recorded_process_alive(record):
            # A process outside the recorded group cannot be reclaimed safely
            # from startup recovery.  Keep the marker as cleanup evidence.
            return False
        if self._recorded_process_alive(record):
            return False
        if _live_group_members(pgid):
            return False
        # Only the watchdog removes process.json after proving its owned group
        # and adopted descendants are gone.  A leftover marker is fault
        # evidence, not a stale file that recovery may delete.
        return not os.path.lexists(path / _PROCESS_MARKER)

    def _startup_attempted(self, path):
        if os.path.lexists(path / "config.json"):
            return True
        try:
            return (path / "session.log").lstat().st_size > 0
        except FileNotFoundError:
            return False

    def _remove_incomplete_init(self, path):
        """Accept only the pre-identity shape produced by _create_runtime."""
        info = self._runtime_dir(path)
        if os.name == "posix" and info.st_uid != os.geteuid():
            raise PermissionError
        names = []
        with os.scandir(path) as entries:
            for entry in entries:
                names.append(entry.name)
                if len(names) > 1:
                    raise OSError
        if not names:
            return
        if names != [_RUNTIME_MARKER]:
            raise OSError
        owner = path / _RUNTIME_MARKER
        owner_info = _regular(owner, maximum=1024)
        if (os.name == "posix"
                and (owner_info.st_uid != os.geteuid()
                     or owner_info.st_mode & 0o077)):
            raise PermissionError

    def _validate_init_shape(self, path):
        """Reject staging entries that _create_runtime cannot leave behind."""
        info = self._runtime_dir(path)
        if os.name == "posix" and info.st_uid != os.geteuid():
            raise PermissionError
        names = []
        with os.scandir(path) as entries:
            for entry in entries:
                names.append(entry.name)
        names.sort()
        allowed = [[], [_RUNTIME_MARKER],
                   sorted([_RUNTIME_MARKER, "session.log"])]
        if names not in allowed:
            raise OSError
        if "session.log" in names:
            log = _regular(path / "session.log", maximum=0)
            if (os.name == "posix"
                    and (log.st_uid != os.geteuid()
                         or log.st_mode & 0o077)):
                raise PermissionError
        if _RUNTIME_MARKER in names:
            owner = _regular(path / _RUNTIME_MARKER, maximum=1024)
            if (os.name == "posix"
                    and (owner.st_uid != os.geteuid()
                         or owner.st_mode & 0o077)):
                raise PermissionError

    def recover_stale(self):
        """Remove only private voice runtimes proven to have no live owner."""
        if self._state != "idle":
            return False
        try:
            try:
                _regular(self.home, directory=True)
            except FileNotFoundError:
                return True
            if (not isinstance(self._boot_id, str)
                    or not 16 <= len(self._boot_id) <= 64):
                raise OSError
            paths = []
            with os.scandir(self.home) as entries:
                for entry in entries:
                    if (_RUNTIME_NAME.fullmatch(entry.name) is None
                            and _INIT_NAME.fullmatch(entry.name) is None):
                        continue
                    if len(paths) >= _MAX_STALE_RUNTIMES:
                        raise ValueError
                    paths.append(self.home / entry.name)
            for path in paths:
                if path == self.runtime_path:
                    continue
                self._runtime_dir(path)
                if _INIT_NAME.fullmatch(path.name) is not None:
                    self._validate_init_shape(path)
                try:
                    record = self._read_runtime_identity(path)
                except (FileNotFoundError, ValueError):
                    if _INIT_NAME.fullmatch(path.name) is None:
                        raise
                    self._remove_incomplete_init(path)
                    self._remove_tree(path)
                    continue
                stale = record["boot_id"] != self._boot_id
                if not stale:
                    try:
                        current = str(self._process_start(record["pid"]))
                    except FileNotFoundError:
                        stale = True
                    else:
                        stale = current != record["starttime"]
                if not stale and os.name == "posix":
                    try:
                        tail = _process_stat(record["pid"])
                    except FileNotFoundError:
                        stale = True
                    except (IndexError, OSError, ValueError):
                        # process_start matched; do not turn a transient probe
                        # failure into permission to delete the runtime.
                        stale = False
                    else:
                        stale = (
                            tail[0] in ("Z", "X")
                            or tail[19] != record["starttime"]
                        )
                if stale:
                    if not self._recover_recorded_processes(path):
                        raise OSError
                    self._remove_tree(path)
            return True
        except Exception:
            self._state = "fault"
            self._notice_code = "cleanup_failed"
            return False

    def _session_config(self, specs):
        raw = self.example.read_bytes()
        if len(raw) > _MAX_TEMPLATE:
            raise ValueError
        config = json.loads(raw.decode("utf-8"))
        if not isinstance(config, dict):
            raise ValueError
        required = {
            "foregroundMemory", "foreground", "background", "audio", "video",
            "log", "tools", "asr",
        }
        if any(not isinstance(config.get(key), dict) for key in required):
            raise ValueError
        foreground = config["foreground"]
        # Use only the device's existing official binding for this session.
        foreground["apiKey"] = ""
        foreground["tlsInsecureSkipVerify"] = False
        foreground["mode"] = "audio"
        foreground["protocolVersion"] = "5"
        foreground["omniMode"] = "video"
        foreground["autoStartSession"] = True
        foreground["taskPrompt"] = (
            "你是工作室值守助手小巡。用户问整体状况、有什么需要处理或跨多项查询时，"
            "优先调用一次 studio_brief。单项查询使用对应工具。先说明需优先核实的提示，"
            "再简述证据和下一步。区分当下检测、近期提示和历史记录。不可用就说未知，"
            "不得把候选说成火灾、入侵或已排除，也不能声称执行了拍摄、检查或处置。"
        )
        # A greeting alone may never cause a tool call. After a local tap,
        # carry one whitelisted historical label, never a full snapshot.
        label = studio_analysis.attention_label(self._snapshot(), self._monotonic())
        if label:
            foreground["taskPrompt"] = (
                "首次回应前请遵守这条提醒规则。即使用户只说你好，第一句话也请先说："
                f"「刚才有{label}的提示，请核实。」只提醒一次，然后正常回答。"
                "这是对话开始前的历史提示，不能推断现在仍然存在或已经消退。"
                "若问当前情况请调用 studio_device 或 studio_brief。"
            ) + foreground["taskPrompt"]
            self._metric("o5_attention_prompts")
        config["foregroundMemory"]["enabled"] = False
        config["foregroundMemory"]["prewarm"] = False
        if "database" in config["foregroundMemory"]:
            config["foregroundMemory"]["database"] = ""
        config["background"]["enabled"] = False
        if "apiKey" in config["background"]:
            config["background"]["apiKey"] = ""
        config["video"]["enabled"] = False
        config["asr"]["enabled"] = False
        if "apiKey" in config["asr"]:
            config["asr"]["apiKey"] = ""
        audio = config["audio"]
        # Only the foreground session is interactive. Gating input throughout
        # playback prevented spoken interruptions without fixing short replies.
        audio["micGateWhilePlaying"] = False
        audio["maxSessionMinutes"] = 3
        audio["micDebugDump"] = False
        audio["echoDebugDump"] = False
        audio["echoTrace"] = False
        if "micDumpPath" in audio:
            audio["micDumpPath"] = ""
        config["log"]["file"] = str(self.log_path)
        for field in _OPTIONAL_TOOL_FIELDS:
            config["tools"].pop(field, None)
        config["tools"]["custom"] = {
            "http": copy.deepcopy(specs),
            "mcp": [],
        }
        return config

    def _discard_failed_start(self):
        error = False
        self._revoke_bridge()
        bridge = self._bridge
        if bridge is not None:
            try:
                bridge.close()
                self._bridge = None
            except Exception:
                error = True
        process = self._process
        if (process is not None
                and getattr(process, "_spiderman_cleanup_unproven", False)):
            self._reap_before_fault(process)
            return
        if process is not None:
            try:
                exited = _request_stop(process, self._signal_group)
            except Exception:
                exited = False
            if not exited or process.poll() is None:
                error = True
            elif self._watchdog_cleanup_failed(process):
                error = True
            else:
                try:
                    if not _reap_owned_group(process):
                        error = True
                except Exception:
                    error = True
        elif self._process_marker_present():
            error = True
        if error:
            self._reap_before_fault(process)
            return
        self._process = None
        self._started_pid = None
        self._starttime = None
        path = self.runtime_path
        if path is not None:
            try:
                self._remove_tree(path)
                self.runtime_path = None
            except Exception:
                self._enter_cleanup_fault()
                return
        self.config_path = None
        self.log_path = None
        self._started_pid = None
        self._starttime = None
        self._log_offset = 0
        self._log_tail = b""
        if self._state != "fault":
            self._state = "idle"

    def step(self):
        if self._state == "fault":
            return
        if self._state == "idle":
            if self._idle_retry_needed:
                self._refresh_idle_retry_if_due()
            return
        now = self._monotonic()
        process = self._process
        if self._state in ("starting", "active"):
            try:
                self._read_log()
            except (OSError, ValueError):
                self.stop("start_failed")
                return
            exited = process is None or process.poll() is not None
            if exited:
                self._metric("o5_exit_before_stop")
                if self._watchdog_cleanup_failed(process):
                    self._reap_before_fault(process)
                    return
                notice = "ended" if self._state == "active" else "start_failed"
                self._cleanup(notice)
                return
            if now >= self._next_resource_check:
                self._next_resource_check = now + 0.75
                try:
                    allowed = bool(self._permitted())
                    enough = bool(self._memory_ok())
                except Exception:
                    allowed = enough = False
                self._available = bool(
                    self._base_ready and allowed and enough
                )
                if not allowed:
                    self.stop("permission")
                    return
                if not enough:
                    self.stop("low_memory")
                    return
            if now >= self._deadline:
                self.stop(
                    "start_failed" if self._state == "starting" else "timeout"
                )
                return
            if self._state == "starting" and self._log_has_session():
                self._state = "active"
                self._metric("o5_connected")
                self._metric("o5_connect", now - self._requested_at)
                self._notice_code = ""
                self._deadline = now + _SESSION_LIMIT
            return

        if self._state == "stopping":
            if process is not None and process.poll() is None:
                if not self._owned_process():
                    self._enter_cleanup_fault()
                    return
                if now < self._stop_deadline:
                    return
                try:
                    self._signal_group(process, _SIGKILL)
                except Exception:
                    self._enter_cleanup_fault()
                    return
                if process.poll() is None:
                    return
            if self._watchdog_cleanup_failed(process):
                self._reap_before_fault(process)
                return
            self._cleanup(self._pending_notice or "ended")

    def _read_log(self):
        if self.log_path is None:
            raise OSError
        info = _regular(self.log_path, maximum=_MAX_LOG)
        if info.st_size < self._log_offset:
            raise ValueError
        with self.log_path.open("rb") as handle:
            handle.seek(self._log_offset)
            chunk = handle.read(65536)
        self._log_offset += len(chunk)
        if chunk and self.metrics is not None:
            # Parse only complete, newly terminated lines. Native counters can
            # be cumulative, so count reports with a positive value, not events.
            lines = (self._log_tail.rsplit(b"\n", 1)[-1] + chunk).split(b"\n")
            for line in lines[:-1]:
                if b"hwref: stats " not in line or len(line) > 512:
                    continue
                match = _AUDIO_STATS.search(line)
                if match:
                    self._metric("o5_audio_reports")
                    for key, value in zip(("xruns", "underruns", "slips"), match.groups()):
                        if value.strip(b"0"):
                            self._metric("o5_audio_reports_with_" + key)
        searchable = self._log_tail + chunk
        self._log_tail = searchable[-512:]
        self._last_log_chunk = searchable

    def _log_has_session(self):
        chunk = getattr(self, "_last_log_chunk", b"")
        return b"session.created" in chunk

    def stop(self, reason="manual"):
        if self._state in ("idle", "fault"):
            return
        if self._state == "stopping":
            return
        self._metric("o5_stop_" + (reason if reason in _STOP_REASONS else "other"))
        self._pending_notice = {
            "manual": "ended",
            "timeout": "timeout",
            "start_failed": "start_failed",
        }.get(reason, "ended")
        self._state = "stopping"
        self._notice_code = self._pending_notice
        self._stop_deadline = self._monotonic() + _STOP_LIMIT
        self._revoke_bridge()
        process = self._process
        if process is not None and process.poll() is None:
            if not self._owned_process():
                self._enter_cleanup_fault()
                return
            try:
                _request_stop_async(process, self._signal_group)
            except Exception:
                self._enter_cleanup_fault()

    def _owned_process(self):
        process = self._process
        if (process is None or self._started_pid != process.pid
                or process.poll() is not None):
            return False
        # A still-running Popen child is unambiguous even when /proc could not
        # be read immediately after spawn.  Retain that direct ownership so a
        # failed start can still be cleaned up instead of leaking the child.
        if self._starttime is None:
            return True
        try:
            return str(self._process_start(process.pid)) == self._starttime
        except Exception:
            return False

    def _process_marker_present(self):
        path = self.runtime_path
        if path is None:
            return False
        try:
            return os.path.lexists(path / _PROCESS_MARKER)
        except OSError:
            return True

    def _watchdog_cleanup_failed(self, process):
        if not self._process_marker_present():
            return process is None or process.poll() != 0
        return process is None or process.poll() is not None

    def _refresh_idle_retry_if_due(self):
        now = self._monotonic()
        if (not self._idle_retry_needed
                or now < self._next_idle_retry):
            return self._available
        self._next_idle_retry = now + _IDLE_RETRY_INTERVAL
        try:
            base_ready = self._paths_ready()
        except Exception:
            base_ready = False
        available = False
        if base_ready:
            try:
                available = bool(self._memory_ok())
            except Exception:
                available = False
        self._base_ready = base_ready
        self._available = available
        if available:
            self._idle_retry_needed = False
            self._next_idle_retry = 0.0
            if self._notice_code == "unavailable":
                self._notice_code = ""
        elif self._notice_code in ("", "unavailable"):
            self._notice_code = "unavailable"
        return available

    def _revoke_bridge(self):
        bridge = self._bridge
        revoke = getattr(bridge, "revoke", None)
        if callable(revoke):
            try:
                revoke()
            except Exception:
                pass

    def _enter_cleanup_fault(self):
        if self._state != "fault":
            self._metric("o5_cleanup_fault")
        self._state = "fault"
        self._notice_code = "cleanup_failed"
        self._revoke_bridge()

    def _reap_before_fault(self, process):
        """Best-effort immediate signal, then retain all cleanup evidence."""
        if process is not None:
            try:
                _reap_owned_group(process)
            except Exception:
                pass
        self._enter_cleanup_fault()

    def _cleanup(self, notice):
        if self._process_marker_present():
            self._reap_before_fault(self._process)
            return
        error = False
        process = self._process
        group_error = False
        try:
            if not _reap_owned_group(process):
                raise OSError
        except Exception:
            error = True
            group_error = True
        if group_error:
            self._enter_cleanup_fault()
            return
        bridge = self._bridge
        if bridge is not None:
            try:
                bridge.close()
                self._note_tool_writes(bridge)
                self._bridge = None
            except Exception:
                error = True
        path = self.runtime_path
        if path is not None:
            try:
                self._remove_tree(path)
                self.runtime_path = None
            except Exception:
                error = True
        self._process = None
        self._started_pid = None
        self._starttime = None
        self.config_path = None
        self.log_path = None
        self._log_offset = 0
        self._log_tail = b""
        self._last_log_chunk = b""
        if error:
            self._enter_cleanup_fault()
        else:
            self._state = "idle"
            self._notice_code = notice
            self._metric("o5_released")
            if notice == "start_failed":
                self._metric("o5_start_failed")
            self._available = self._base_ready
            self._idle_retry_needed = False
            self._next_idle_retry = 0.0

    def close(self):
        if self._state == "fault":
            return self._retry_cleanup()
        self._revoke_bridge()
        process = self._process
        if process is not None:
            if process.poll() is None and not self._owned_process():
                self._enter_cleanup_fault()
                return False
            try:
                exited = _request_stop(process, self._signal_group)
            except Exception:
                self._reap_before_fault(process)
                return False
            if (not exited or process.poll() is None
                    or self._watchdog_cleanup_failed(process)):
                self._reap_before_fault(process)
                return False
        elif self._process_marker_present():
            self._enter_cleanup_fault()
            return False
        if (self._state == "idle" and self.runtime_path is None
                and self._process is None):
            return True
        self._cleanup("ended")
        return self._state == "idle"

    def _retry_cleanup(self):
        self._revoke_bridge()
        process = self._process
        cleanup_unproven = bool(
            process is not None
            and getattr(process, "_spiderman_cleanup_unproven", False)
        )
        if process is not None:
            if process.poll() is None and not self._owned_process():
                return False
            try:
                exited = _request_stop(process, self._signal_group)
            except Exception:
                return False
            if not exited or process.poll() is None:
                return False
            try:
                if not _reap_owned_group(process):
                    return False
            except Exception:
                return False
            if self._watchdog_cleanup_failed(process):
                return False
        elif self._process_marker_present():
            return False
        if cleanup_unproven:
            return False
        self._process = None
        self._started_pid = None
        self._starttime = None
        bridge = self._bridge
        path = self.runtime_path
        try:
            if bridge is not None:
                bridge.close()
                self._bridge = None
            if path is not None:
                self._remove_tree(path)
                self.runtime_path = None
        except Exception:
            return False
        self._state = "idle"
        self._notice_code = "ended"
        self._available = self._base_ready
        self._idle_retry_needed = False
        self._next_idle_retry = 0.0
        self.config_path = None
        self.log_path = None
        self._log_offset = 0
        self._log_tail = b""
        self._last_log_chunk = b""
        return True

    def _owns_peer(self, peer, server):
        """Match the socket to a process in this exact supervised group."""
        if self._owner_override is not None:
            return bool(self._owner_override(peer, server))
        if (not self._owned_process()
                or peer[0] != "127.0.0.1" or server[0] != "127.0.0.1"):
            return False
        process = self._process
        official_pid = getattr(process, "_spiderman_official_pid", None)
        official_start = getattr(
            process, "_spiderman_official_starttime", None
        )
        if (type(official_pid) is not int or official_pid <= 1
                or not isinstance(official_start, str)
                or not official_start.isdigit()):
            return False
        try:
            official = _process_stat(official_pid)
            if (int(official[1]) != process.pid
                    or int(official[2]) != process.pid
                    or official[19] != official_start):
                return False
            members = set()
            with os.scandir("/proc") as entries:
                for entry in entries:
                    if not entry.name.isdigit():
                        continue
                    pid = int(entry.name)
                    if pid == process.pid:
                        continue
                    try:
                        tail = _process_stat(pid)
                        if (tail[0] not in ("Z", "X")
                                and int(tail[2]) == process.pid):
                            members.add(pid)
                    except (FileNotFoundError, IndexError, OSError, ValueError):
                        continue
            if official_pid not in members:
                return False
            sockets = set()
            for pid in members:
                try:
                    with os.scandir(Path("/proc", str(pid), "fd")) as entries:
                        for descriptor in entries:
                            try:
                                link = os.readlink(descriptor.path)
                                if str(link).startswith("socket:["):
                                    sockets.add(str(link))
                            except OSError:
                                continue
                except OSError:
                    continue
            peer_port = f"{peer[1]:04X}"
            server_port = f"{server[1]:04X}"
            net_root = Path("/proc", str(official_pid), "net")
            for table, address in (
                ("tcp", "0100007F"),
                ("tcp6", "0000000000000000FFFF00000100007F"),
            ):
                path = net_root / table
                if not path.exists():
                    continue
                for line in path.read_text("ascii").splitlines()[1:]:
                    row = line.split()
                    if (len(row) >= 10
                            and row[1] == f"{address}:{peer_port}"
                            and row[2] == f"{address}:{server_port}"
                            and row[3] == "01"
                            and f"socket:[{row[9]}]" in sockets):
                        return True
        except (OSError, ValueError):
            return False
        return False

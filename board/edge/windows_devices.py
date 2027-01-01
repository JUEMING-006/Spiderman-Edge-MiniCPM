"""Private board-local registry for Windows read-only probes.

Each device gets a private directory with copied TLS materials and one
atomically replaced metadata file.  TLS validity is checked before add();
this module only imports existing local files.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
from tempfile import NamedTemporaryFile
import threading
import time

if __package__:
    from .windows_probe import normalize_hostname, query
else:
    from windows_probe import normalize_hostname, query


_VERSION = "windows-device-2"
_DEVICE_ID = re.compile(r"win-[0-9a-f]{8}")
_RFC1918 = tuple(ipaddress.ip_network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
_ERRORS = ("denied", "identity", "unreachable", "invalid")
_PERCENT_FIELDS = ("cpu_percent", "memory_percent", "disk_percent")
_METRIC_FIELDS = (*_PERCENT_FIELDS, "boot_ms")
_SERVER_CERT = "server.pem"
_CLIENT_CERT = "client.pem"
_CLIENT_KEY = "client.key"
_PEM_FILES = (_SERVER_CERT, _CLIENT_CERT, _CLIENT_KEY)
_METADATA = "device.json"
_MAX_PEM_BYTES = 64 * 1024
_MAX_METADATA_BYTES = 16 * 1024
_METADATA_KEYS_V1 = {
    "version", "device_id", "label", "host", "port", "order",
    "checked_at_ms", "attempt_at_ms", "error", "metrics", "attempt_id",
}
_METADATA_KEYS = _METADATA_KEYS_V1 | {"hostname"}


def _validate_label(value) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid device label")
    label = value.strip()
    if not 1 <= len(label) <= 40 or not value.isprintable():
        raise ValueError("invalid device label")
    return label


def _validate_hostname(value) -> str:
    hostname = normalize_hostname(value)
    if hostname is None:
        raise ValueError("invalid Windows hostname")
    return hostname


def _validate_host(value) -> str:
    if not isinstance(value, str):
        raise ValueError("private IPv4 address required")
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise ValueError("private IPv4 address required") from None
    if str(address) != value or not any(
            address in network for network in _RFC1918):
        raise ValueError("private IPv4 address required")
    return str(address)


def _validate_port(value) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("invalid port")
    return value


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return False


def _private_dir_ok(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    if os.name == "posix":
        return info.st_uid == os.geteuid() and not info.st_mode & 0o077
    return True


def _prepare_root(root: Path) -> None:
    if _is_link(root):
        raise PermissionError("unsafe Windows device directory")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(root, 0o700)
    if not _private_dir_ok(root):
        raise PermissionError("unsafe Windows device directory")


def _source_path(value) -> Path:
    if not isinstance(value, Path):
        raise ValueError("PEM path must be a Path")
    raw = str(value)
    if (not raw or "\x00" in raw or not value.is_absolute()
            or any(part == ".." for part in value.parts)):
        raise ValueError("invalid PEM path")
    if os.name == "nt" and value.drive.startswith("\\\\"):
        raise ValueError("network PEM paths are not allowed")
    try:
        resolved = value.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("PEM file does not exist") from None
    if os.path.normcase(str(resolved)) != os.path.normcase(raw):
        raise ValueError("PEM path must not traverse links")
    return resolved


def _read_file(path: Path, limit: int, *, private: bool = False) -> bytes:
    try:
        before = path.lstat()
    except OSError:
        raise ValueError("file is unavailable") from None
    if (stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode)
            or not 0 < before.st_size <= limit):
        raise ValueError("invalid file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise ValueError("file is unavailable") from None
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode)
                or not 0 < info.st_size <= limit):
            raise ValueError("invalid file")
        if private and os.name == "posix":
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("unsafe private file permissions")
        chunks = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if not data or len(data) > limit:
            raise ValueError("invalid file")
        return data
    finally:
        os.close(descriptor)


def _write_new_private(path: Path, data: bytes) -> None:
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_BINARY", 0))
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if os.name == "posix":
        os.chmod(path, 0o600)


def _atomic_json(path: Path, value: dict) -> None:
    if not _private_dir_ok(path.parent):
        raise PermissionError("unsafe Windows device directory")
    encoded = json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    temporary = None
    try:
        with NamedTemporaryFile(
                "w", encoding="utf-8", newline="\n",
                dir=path.parent, prefix=".device-", suffix=".tmp",
                delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
        if os.name == "posix":
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            directory = os.open(path.parent, flags)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


def _normalize_metrics(value) -> dict:
    if not isinstance(value, dict) or set(value) != set(_METRIC_FIELDS):
        raise ValueError("invalid metrics")
    result = {}
    for name in _PERCENT_FIELDS:
        item = value[name]
        if item is None:
            result[name] = None
        elif (type(item) in (int, float) and math.isfinite(item)
              and 0 <= item <= 100):
            result[name] = float(item)
        else:
            raise ValueError("invalid metrics")
    boot_ms = value["boot_ms"]
    if boot_ms is None:
        result["boot_ms"] = None
    elif type(boot_ms) is int and boot_ms >= 0:
        result["boot_ms"] = boot_ms
    else:
        raise ValueError("invalid metrics")
    if all(item is None for item in result.values()):
        raise ValueError("no usable metrics")
    return result


def _normalize_probe_result(value) -> tuple[dict, str | None]:
    if not isinstance(value, dict):
        raise ValueError("invalid probe result")
    metrics = value.copy()
    name = metrics.pop("hostname", None)
    return _normalize_metrics(metrics), _validate_hostname(name) if name is not None else None


def _probe_error(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if code is None and exc.args:
        code = exc.args[0]
    return code if code in _ERRORS else "invalid"


def _load_one(folder: Path) -> dict:
    if not _private_dir_ok(folder):
        raise ValueError("unsafe device directory")
    raw = _read_file(folder / _METADATA, _MAX_METADATA_BYTES, private=True)
    data = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
    )
    if not isinstance(data, dict):
        raise ValueError("invalid device metadata")
    version = data.get("version")
    if version == "windows-device-1":
        if set(data) != _METADATA_KEYS_V1:
            raise ValueError("invalid device metadata")
        data["version"] = _VERSION
        data["hostname"] = None
    elif version == _VERSION:
        if set(data) != _METADATA_KEYS:
            raise ValueError("invalid device metadata")
    else:
        raise ValueError("invalid device metadata version")
    if data["device_id"] != folder.name:
        raise ValueError("invalid device metadata version")
    data["label"] = _validate_label(data["label"])
    if data["hostname"] is not None:
        data["hostname"] = _validate_hostname(data["hostname"])
    data["host"] = _validate_host(data["host"])
    data["port"] = _validate_port(data["port"])
    if type(data["order"]) is not int or data["order"] < 1:
        raise ValueError("invalid device order")
    for name in ("checked_at_ms", "attempt_at_ms"):
        if type(data[name]) is not int or data[name] < 0:
            raise ValueError("invalid device timestamp")
    error = data["error"]
    if type(error) is not str or (error and error not in _ERRORS):
        raise ValueError("invalid device error")
    if data["metrics"] != {}:
        data["metrics"] = _normalize_metrics(data["metrics"])
    attempt_id = data["attempt_id"]
    if not isinstance(attempt_id, str) or len(attempt_id) > 64:
        raise ValueError("invalid attempt identifier")
    return data


class WindowsDevices:
    """Private per-device storage with disk refresh on every operation."""

    def __init__(self, root, *, probe=None, wall_clock=time.time):
        self._root = Path(root)
        _prepare_root(self._root)
        if probe is not None and not callable(probe):
            raise TypeError("probe must be callable")
        if not callable(wall_clock):
            raise TypeError("wall_clock must be callable")
        self._probe = query if probe is None else probe
        self._wall_clock = wall_clock
        self._lock = threading.RLock()

    def _read_all(self):
        for entry in self._root.iterdir():
            if _DEVICE_ID.fullmatch(entry.name):
                device = self._reload_one(entry.name)
                if device is not None:
                    yield device

    def _reload_one(self, device_id: str) -> dict | None:
        try:
            return _load_one(self._root / device_id)
        except (OSError, ValueError, TypeError):
            return None

    @staticmethod
    def _public(device: dict) -> dict:
        return {
            "device_id": device["device_id"],
            "order": device["order"],
            "label": device["label"],
            "hostname": device["hostname"],
            "checked_at_ms": device["checked_at_ms"],
            "attempt_at_ms": device["attempt_at_ms"],
            "error": device["error"],
            "metrics": dict(device["metrics"]),
        }

    def _save(self, device: dict) -> None:
        folder = self._root / device["device_id"]
        if not _private_dir_ok(folder):
            raise PermissionError("unsafe Windows device directory")
        _atomic_json(folder / _METADATA, device)

    def _clock_ms(self) -> int:
        try:
            value = self._wall_clock()
        except Exception:
            return 0
        if (type(value) not in (int, float) or not math.isfinite(value)
                or value <= 0):
            return 0
        return int(value * 1000)

    def add(
        self, label, host, port, server_cert, client_cert, client_key,
        hostname=None,
    ) -> str:
        label = _validate_label(label)
        if hostname is not None:
            hostname = _validate_hostname(hostname)
        host = _validate_host(host)
        port = _validate_port(port)
        materials = [
            _read_file(_source_path(path), _MAX_PEM_BYTES)
            for path in (server_cert, client_cert, client_key)
        ]
        with self._lock:
            order = max((item["order"] for item in self._read_all()),
                        default=0) + 1
            for _ in range(16):
                device_id = "win-" + secrets.token_hex(4)
                folder = self._root / device_id
                if (_DEVICE_ID.fullmatch(device_id) is None
                        or os.path.lexists(folder)):
                    continue
                try:
                    folder.mkdir(mode=0o700)
                except FileExistsError:
                    continue
                break
            else:
                raise RuntimeError("unable to allocate device identifier")
            try:
                if os.name == "posix":
                    os.chmod(folder, 0o700)
                for name, data in zip(_PEM_FILES, materials):
                    _write_new_private(folder / name, data)
                device = {
                    "version": _VERSION,
                    "device_id": device_id,
                    "label": label,
                    "hostname": hostname,
                    "host": host,
                    "port": port,
                    "order": order,
                    "checked_at_ms": 0,
                    "attempt_at_ms": 0,
                    "error": "",
                    "metrics": {},
                    "attempt_id": "",
                }
                _atomic_json(folder / _METADATA, device)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            return device_id

    def list_devices(self) -> list[dict]:
        with self._lock:
            devices = sorted(
                self._read_all(),
                key=lambda item: (item["order"], item["device_id"]),
            )
            return [self._public(device) for device in devices]

    def check(self, device_id) -> dict | None:
        if (not isinstance(device_id, str)
                or _DEVICE_ID.fullmatch(device_id) is None):
            return None
        with self._lock:
            device = self._reload_one(device_id)
            if device is None:
                return None
            folder = self._root / device_id
            materials = tuple(folder / name for name in _PEM_FILES)
            device["attempt_at_ms"] = max(
                device["attempt_at_ms"], device["checked_at_ms"],
                self._clock_ms())
            try:
                for path in materials:
                    _read_file(path, _MAX_PEM_BYTES, private=True)
            except ValueError:
                device["error"] = "identity"
                device["attempt_id"] = ""
                self._save(device)
                return self._public(device)
            token = secrets.token_hex(8)
            device["attempt_id"] = token
            self._save(device)
            host, port = device["host"], device["port"]

        values = None
        hostname = None
        error = ""
        try:
            values, hostname = _normalize_probe_result(
                self._probe(host, port, *materials))
        except Exception as exc:
            error = _probe_error(exc)

        with self._lock:
            current = self._reload_one(device_id)
            if current is None:
                return None
            if current["attempt_id"] != token:
                return self._public(current)
            current["attempt_id"] = ""
            if error:
                current["error"] = error
            else:
                current["checked_at_ms"] = max(
                    current["checked_at_ms"], current["attempt_at_ms"],
                    self._clock_ms())
                current["metrics"] = values
                if hostname is not None:
                    current["hostname"] = hostname
                current["error"] = ""
            self._save(current)
            return self._public(current)

    def remove(self, device_id) -> bool:
        if (not isinstance(device_id, str)
                or _DEVICE_ID.fullmatch(device_id) is None):
            return False
        with self._lock:
            if self._reload_one(device_id) is None:
                return False
            folder = self._root / device_id
            trash = self._root / (
                ".removing-" + device_id + "-" + secrets.token_hex(4))
            try:
                if _is_link(folder) or folder.is_file():
                    folder.unlink()
                elif folder.exists():
                    os.rename(folder, trash)
                    shutil.rmtree(trash)
            except FileNotFoundError:
                pass
            return True

"""Bounded board-side probe for observing one authorized Windows device."""

import argparse
import json
import math
from pathlib import Path
import sys
import time

_METRICS = ("cpu_percent", "memory_percent", "disk_percent", "boot_ms")
_ERRORS = {"", "denied", "identity", "unreachable", "invalid"}


def _positive(value):
    try:
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("positive seconds required")


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device_id")
    parser.add_argument("--app-dir", default="/maixapp/apps/spiderman_edge")
    parser.add_argument("--root", default="/root/.spiderman-edge/security-lan/windows")
    parser.add_argument("--duration", type=_positive, default=1200.0)
    parser.add_argument("--interval", type=_positive, default=30.0)
    return parser


def _load_factory(app_dir):
    path = str(Path(app_dir))
    if not sys.path or sys.path[0] != path:
        sys.path.insert(0, path)
    from windows_devices import WindowsDevices
    return WindowsDevices


def _emit(value, output):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    print(data, file=sys.stdout if output is None else output, flush=True)


def _percent(value):
    if type(value) is int:
        return float(value) if 0 <= value <= 100 else None
    if type(value) is float and math.isfinite(value) and 0 <= value <= 100:
        return value
    return None


def _metrics(value):
    source = value if isinstance(value, dict) else {}
    result = {}
    for name in _METRICS[:3]:
        if name in source:
            result[name] = _percent(source[name])
    if "boot_ms" in source:
        boot = source["boot_ms"]
        result["boot_ms"] = boot if type(boot) is int and boot >= 0 else None
    return result


def _safe_int(value):
    return value if type(value) is int and value >= 0 else 0


def _sample(row):
    row = row if isinstance(row, dict) else {}
    error = row.get("error")
    if type(error) is not str or error not in _ERRORS:
        error = "invalid"
    return {
        "checked_at_ms": _safe_int(row.get("checked_at_ms")),
        "attempt_at_ms": _safe_int(row.get("attempt_at_ms")),
        "error": error,
        "metrics": _metrics(row.get("metrics")),
        "event": "check",
    }


def _present(devices, device_id):
    return any(
        isinstance(row, dict) and row.get("device_id") == device_id
        for row in devices.list_devices()
    )


def run(devices, device_id, *, duration, interval, monotonic=time.monotonic,
        sleep=time.sleep, output=None):
    try:
        present = _present(devices, device_id)
    except Exception:
        _emit({"event": "error", "error": "invalid"}, output)
        return 1
    if not present:
        _emit({"event": "missing"}, output)
        return 1
    _emit({"event": "start"}, output)
    deadline = monotonic() + duration
    while monotonic() < deadline:
        try:
            if not _present(devices, device_id):
                _emit({"event": "removed"}, output)
                return 0
            row = devices.check(device_id)
        except Exception:
            _emit({"event": "error", "error": "invalid"}, output)
            return 1
        if row is None:
            _emit({"event": "removed"}, output)
            return 0
        _emit(_sample(row), output)
        remaining = deadline - monotonic()
        if remaining > 0:
            sleep(min(interval, remaining))
    _emit({"event": "expired"}, output)
    return 0


def main(argv=None, *, devices_factory=None, monotonic=time.monotonic,
         sleep=time.sleep, output=None):
    args = _parser().parse_args(argv)
    try:
        factory = (devices_factory if devices_factory is not None
                   else _load_factory(args.app_dir))
        devices = factory(Path(args.root))
    except Exception:
        _emit({"event": "error", "error": "invalid"}, output)
        return 1
    return run(devices, args.device_id, duration=args.duration,
               interval=args.interval, monotonic=monotonic, sleep=sleep,
               output=output)


if __name__ == "__main__":
    raise SystemExit(main())

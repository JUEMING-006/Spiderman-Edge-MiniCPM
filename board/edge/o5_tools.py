"""Bounded read-only tools for a locally started official O5 voice session.

The bridge is intentionally small: it listens on loopback, accepts only four
fixed POST endpoints with an empty JSON object, and returns short projections
that contain no images, identifiers, addresses, ports, usernames, or logs.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time
from typing import NamedTuple
from http.server import BaseHTTPRequestHandler, HTTPServer

if __package__:
    from . import studio_analysis
    from spiderman.security.validate import validate_report
else:
    import studio_analysis
    from security_validate import validate_report


_TOOLS = {
    "/device": (
        "studio_device",
        "查询松果设备当前值守、人数、烟火候选、相机状态和近两分钟提示。无参数，只读。",
    ),
    "/history": (
        "studio_history",
        "查询最近一次烟火本地留证，仅返回类别和时间。无参数，历史不代表当前情况。",
    ),
    "/computer": (
        "studio_computer",
        "查询电脑最近一次安全报告的时间、风险统计和近15秒心跳数。无参数，只读历史。",
    ),
    "/brief": (
        "studio_brief",
        "综合巡检或多项查询首选。一次汇总现场、近两分钟提示、烟火留证与电脑历史报告。"
        "先说优先事项，区分当前与历史，保留未知和待核实。无参数，不拍照、不下发检查。",
    ),
}
_MODES = {"armed", "pending", "unarmed", "privacy", "fault", "offline"}
_HAZARDS = {"fire", "smoke"}
_INCIDENT_STATES = {
    "candidate", "transient", "confirmed", "recovering", "recovered", "ended",
}
_INCIDENT_KINDS = {"fire": "疑似火焰", "smoke": "疑似烟雾"}
_MAX_JSON = 131072
_MAX_DB = 64 * 1024 * 1024


class _Part(NamedTuple):
    """Optional, already redacted facts and a local next step, never an action."""
    text: str
    priority: int = 0
    check: str = ""


class _JsonObject:
    """Distinguish a JSON object from an array during strict parsing."""

    __slots__ = ("pairs",)

    def __init__(self, pairs):
        self.pairs = pairs


def _regular(path, *, directory=False, private=False, maximum=None):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind:
        raise PermissionError
    if maximum is not None and info.st_size > maximum:
        raise ValueError
    if os.name == "posix":
        if info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
            raise PermissionError
    return info


def _read_json(path, *, maximum=65536, private=False):
    info = _regular(path, private=private, maximum=maximum)
    with path.open("rb") as handle:
        file_info = os.fstat(handle.fileno())
        same_stat = getattr(os.path, "samestat", None)
        same_file = (
            same_stat(info, file_info) if callable(same_stat)
            else (info.st_dev, info.st_ino)
            == (file_info.st_dev, file_info.st_ino)
        )
        if not same_file:
            raise PermissionError
        raw = handle.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError
    return value


def _time_ms(value, now):
    if (type(value) is not int or not 1577836800000 <= value <= now
            or now - value > 366 * 86400000):
        raise ValueError
    return value


def _when(value, now):
    stamp = datetime.fromtimestamp(
        value / 1000, timezone(timedelta(hours=8))
    )
    old = "，已超过24小时" if now - value > 86400000 else ""
    return stamp.strftime("北京时间%Y年%m月%d日%H点%M分") + old


class LiveStudioReader:
    """Project live application state and bounded local records for O5."""

    def __init__(self, home, binding, source, snapshot_provider, *,
                 clock_ms=lambda: time.time_ns() // 1000000,
                 monotonic=time.monotonic):
        if (not isinstance(binding, str) or not 1 <= len(binding) <= 256
                or not isinstance(source, str) or not 1 <= len(source) <= 128):
            raise ValueError
        self.home = Path(home)
        self.binding = binding
        self.source = source
        self._snapshot = snapshot_provider
        self.clock_ms = clock_ms
        self.monotonic = monotonic

    def query(self, path):
        if path == "/device":
            return self._device()
        if path == "/history":
            return self._history()
        if path == "/computer":
            return self._computer()
        if path == "/brief":
            return self._brief()
        raise ValueError

    def _device(self):
        return self._device_text(self._snapshot())

    def _device_text(self, snapshot, *, compact=False):
        if not isinstance(snapshot, dict):
            raise ValueError
        now = self.monotonic()
        captured = snapshot.get("captured_monotonic")
        age = now - captured
        if (isinstance(captured, bool) or not isinstance(captured, (int, float))
                or not math.isfinite(captured) or not 0 <= age <= 5):
            raise ValueError
        privacy = snapshot.get("privacy")
        fault = snapshot.get("fault")
        online = snapshot.get("online")
        camera = snapshot.get("camera")
        mode = snapshot.get("mode")
        people_available = snapshot.get("people_available")
        hazards_available = snapshot.get("hazards_available")
        if (type(privacy) is not bool
                or type(fault) is not bool
                or type(online) is not bool
                or type(camera) is not bool
                or mode not in _MODES
                or type(people_available) is not bool
                or type(hazards_available) is not bool):
            raise ValueError
        if (privacy != (mode == "privacy")
                or fault != (mode == "fault")):
            raise ValueError
        if privacy or fault:
            raise PermissionError
        if (mode == "offline" and online) or (mode != "offline" and not online):
            raise ValueError

        detected = snapshot.get("detected_monotonic")
        if people_available or hazards_available:
            if (mode not in ("armed", "pending") or not camera
                    or type(detected) not in (int, float)
                    or not math.isfinite(detected)
                    or not 0 <= now - detected <= 5
                    or detected > captured + 0.001):
                raise ValueError
        elif detected is not None:
            raise ValueError

        count = snapshot.get("people_count")
        if people_available:
            if type(count) is not int or not 0 <= count <= 9999:
                raise ValueError
        elif count is not None:
            raise ValueError

        active = snapshot.get("active_hazards")
        if (not isinstance(active, (tuple, list))
                or any(not isinstance(item, str) or item not in _HAZARDS
                       for item in active)
                or len(set(active)) != len(active)):
            raise ValueError
        if not hazards_available and active:
            raise ValueError

        if mode == "armed":
            status = "已设防"
        elif mode == "pending":
            status = "值守中，环境待校准"
        elif mode == "offline":
            status = "飞书离线"
        else:
            status = "未在值守"
        camera_label = "相机开启" if camera else "相机关闭"

        if mode not in ("armed", "pending"):
            people = "人数未知"
            hazards = "烟火情况未知"
        else:
            people = self._people(snapshot)
            hazards = self._hazards(snapshot)
        if compact:
            return f"{status}，{camera_label}。{people}，{hazards}。"
        context = ""
        if mode in ("armed", "pending"):
            signals = studio_analysis.recent(snapshot.get("recent_signals", ()), now)
            if signals:
                context = "近两分钟提示：" + studio_analysis.assessment(signals, active) + "。"
        return (
            f"{status}，{camera_label}。{people}；{hazards}。"
            f"{context}仅表示本轮检测结果，不替代人工核实。"
        )

    def _brief(self):
        # The single HTTP worker owns all I/O. Never block the camera loop,
        # cache a cross-session answer, or start a second inference request.
        deadline = self.monotonic() + 0.75

        def live():
            snap = self._snapshot()
            text = self._device_text(snap, compact=True)
            if snap["online"] is not True:
                raise PermissionError
            return snap, text

        def optional(read, missing):
            if self.monotonic() >= deadline:
                return _Part(missing)
            try:
                value = read(compact=True, deadline=deadline)
            except (KeyError, ValueError, TypeError, RuntimeError, OSError,
                    sqlite3.Error, OverflowError):
                return _Part(missing)
            return value if self.monotonic() < deadline else _Part(missing)

        live()
        history = optional(self._history, "烟火留证不可用。")
        live()
        computer = optional(self._computer, "电脑报告不可用，当前未知。")
        snap, device = live()
        signals = ()
        if snap["mode"] in ("armed", "pending"):
            signals = studio_analysis.recent(snap.get("recent_signals", ()), self.monotonic())
        advice = studio_analysis.assessment(signals, snap["active_hazards"])
        context = ("近两分钟提示：" + advice + "。") if advice else ""
        urgent = bool(snap["active_hazards"]) or any(
            kind in _HAZARDS for kind, _ in signals)
        # Rank independent checks without implying a causal link between
        # events on camera and an older report from a paired computer.
        first = max((history, computer), key=lambda part: part.priority)
        if urgent:
            return context + device + history.text + computer.text + "仅供人工核实。"
        return first.check + device + context + history.text + computer.text + "仅供人工核实。"

    @staticmethod
    def _people(snapshot):
        if snapshot.get("people_available") is not True:
            return "人数未知"
        count = snapshot.get("people_count")
        if type(count) is not int or not 0 <= count <= 9999:
            raise ValueError
        return f"本轮人数 {count} 人"

    @staticmethod
    def _hazards(snapshot):
        if snapshot.get("hazards_available") is not True:
            return "烟火情况未知"
        active = snapshot.get("active_hazards")
        if (not isinstance(active, (tuple, list))
                or any(item not in _HAZARDS for item in active)
                or len(set(active)) != len(active)):
            raise ValueError
        labels = [f"{'疑似火焰' if item == 'fire' else '疑似烟雾'}候选"
                  for item in active]
        return "、".join(labels) if labels else "未检出烟火候选"

    def _history(self, *, compact=False, deadline=None):
        now = self.clock_ms()
        empty = (_Part("烟火留证暂无记录。") if compact else
                 "本地烟火留证暂无记录，其他异常和当前情况未知。")
        _regular(self.home, directory=True, private=True)
        digest = hashlib.sha256(self.binding.encode("utf-8")).hexdigest()[:32]
        root = self.home / "incidents"
        folder = root / digest
        try:
            _regular(root, directory=True)
            _regular(folder, directory=True)
        except FileNotFoundError:
            return empty
        latest = None
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                if deadline is not None and self.monotonic() >= deadline:
                    raise TimeoutError
                if index >= 110:
                    raise ValueError
                if not re.fullmatch(r"INC-[0-9a-f]{8}", entry.name):
                    continue
                parent = folder / entry.name
                _regular(parent, directory=True)
                manifest = _read_json(parent / "manifest.json")
                if (manifest.get("version") != "incident-v1"
                        or manifest.get("id") != entry.name
                        or manifest.get("source") != self.source
                        or manifest.get("kind") not in _INCIDENT_KINDS
                        or manifest.get("state") not in _INCIDENT_STATES):
                    raise ValueError
                last = _time_ms(manifest.get("last_seen_ms"), now)
                first = _time_ms(manifest.get("first_observed_ms"), now)
                if first > last:
                    raise ValueError
                if latest is None or last > latest[0]:
                    latest = last, _INCIDENT_KINDS[manifest["kind"]]
        if latest is None:
            return empty
        if compact:
            text = f"最近烟火留证：{_when(latest[0], now)}{latest[1]}，待核实。"
            if now - latest[0] <= 120000:
                return _Part(text, 3, "优先复核近期烟火留证。")
            return _Part(text)
        return (
            f"仅查本地烟火留证。最近一次观察到{latest[1]}在"
            f"{_when(latest[0], now)}。需人工核实，当前情况未知。"
        )

    def _computer(self, *, compact=False, deadline=None):
        now = self.clock_ms()
        _regular(self.home, directory=True, private=True)
        folder = self.home / "security-lan"
        _regular(folder, directory=True)
        database = folder / "control.sqlite"
        info = _regular(database, maximum=_MAX_DB)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = folder / (database.name + suffix)
            try:
                _regular(sidecar)
            except FileNotFoundError:
                pass
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            # Keep SQLite's independent real-time stop even with an injected
            # fixed snapshot clock in a test or a stalled application loop.
            query_deadline = time.monotonic() + 0.25
            if deadline is not None:
                query_deadline = min(time.monotonic() + deadline - self.monotonic(),
                                     query_deadline)
            connection.set_progress_handler(
                lambda: int(time.monotonic() > query_deadline), 1000
            )
            rows = connection.execute(
                "SELECT last_checked_at_ms, "
                "CASE WHEN length(CAST(last_report_json AS BLOB)) <= 131072 "
                "THEN last_report_json END, last_seen_at_ms "
                "FROM devices LIMIT 9"
            ).fetchall()
        if len(rows) > 8:
            raise ValueError
        return self._computer_summary(rows, now, info.st_size, compact=compact)

    @staticmethod
    def _computer_summary(rows, now, database_size, *, compact=False):
        reports = []
        heartbeats = 0
        for checked, raw, seen in rows:
            if type(seen) is int and 0 <= now - seen <= 15000:
                heartbeats += 1
            if checked is None and raw is None:
                continue
            if type(checked) is not int or not isinstance(raw, str):
                raise ValueError
            _time_ms(checked, now)
            report = validate_report(json.loads(raw))
            events = report["events"]
            if (report["checked_at_ms"] != checked
                    or any(event["source"] == "security-lab" for event in events)):
                raise ValueError
            for event in events:
                _time_ms(event["observed_at_ms"], checked)
            warning = sum(
                event["severity"] in ("warning", "critical") for event in events
            )
            critical = sum(event["severity"] == "critical" for event in events)
            unknown = sum(event["status"] == "unknown" for event in events)
            expected = {
                "events": len(events),
                "warning": warning,
                "critical": critical,
                "unknown": unknown,
                "normal": not (warning or unknown),
            }
            if report["summary"] != expected:
                raise ValueError
            reports.append(
                (checked, warning, critical, unknown, bool(report["limitations"]))
            )
        if not reports:
            text = (
                f"近15秒收到心跳{heartbeats}台。未找到电脑历史检查报告，"
                "当前状态未知。"
            )
            return _Part(text) if compact else text
        checked, warning, critical, unknown, limited = max(
            reports, key=lambda item: item[0]
        )
        scope = "多台电脑中最新一份" if len(rows) > 1 else "电脑上次"
        note = "检查范围有限。" if limited else ""
        if compact:
            text = (
                f"近15秒心跳{heartbeats}台。{scope}历史报告，{_when(checked, now)}，"
                f"提醒{warning}项，含高风险{critical}项，未知{unknown}项。"
                f"{note}电脑当前状态未知。"
            )
            if now - checked > 86400000:
                return _Part(text, 1, "建议更新电脑检查。")
            if warning:
                return _Part(text, 2, "请复核电脑历史提醒。")
            return _Part(text)
        return (
            f"近15秒收到心跳{heartbeats}台。{scope}历史报告，"
            f"{_when(checked, now)}，提醒{warning}项，其中高风险{critical}项，"
            f"未知{unknown}项。{note}当前状态未知，不能据此判断是否被攻击。"
        )


class _BridgeRequest(BaseHTTPRequestHandler):
    server_version = ""
    sys_version = ""

    def log_message(self, *_args):
        return

    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def _send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return True
        except OSError:
            return False

    def do_POST(self):
        self.server.bridge.respond(self, self._send_json)

    def _reject_method(self):
        self.server.bridge.record(405, False, False, "")
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = _reject_method


class StudioToolBridge:
    """One short-lived loopback HTTP tool server for one voice session."""

    def __init__(self, reader, *, owner, clock=time.monotonic):
        self.reader = reader
        self._owner = owner
        self.clock = clock
        self._key = secrets.token_urlsafe(24)
        self._lock = threading.Lock()
        self._response_lock = threading.Lock()
        self._calls = []
        self._events = []
        self._closed = False
        self._deadline = clock() + 180
        self._http = HTTPServer(("127.0.0.1", 0), _BridgeRequest)
        self._http.bridge = self
        self.address = self._http.server_address
        self._thread = threading.Thread(
            target=self._http.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="edge-o5-tools",
            daemon=True,
        )

    def start(self):
        if self._closed:
            raise RuntimeError
        self._thread.start()

    def specs(self):
        result = []
        headers = {"X-Studio-Session": self._key} if self._key else {}
        for path, (name, description) in _TOOLS.items():
            result.append({
                "name": name,
                "description": description,
                "url": f"http://127.0.0.1:{self.address[1]}{path}",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
                "headers": dict(headers),
                "foreground": True,
                "background": False,
                "timeoutSeconds": 4,
                "maxResultChars": 256,
            })
        return result

    def handle(self, request):
        owned = False
        try:
            if request.command != "POST" or request.path not in _TOOLS:
                return 404, {}, False
            if request.headers.get_all("Host") != [
                    f"127.0.0.1:{self.address[1]}"]:
                return 403, {}, False
            if any(name.lower() in {
                    "x-forwarded-for", "forwarded", "x-real-ip", "via",
                    "transfer-encoding",
            } for name in request.headers.keys()):
                return 400, {}, False
            values = request.headers.get_all("X-Studio-Session")
            if (values is None or len(values) != 1 or not values[0].isascii()
                    or not self._key
                    or not hmac.compare_digest(values[0], self._key)):
                return 403, {}, False
            if request.headers.get_content_type() != "application/json":
                return 415, {}, False
            lengths = request.headers.get_all("Content-Length")
            if (lengths is None or len(lengths) != 1
                    or not lengths[0].isdigit()):
                return 400, {}, False
            length = int(lengths[0])
            if length > 256:
                return 413, {}, False
            if not self._owner(request.client_address, self.address):
                return 403, {}, False
            owned = True
            raw = request.rfile.read(length)
            request._spiderman_body_read = True
            if len(raw) != length:
                return 400, {}, owned
            try:
                value = json.loads(
                    raw.decode("utf-8"),
                    object_pairs_hook=_JsonObject,
                )
            except (UnicodeDecodeError, ValueError, RecursionError):
                return 400, {}, owned
            if type(value) is not _JsonObject or value.pairs:
                return 400, {}, owned
            status, payload = self._answer(request.path)
            return status, payload, owned
        except (OSError, ValueError, TypeError, RuntimeError):
            return 503, {"error": "暂不可用"}, owned

    def respond(self, request, write):
        """Commit one response under a gate that revoke() can wait on."""
        status, payload, owned = self.handle(request)
        self._drain_unread_body(request)
        with self._response_lock:
            with self._lock:
                closed = self._closed
            if closed and status != 403:
                status, payload = 403, {}
            try:
                sent = bool(write(status, payload))
            except OSError:
                sent = False
            self.record(status, owned, sent, request.path)
        return status

    @staticmethod
    def _drain_unread_body(request):
        """Avoid a TCP reset hiding a small rejection response on Windows."""
        if getattr(request, "_spiderman_body_read", False):
            return
        headers = getattr(request, "headers", None)
        if headers is None or headers.get_all("Transfer-Encoding"):
            return
        lengths = headers.get_all("Content-Length")
        if (lengths is None or len(lengths) != 1
                or not lengths[0].isdigit()):
            return
        length = int(lengths[0])
        if length > 256:
            return
        try:
            request.rfile.read(length)
        except OSError:
            return

    def _answer(self, path):
        now = self.clock()
        with self._lock:
            if (self._closed or now >= self._deadline or len(self._calls) >= 12
                    or (len(self._calls) >= 3
                        and now - self._calls[-3] < 3)):
                return 403, {}
            self._calls.append(now)
        try:
            answer = self.reader.query(path)
        except (KeyError, ValueError, TypeError, RuntimeError, OSError,
                sqlite3.Error, OverflowError):
            return 503, {"error": "暂不可用"}
        if not isinstance(answer, str) or not 1 <= len(answer) <= 256:
            return 503, {"error": "暂不可用"}
        with self._lock:
            if self._closed or self.clock() >= self._deadline:
                return 403, {}
        return 200, {"answer": answer}

    def record(self, status, owned, sent, path):
        with self._lock:
            if len(self._events) >= 64:
                return
            self._events.append({
                "status": int(status),
                "official": bool(owned),
                "sent": bool(sent),
                "path": path if owned and path in _TOOLS else None,
                "at_ms": time.time_ns() // 1000000,
            })

    def audit(self):
        with self._lock:
            return [dict(item) for item in self._events]

    def revoke(self):
        """Invalidate immediately and wait only for an accepted response write."""
        with self._lock:
            self._closed = True
            self._key = ""
            self._calls.clear()
        # A read already in progress can finish as a denial.  A response that
        # was accepted before revocation must finish before revoke() returns.
        with self._response_lock:
            pass

    def close(self):
        self.revoke()
        if self._thread.is_alive():
            self._http.shutdown()
            self._thread.join(3)
            if self._thread.is_alive():
                raise OSError
        self._http.server_close()

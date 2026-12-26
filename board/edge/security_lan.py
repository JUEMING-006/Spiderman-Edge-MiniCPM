"""Board-local trusted-LAN endpoint for paired computer security agents.

This is the small control-plane service used by the standalone Edge Watch
application.  It intentionally exposes only the agent enrollment/heartbeat/
report/result endpoints.  Pairing, listing and command creation stay inside
the application and are driven by the bound Feishu operator.

The module loads the standard-library store and validator directly so the
board never has to import the desktop ``jsonschema`` dependency through
``spiderman.security`` package initialization.
"""
from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import select

if __package__:
    from . import security_join
else:
    import security_join
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer


LAN_VERSION = "lan-security-v1"
DEFAULT_PORT = 18770
MAX_REQUEST_BYTES = 128 * 1024
MAX_FUTURE_REPORT_MS = 5 * 60 * 1000
_MIN_SYNCED_CLOCK_MS = 1_577_836_800_000  # 2020-01-01T00:00:00Z

_LABEL_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_AGENT_VERSION = re.compile(r"[A-Za-z0-9._-]{1,40}")
_DEVICE_ID = re.compile(r"pc-[0-9a-f]{8}")
_COMMAND_ID = re.compile(r"cmd-[0-9a-f]{16}")

_RFC1918 = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_TRUSTED_NETWORKS = _RFC1918 + (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
)


class SecurityLanError(RuntimeError):
    """The board LAN security service cannot be started or is unavailable."""


class ApiError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _module_candidates(relative: str, flat_name: str) -> list[Path]:
    app = Path(__file__).resolve().parent
    candidates = [app / flat_name, app / relative]
    try:
        root = Path(__file__).resolve().parents[2]
    except IndexError:
        root = None
    if root is not None:
        candidates.append(root / relative)
    return candidates


def _load_local_module(name: str, candidates: list[Path]):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        return module
    raise ImportError(f"required board security module not found: {name}")


_STORE = _load_local_module(
    "_spiderman_edge_security_store",
    _module_candidates(
        "spiderman/security/lan/store.py", "security_lan_store.py"),
)
_VALIDATE = _load_local_module(
    "_spiderman_edge_security_validate",
    _module_candidates(
        "spiderman/security/validate.py", "security_validate.py"),
)

LanStore = _STORE.LanStore
PairingError = _STORE.PairingError
PairingRateLimited = _STORE.PairingRateLimited
DeviceNotFound = _STORE.DeviceNotFound
DeviceOffline = _STORE.DeviceOffline
CommandUnavailable = _STORE.CommandUnavailable
validate_report = _VALIDATE.validate_report
SecurityContractError = _VALIDATE.SecurityContractError
PAIR_TTL_MS = _STORE.PAIR_TTL_MS
COMMAND_TTL_MS = _STORE.COMMAND_TTL_MS


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _normalize_address(value: str):
    address = ipaddress.ip_address(value)
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address


def _is_trusted_address(address) -> bool:
    return any(address in network for network in _TRUSTED_NETWORKS)


def _normalize_allowed_networks(values) -> tuple:
    networks = []
    for value in values or ():
        network = ipaddress.ip_network(value, strict=False)
        if network.version != 4 or not any(
                network.subnet_of(base) for base in _TRUSTED_NETWORKS):
            raise SecurityLanError(
                "allowed networks must stay inside private or loopback ranges")
        networks.append(network)
    return tuple(networks)


def is_trusted_client(address: str, allowed_networks=()) -> bool:
    """Accept only private/loopback/link-local clients, optionally in CIDRs."""
    try:
        parsed = _normalize_address(address)
    except ValueError:
        return False
    if not _is_trusted_address(parsed):
        return False
    if not allowed_networks:
        return True
    try:
        networks = _normalize_allowed_networks(allowed_networks)
    except (SecurityLanError, ValueError):
        return False
    return any(parsed in network for network in networks)


def _validate_bind_host(host: str) -> str:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise SecurityLanError("bind host must be a numeric private IPv4 address") from None
    if address.version != 4:
        raise SecurityLanError("bind host must be IPv4")
    if address.is_loopback or any(address in network for network in _RFC1918):
        return str(address)
    raise SecurityLanError("bind host must be a private Wi-Fi or loopback address")


def _default_wifi_address() -> str:
    try:
        from live import wifi_address
    except ImportError:
        try:
            from .live import wifi_address
        except ImportError:
            raise SecurityLanError("Wi-Fi address provider is unavailable") from None
    try:
        return wifi_address()
    except Exception:
        raise SecurityLanError("private Wi-Fi is unavailable") from None


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


def _prepare_data_dir(data_dir: Path) -> None:
    if data_dir.is_symlink():
        raise PermissionError("unsafe security data directory")
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(data_dir, 0o700)


def _tighten_database_files(database: Path) -> None:
    if database.is_symlink():
        raise PermissionError("unsafe security database")
    if not database.is_file():
        return
    if os.name == "posix":
        for path in (database,
                     database.with_name(database.name + "-wal"),
                     database.with_name(database.name + "-shm")):
            if path.exists():
                if path.is_symlink():
                    raise PermissionError("unsafe security database")
                os.chmod(path, 0o600)


class _BoardServer(HTTPServer):
    allow_reuse_address = True
    request_queue_size = 8

    def __init__(self, address, service):
        self.service = service
        super().__init__(address, _Handler)

    def get_request(self):
        stream, address = super().get_request()
        if self.service.tls is None:
            return stream, address
        try:
            stream.settimeout(2)
            return self.service.tls.wrap_socket(stream, server_side=True), address
        except BaseException:
            stream.close()
            raise

    def server_bind(self):
        # HTTPServer.server_bind performs a reverse DNS lookup.  The board
        # should not block or log network names during startup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def handle_error(self, request, client_address):
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "SpidermanEdgeLan"
    sys_version = ""
    timeout = 2.0

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        try:
            self._send(code, b"", "application/json; charset=utf-8")
        except Exception:
            pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        self.send_header("Connection", "close")
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionError):
                pass

    def _json(self, status: int, value: dict) -> None:
        body = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, error: ApiError) -> None:
        self._json(error.status, {
            "version": LAN_VERSION,
            "error": {"code": error.code, "message": error.message},
        })

    def _remote_ip(self) -> str:
        try:
            return str(_normalize_address(self.client_address[0]))
        except (IndexError, ValueError):
            return "unknown"

    def _guard_client(self) -> None:
        if not is_trusted_client(
                self._remote_ip(),
                self.server.service.allowed_networks):
            raise ApiError(403, "untrusted_network", "只允许可信私网客户端")

    def _bearer(self) -> str | None:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or header.count(" ") != 1:
            return None
        token = header[7:]
        return token if token else None

    def _require_device(self) -> dict:
        token = self._bearer()
        device = (self.server.service.store.authenticate(token)
                  if token else None)
        if device is None:
            raise ApiError(401, "unauthorized", "设备令牌无效或已撤销")
        return device

    def _body(self) -> dict:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            raise ApiError(415, "unsupported_media_type", "需要 application/json")
        if self.headers.get("Transfer-Encoding") is not None:
            raise ApiError(400, "invalid_request", "不接受分块传输")
        length_headers = self.headers.get_all("Content-Length") or []
        if not length_headers:
            raise ApiError(411, "length_required", "缺少请求长度")
        if len(length_headers) != 1:
            raise ApiError(400, "invalid_request", "请求长度重复")
        length_header = length_headers[0]
        if not re.fullmatch(r"[0-9]+", length_header.strip()):
            raise ApiError(400, "invalid_request", "请求长度无效")
        length = int(length_header.strip())
        if length > self.server.service.max_request_bytes:
            self.close_connection = True
            raise ApiError(413, "payload_too_large", "请求内容过大")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ApiError(400, "invalid_request", "请求内容不完整")
        try:
            value = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "invalid_json", "JSON 请求无效") from None
        if not isinstance(value, dict):
            raise ApiError(422, "validation_error", "JSON 顶层必须为对象")
        return value

    def _versioned_body(self) -> dict:
        body = self._body()
        if body.get("version") != LAN_VERSION:
            raise ApiError(422, "validation_error", "接口版本不受支持")
        return body

    @staticmethod
    def _exact(value: dict, fields: set[str]) -> None:
        if set(value) != fields:
            raise ApiError(422, "validation_error", "请求字段不符合接口约定")

    @staticmethod
    def _validate_label(value) -> str:
        if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 40
                or not value.strip().isprintable()
                or _LABEL_CONTROL.search(value)):
            raise ApiError(422, "validation_error", "设备名称无效")
        return value.strip()

    @staticmethod
    def _validate_agent(value) -> str:
        if not isinstance(value, str) or _AGENT_VERSION.fullmatch(value) is None:
            raise ApiError(422, "validation_error", "代理版本无效")
        return value

    @staticmethod
    def _validate_report(value) -> dict:
        try:
            return validate_report(value)
        except SecurityContractError:
            raise ApiError(
                422, "invalid_security_report",
                "安全报告不符合 security-v1",
            ) from None

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def _dispatch(self, method: str) -> None:
        try:
            self._guard_client()
            path = self.path.split("?", 1)[0]
            routes = {
                "/api/v1/devices/enroll": self._enroll,
                "/api/v1/agent/heartbeat": self._heartbeat,
                "/api/v1/agent/report": self._agent_report,
                "/api/v1/agent/results": self._agent_result,
            }
            if self.server.service.secure:
                del routes["/api/v1/devices/enroll"]
                routes["/api/v2/devices/join"] = self._join
            route = routes.get(path)
            if route is None:
                raise ApiError(404, "not_found", "接口不存在")
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "只允许 POST")
            route()
        except ApiError as error:
            self._error(error)
        except sqlite3.OperationalError:
            self._error(ApiError(503, "store_unavailable", "设备状态暂时不可用"))
        except Exception:
            self._error(ApiError(500, "internal_error", "板端服务暂时不可用"))

    def _join(self):
        service = self.server.service
        body = self._body()
        self._exact(body, {"version", "request", "claim"})
        if (body["version"] != "lan-join-v2" or type(body["claim"]) is not bool
                or not isinstance(body["request"], str)
                or not re.fullmatch("[a-f0-9]{64}", body["request"])):
            raise ApiError(422, "invalid_request", "接入请求格式无效")
        grant = service.invitation.poll(body["request"], body["claim"])
        if grant is None:
            raise ApiError(409, "closed", "请在飞书重新添加电脑")
        if not grant:
            self._json(200, {"version": "lan-join-v2", "status": "waiting"})
            return
        code, label = grant
        try:
            enrolled = service.store.enroll(
                code, label=label, agent_version="lan-agent-v1",
                capabilities=["security.check"], remote_ip=self._remote_ip())
        except PairingError:
            raise ApiError(409, "closed", "接入已失效") from None
        finally:
            service.invitation.cancel(code)
        self._json(201, {"version": "lan-join-v2", "status": "accepted", **enrolled})

    def _enroll(self) -> None:
        body = self._versioned_body()
        self._exact(body, {
            "version", "code", "label", "agent_version", "capabilities",
        })
        label = self._validate_label(body["label"])
        version = self._validate_agent(body["agent_version"])
        capabilities = body["capabilities"]
        if (not isinstance(capabilities, list)
                or capabilities != ["security.check"]):
            raise ApiError(422, "validation_error", "设备能力无效")
        try:
            enrolled = self.server.service.store.enroll(
                body["code"],
                label=label,
                agent_version=version,
                capabilities=capabilities,
                remote_ip=self._remote_ip(),
            )
        except PairingRateLimited:
            raise ApiError(
                429, "pairing_rate_limited", "配对尝试过多，请稍后再试",
            ) from None
        except PairingError:
            raise ApiError(
                403, "pairing_rejected", "配对码无效、过期或已使用",
            ) from None
        self._json(201, {"version": LAN_VERSION, **enrolled})

    def _heartbeat(self) -> None:
        device = self._require_device()
        body = self._versioned_body()
        self._exact(body, {"version", "agent_version", "status"})
        version = self._validate_agent(body["agent_version"])
        if body["status"] != "ready":
            raise ApiError(422, "validation_error", "代理状态无效")
        try:
            self.server.service.store.heartbeat(
                device["device_id"],
                agent_version=version,
                status="ready",
                remote_ip=self._remote_ip(),
            )
        except DeviceNotFound:
            raise ApiError(401, "unauthorized", "设备令牌无效或已撤销") from None
        commands = self.server.service.store.pending_commands(
            device["device_id"])
        self._json(200, {
            "version": LAN_VERSION,
            "server_time_ms": self.server.service.now_ms(),
            "commands": commands,
        })

    def _agent_report(self) -> None:
        device = self._require_device()
        body = self._versioned_body()
        self._exact(body, {"version", "report"})
        report = self._validate_report(body["report"])
        now = self.server.service.now_ms()
        # An unsynchronized board clock must not reject every real PC report.
        # Once the clock is plausibly synchronized, allow bounded skew only.
        if (now >= _MIN_SYNCED_CLOCK_MS
                and report["checked_at_ms"] > now + MAX_FUTURE_REPORT_MS):
            raise ApiError(
                422, "invalid_security_report", "报告时间晚于主控时钟",
            )
        try:
            self.server.service.store.store_report(
                device["device_id"], report)
        except DeviceNotFound:
            raise ApiError(401, "unauthorized", "设备令牌无效或已撤销") from None
        self._json(200, {"version": LAN_VERSION, "accepted": True})

    def _agent_result(self) -> None:
        device = self._require_device()
        body = self._versioned_body()
        self._exact(body, {"version", "command_id", "report"})
        command_id = body["command_id"]
        if (not isinstance(command_id, str)
                or _COMMAND_ID.fullmatch(command_id) is None):
            raise ApiError(422, "validation_error", "指令编号无效")
        report = self._validate_report(body["report"])
        now = self.server.service.now_ms()
        if (now >= _MIN_SYNCED_CLOCK_MS
                and report["checked_at_ms"] > now + MAX_FUTURE_REPORT_MS):
            raise ApiError(422, "invalid_security_report", "报告时间晚于主控时钟")
        try:
            result = self.server.service.store.complete_command(
                device["device_id"], command_id, report)
        except CommandUnavailable:
            raise ApiError(
                409, "command_unavailable", "指令不存在、已过期或尚未领取",
            ) from None
        self._json(200, {"version": LAN_VERSION, **result})


class SecurityLanService:
    """Own the board security store and a minimal agent-facing HTTP server."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        host: str | None = None,
        port: int = DEFAULT_PORT,
        clock=None,
        address_provider=None,
        allowed_networks=(),
        max_request_bytes: int = MAX_REQUEST_BYTES,
        secure=False,
    ):
        if (type(port) is not int or isinstance(port, bool)
                or not 0 <= port <= 65535):
            raise ValueError("invalid port")
        if (type(max_request_bytes) is not int
                or not 1_024 <= max_request_bytes <= 1024 * 1024):
            raise ValueError("invalid request limit")
        self.data_dir = Path(data_dir)
        _prepare_data_dir(self.data_dir)
        database = self.data_dir / "control.sqlite"
        for path in (database,
                     database.with_name(database.name + "-wal"),
                     database.with_name(database.name + "-shm")):
            if path.is_symlink():
                raise PermissionError("unsafe security database")
        self.store = LanStore(database, clock=clock or _now_ms)
        _tighten_database_files(database)
        self.secure = secure or (host is None and address_provider is None)
        self.invitation = security_join.Invitation()
        self.tls = None
        self._requested_host = host
        self._address_provider = address_provider
        self._requested_port = port
        self._clock = self.store.clock
        self.allowed_networks = _normalize_allowed_networks(allowed_networks)
        self.max_request_bytes = max_request_bytes
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._server = None
        self._thread = None
        self._stopping = False
        self._bound_host = None
        self._actual_port = None
        self._accept_operations = False
        self._request_lock = threading.Lock()
        self._request_sequence = 0
        self._start_sequence = 0
        self._stop_sequence = 0

    def _resolve_host(self) -> str:
        host = self._requested_host
        if host is None:
            provider = self._address_provider or _default_wifi_address
            try:
                host = provider()
            except SecurityLanError:
                raise
            except Exception:
                raise SecurityLanError("private Wi-Fi is unavailable") from None
        if not isinstance(host, str):
            raise SecurityLanError("invalid bind host")
        return _validate_bind_host(host)

    def start(self):
        request_sequence = self._next_request_sequence()
        with self._lifecycle_lock:
            if self._stop_sequence > request_sequence:
                raise SecurityLanError("service was stopped during start")
            return self._start_locked(request_sequence)

    def _start_locked(self, request_sequence):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._start_sequence = request_sequence
                self._accept_operations = True
                return self
            host = self._resolve_host()
            if self.secure and self.tls is None:
                self.tls, self.invitation.pin = security_join.identity(self.data_dir)
            server = _BoardServer((host, self._requested_port), self)
            server.timeout = 0.2
            self._server = server
            self._bound_host = host
            self._actual_port = server.server_port
            self._stopping = False
            udp = None
            try:
                if self.secure:
                    udp = security_join.discovery_socket(host, self._actual_port)
                thread = threading.Thread(
                    target=self._serve,
                    args=(server, udp),
                    name="edge-security-lan",
                    daemon=True,
                )
                self._thread = thread
                thread.start()
            except Exception:
                self._server = None
                if udp is not None:
                    udp.close()
                self._thread = None
                self._bound_host = None
                self._actual_port = None
                self._accept_operations = False
                self._stopping = False
                try:
                    server.server_close()
                except OSError:
                    pass
                raise
            stop_after_start = self._stop_sequence > request_sequence
            if not stop_after_start:
                self._accept_operations = True
                self._start_sequence = request_sequence
        if stop_after_start:
            self._stop_locked()
            raise SecurityLanError("service was stopped during start")
        return self

    def refresh_binding(self) -> bool:
        """Rebind when the board's Wi-Fi address changes.

        Explicitly configured hosts stay fixed. The console calls this from its
        background worker, never from the camera loop.
        """
        with self._lifecycle_lock:
            if not self.running or self._requested_host is not None:
                return False
            current = self.host
            resolved = self._resolve_host()
            if current == resolved:
                return False
            self.stop()
            self.start()
            return True

    def _serve(self, server, udp) -> None:
        try:
            with server:
                while not self._stopping:
                    if udp is not None:
                        ready, _, _ = select.select([server, udp], [], [], .2)
                        if udp in ready:
                            security_join.discover(udp, self.invitation, lambda ip:
                                is_trusted_client(ip, self.allowed_networks))
                        if server not in ready:
                            continue
                    server.handle_request()
        finally:
            if udp is not None:
                udp.close()
            try:
                server.server_close()
            except OSError:
                pass
            with self._lock:
                if self._server is server:
                    self._server = None
                    self._thread = None
                    self._actual_port = None

    def stop(self) -> None:
        self._next_request_sequence(stop=True)
        with self._lifecycle_lock:
            self._stop_locked()

    def _next_request_sequence(self, *, stop=False):
        with self._request_lock:
            self._request_sequence += 1
            sequence = self._request_sequence
            if stop:
                self._stop_sequence = sequence
            return sequence

    def _has_stop_request(self):
        return self._stop_sequence > self._start_sequence

    def _stop_locked(self) -> None:
        with self._lock:
            self.invitation.cancel()
            self._stopping = True
            self._accept_operations = False
            thread = self._thread
            server = self._server
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=4.0)
        with self._lock:
            if self._server is server:
                self._server = None
            if self._thread is thread:
                self._thread = None
            self._stopping = False
            self._actual_port = None
        if server is not None:
            try:
                server.server_close()
            except OSError:
                pass
        self._checkpoint()

    def _checkpoint(self) -> None:
        database = self.data_dir / "control.sqlite"
        if not database.is_file():
            return
        try:
            connection = sqlite3.connect(database, timeout=1.0)
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                connection.close()
        except sqlite3.Error:
            pass

    @property
    def running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    @property
    def host(self) -> str | None:
        with self._lock:
            return self._bound_host

    @property
    def port(self) -> int | None:
        with self._lock:
            return (self._actual_port
                    if self._actual_port is not None
                    else self._requested_port)

    @property
    def base_url(self) -> str | None:
        with self._lock:
            if self._bound_host is None or self._actual_port is None:
                return None
            host = self._bound_host
            if ":" in host:
                host = f"[{host}]"
            scheme = "https" if self.secure else "http"
            return f"{scheme}://{host}:{self._actual_port}"

    def now_ms(self) -> int:
        return self._clock()

    def create_pairing(self, *, ttl_ms: int = PAIR_TTL_MS) -> dict:
        with self._lifecycle_lock:
            if not self._accept_operations or self._has_stop_request():
                raise SecurityLanError("service is stopping")
            grant = self.store.create_pairing(
                ttl_ms=ttl_ms, remote_ip="feishu")
            if self._has_stop_request():
                self.store.cancel_pairing(grant["code"])
                raise SecurityLanError("service is stopping")
            self.invitation.begin(grant["code"], ttl_ms / 1000)
            return grant

    def cancel_pairing(self, code: str) -> None:
        self.invitation.cancel(code)
        self.store.cancel_pairing(code)

    def create_command(
        self, device_id: str, *, ttl_ms: int = COMMAND_TTL_MS,
    ) -> dict:
        with self._lifecycle_lock:
            if not self._accept_operations or self._has_stop_request():
                raise SecurityLanError("service is stopping")
            command = self.store.create_command(
                device_id, "security.check", ttl_ms=ttl_ms)
            if self._has_stop_request():
                self.store.cancel_command(
                    device_id, command["command_id"])
                raise SecurityLanError("service is stopping")
            return command

    def revoke_device(self, device_id: str) -> None:
        with self._lifecycle_lock:
            if not self._accept_operations or self._has_stop_request():
                raise SecurityLanError("service is stopping")
            self.store.revoke_device(device_id)

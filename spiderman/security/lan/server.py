"""Trusted-LAN HTTP control service for paired computer agents."""
from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time

from ..contracts import SecurityContractError, validate_report
from .contracts import LAN_VERSION
from .dashboard import CSS, HTML, JS
from .store import (
    CommandUnavailable,
    DeviceNotFound,
    DeviceOffline,
    LanStore,
    PairingError,
    PairingRateLimited,
)


API_VERSION = LAN_VERSION
MAX_REQUEST_BYTES = 64 * 1024
_LABEL_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_AGENT_VERSION = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_DEVICE_ID = re.compile(r"^pc-[0-9a-f]{8}$")


class ApiError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def is_trusted_client(address: str, allowed_networks=()) -> bool:
    try:
        client = ipaddress.ip_address(address)
    except ValueError:
        return False
    if client.is_loopback or client.is_private or client.is_link_local:
        return True
    return any(client in network for network in allowed_networks)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def _write_token(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(token + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        temporary.replace(path)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_or_create_admin_token(path: Path) -> str:
    path = Path(path)
    try:
        token = path.read_text(encoding="utf-8").strip()
        if 24 <= len(token) <= 256:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    _write_token(path, token)
    return token


@dataclass
class _Context:
    store: LanStore
    admin_token: str
    clock: object
    quiet: bool
    allowed_networks: tuple


class LanControlServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, context, *, admin_token_path=None):
        self.context = context
        self.admin_token_path = admin_token_path
        super().__init__(address, _Handler)


class _Handler(BaseHTTPRequestHandler):
    server_version = "SpidermanLanDemo"
    sys_version = ""

    def log_message(self, format, *args):
        if not self.server.context.quiet:
            super().log_message(format, *args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, value: dict) -> None:
        self._send(
            status,
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _error(self, error: ApiError) -> None:
        self._json(error.status, {
            "version": API_VERSION,
            "error": {"code": error.code, "message": error.message},
        })

    def _remote_ip(self) -> str:
        try:
            return str(ipaddress.ip_address(self.client_address[0]))
        except (IndexError, ValueError):
            return "unknown"

    def _guard_client(self) -> None:
        if not is_trusted_client(
                self._remote_ip(), self.server.context.allowed_networks):
            raise ApiError(403, "untrusted_network", "只允许可信私网客户端")

    def _bearer(self) -> str | None:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or header.count(" ") != 1:
            return None
        token = header[7:]
        return token if token else None

    def _require_admin(self) -> None:
        token = self._bearer()
        expected = self.server.context.admin_token
        if token is None or not hmac.compare_digest(token, expected):
            raise ApiError(401, "unauthorized", "管理口令无效")

    def _require_device(self) -> dict:
        token = self._bearer()
        device = (self.server.context.store.authenticate(token)
                  if token else None)
        if device is None:
            raise ApiError(401, "unauthorized", "设备令牌无效或已撤销")
        return device

    def _body(self) -> dict:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            raise ApiError(415, "unsupported_media_type", "需要 application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(411, "length_required", "缺少请求长度") from None
        if length < 0:
            raise ApiError(413, "payload_too_large", "请求内容过大")
        if length > MAX_REQUEST_BYTES:
            self.close_connection = True
            if length <= MAX_REQUEST_BYTES * 2:
                self.rfile.read(length)
            raise ApiError(413, "payload_too_large", "请求内容过大")
        raw = self.rfile.read(length)
        try:
            value = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_unique_object)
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
    def _validate_agent(value) -> dict:
        version = value.get("agent_version")
        if not isinstance(version, str) or not _AGENT_VERSION.fullmatch(version):
            raise ApiError(422, "validation_error", "代理版本无效")
        return {"agent_version": version}

    @staticmethod
    def _validate_report(value) -> dict:
        try:
            return validate_report(value)
        except SecurityContractError:
            raise ApiError(422, "invalid_security_report", "安全报告不符合 security-v1") from None

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            self._guard_client()
            path = self.path.split("?", 1)[0]
            if method == "GET" and path == "/":
                self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if method == "GET" and path == "/dashboard.css":
                self._send(200, CSS.encode("utf-8"), "text/css; charset=utf-8")
                return
            if method == "GET" and path == "/dashboard.js":
                self._send(200, JS.encode("utf-8"), "text/javascript; charset=utf-8")
                return
            if method == "GET" and path == "/api/v1/overview":
                self._require_admin()
                self._json(200, {
                    "version": API_VERSION,
                    "server_time_ms": self.server.context.clock(),
                    "devices": self.server.context.store.list_devices(),
                })
                return
            if method == "POST" and path == "/api/v1/pairing-codes":
                self._require_admin()
                self._exact(self._versioned_body(), {"version"})
                pairing = self.server.context.store.create_pairing(
                    remote_ip=self._remote_ip())
                self._json(201, {"version": API_VERSION, **pairing})
                return
            if method == "POST" and path == "/api/v1/devices/enroll":
                self._enroll()
                return
            if method == "POST" and path == "/api/v1/agent/heartbeat":
                self._heartbeat()
                return
            if method == "POST" and path == "/api/v1/agent/report":
                self._agent_report()
                return
            if method == "POST" and path == "/api/v1/agent/results":
                self._agent_result()
                return
            command_match = re.fullmatch(
                r"/api/v1/devices/(pc-[0-9a-f]{8})/commands", path)
            if method == "POST" and command_match:
                self._create_command(command_match.group(1))
                return
            device_match = re.fullmatch(
                r"/api/v1/devices/(pc-[0-9a-f]{8})", path)
            if method == "DELETE" and device_match:
                self._require_admin()
                try:
                    self.server.context.store.revoke_device(device_match.group(1))
                except DeviceNotFound:
                    raise ApiError(404, "device_not_found", "设备不存在") from None
                self._send(204, b"", "application/json")
                return
            raise ApiError(404, "not_found", "接口不存在")
        except ApiError as error:
            self._error(error)
        except Exception:
            self._error(ApiError(500, "internal_error", "主控服务暂时不可用"))

    def _enroll(self) -> None:
        body = self._versioned_body()
        self._exact(body, {
            "version", "code", "label", "agent_version", "capabilities"})
        label = self._validate_label(body["label"])
        version = self._validate_agent(body)["agent_version"]
        capabilities = body["capabilities"]
        if (not isinstance(capabilities, list)
                or capabilities != ["security.check"]):
            raise ApiError(422, "validation_error", "设备能力无效")
        try:
            enrolled = self.server.context.store.enroll(
                body["code"],
                label=label,
                agent_version=version,
                capabilities=capabilities,
                remote_ip=self._remote_ip(),
            )
        except PairingRateLimited:
            raise ApiError(429, "pairing_rate_limited", "配对尝试过多，请稍后再试") from None
        except PairingError:
            raise ApiError(403, "pairing_rejected", "配对码无效、过期或已使用") from None
        self._json(201, {"version": API_VERSION, **enrolled})

    def _heartbeat(self) -> None:
        device = self._require_device()
        body = self._versioned_body()
        self._exact(body, {"version", "agent_version", "status"})
        version = self._validate_agent(body)["agent_version"]
        if body["status"] != "ready":
            raise ApiError(422, "validation_error", "代理状态无效")
        try:
            self.server.context.store.heartbeat(
                device["device_id"],
                agent_version=version,
                status="ready",
                remote_ip=self._remote_ip(),
            )
        except DeviceNotFound:
            raise ApiError(401, "unauthorized", "设备令牌无效或已撤销") from None
        commands = self.server.context.store.pending_commands(device["device_id"])
        self._json(200, {
            "version": API_VERSION,
            "server_time_ms": self.server.context.clock(),
            "commands": commands,
        })

    def _agent_report(self) -> None:
        device = self._require_device()
        body = self._versioned_body()
        self._exact(body, {"version", "report"})
        report = self._validate_report(body["report"])
        if report["checked_at_ms"] > self.server.context.clock() + 60_000:
            raise ApiError(422, "invalid_security_report", "报告时间晚于主控时钟")
        try:
            self.server.context.store.store_report(device["device_id"], report)
        except DeviceNotFound:
            raise ApiError(401, "unauthorized", "设备令牌无效或已撤销") from None
        self._json(200, {"version": API_VERSION, "accepted": True})

    def _agent_result(self) -> None:
        device = self._require_device()
        body = self._versioned_body()
        self._exact(body, {"version", "command_id", "report"})
        command_id = body["command_id"]
        if (not isinstance(command_id, str)
                or not re.fullmatch(r"cmd-[0-9a-f]{16}", command_id)):
            raise ApiError(422, "validation_error", "指令编号无效")
        report = self._validate_report(body["report"])
        try:
            result = self.server.context.store.complete_command(
                device["device_id"], command_id, report)
        except CommandUnavailable:
            raise ApiError(409, "command_unavailable", "指令不存在、已过期或尚未领取") from None
        self._json(200, {"version": API_VERSION, **result})

    def _create_command(self, device_id: str) -> None:
        self._require_admin()
        body = self._versioned_body()
        self._exact(body, {"version", "action"})
        if body["action"] != "security.check":
            raise ApiError(422, "validation_error", "只允许 security.check")
        try:
            command = self.server.context.store.create_command(
                device_id, body["action"])
        except DeviceNotFound:
            raise ApiError(404, "device_not_found", "设备不存在") from None
        except DeviceOffline:
            raise ApiError(409, "device_offline", "设备当前离线") from None
        except CommandUnavailable:
            raise ApiError(422, "validation_error", "指令不受支持") from None
        self._json(201, {"version": API_VERSION, **command})


def create_server(
    host: str, port: int, *, data_dir: Path | str,
    admin_token: str | None = None, clock=None,
    quiet: bool = False, allowed_networks=(),
) -> LanControlServer:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    token_path = data_dir / "admin.token"
    if admin_token is None:
        admin_token = load_or_create_admin_token(token_path)
    elif not isinstance(admin_token, str) or len(admin_token) < 24:
        raise ValueError("admin token is too short")
    else:
        token_path = None
    store = LanStore(
        data_dir / "control.sqlite",
        clock=clock or (lambda: time.time_ns() // 1_000_000),
    )
    networks = []
    for value in allowed_networks:
        networks.append(ipaddress.ip_network(value, strict=False))
    context = _Context(
        store=store,
        admin_token=admin_token,
        clock=store.clock,
        quiet=quiet,
        allowed_networks=tuple(networks),
    )
    return LanControlServer(
        (host, port), context, admin_token_path=token_path)

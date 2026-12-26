"""Outbound LAN agent for paired computer security checks."""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from ..contracts import validate_report
from .contracts import LAN_VERSION


AGENT_VERSION = "lan-agent-v1"
STATE_VERSION = "lan-agent-v1"
MAX_RESPONSE_BYTES = 1024 * 1024


class AgentRevoked(ValueError):
    """The control service no longer accepts this device token."""


class LanHttpError(ValueError):
    def __init__(self, status: int, code: str):
        super().__init__(f"LAN control request failed ({status})")
        self.status = status
        self.code = code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def _is_allowed_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def normalize_server_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 256:
        raise ValueError("invalid LAN control address")
    parsed = urlsplit(value.strip())
    if (parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")):
        raise ValueError("LAN control address must be a base URL")
    if not _is_allowed_host(parsed.hostname):
        raise ValueError("LAN control address must use a private numeric IP")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("invalid LAN control port") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid LAN control port")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    suffix = f":{port}" if port is not None else ""
    return f"{parsed.scheme}://{host}{suffix}"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


class LanTransport:
    """Small JSON client with redirects disabled and bounded responses."""

    def __init__(self, server: str):
        self.server = normalize_server_url(server)
        # Never send LAN pairing codes or device tokens via a system proxy.
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def post(
        self, server: str, path: str, body: dict, *, token: str | None = None,
    ) -> dict:
        if normalize_server_url(server) != self.server:
            raise ValueError("transport server mismatch")
        if not path.startswith("/api/v1/") or ".." in path:
            raise ValueError("invalid LAN API path")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(
            self.server + path,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=6) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raw = exc.read(64 * 1024)
            code = "request_rejected"
            try:
                parsed = json.loads(
                    raw.decode("utf-8"), object_pairs_hook=_unique_object)
                code = parsed.get("error", {}).get("code", code)
            except (UnicodeDecodeError, ValueError, AttributeError):
                pass
            raise LanHttpError(exc.code, str(code)[:60]) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("LAN control response is too large")
        try:
            value = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, ValueError):
            raise ValueError("invalid LAN control response") from None
        if not isinstance(value, dict):
            raise ValueError("invalid LAN control response")
        return value


def _write_private_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    encoded = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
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


def _load_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("LAN agent state is unavailable") from None
    if (not isinstance(value, dict)
            or value.get("version") != STATE_VERSION
            or not isinstance(value.get("server"), str)
            or not isinstance(value.get("device_id"), str)
            or not isinstance(value.get("device_token"), str)
            or not isinstance(value.get("label"), str)):
        raise ValueError("LAN agent state is invalid")
    normalize_server_url(value["server"])
    return value


def enroll_agent(
    server: str, pairing_code: str, label: str, state_path: Path,
    *, transport=None,
) -> dict:
    state_path = Path(state_path)
    if state_path.exists():
        raise ValueError("LAN agent is already enrolled")
    normalized_server = normalize_server_url(server)
    transport = transport or LanTransport(normalized_server)
    response = transport.post(
        normalized_server,
        "/api/v1/devices/enroll",
        {
            "version": LAN_VERSION,
            "code": pairing_code,
            "label": label,
            "agent_version": AGENT_VERSION,
            "capabilities": ["security.check"],
        },
    )
    device_id = response.get("device_id")
    device_token = response.get("device_token")
    if (not isinstance(device_id, str)
            or not device_id.startswith("pc-")
            or not isinstance(device_token, str)
            or len(device_token) < 24):
        raise ValueError("invalid LAN enrollment response")
    state = {
        "version": STATE_VERSION,
        "server": normalized_server,
        "device_id": device_id,
        "device_token": device_token,
        "label": label,
    }
    _write_private_json(state_path, state)
    return {
        "device_id": device_id,
        "label": label,
        "server": normalized_server,
    }


class LanAgent:
    def __init__(
        self, state_path: Path, baseline_path: Path, *, runner,
        transport=None, clock=lambda: time.time_ns() // 1_000_000,
        check_interval_ms: int = 30_000,
    ):
        self.state_path = Path(state_path)
        self.baseline_path = Path(baseline_path)
        self.runner = runner
        self.clock = clock
        self.check_interval_ms = check_interval_ms
        self.transport = transport

    def _request(self, state: dict, path: str, body: dict) -> dict:
        transport = self.transport or LanTransport(state["server"])
        try:
            return transport.post(
                state["server"], path, body, token=state["device_token"])
        except AgentRevoked:
            self._revoke_local_state()
            raise
        except LanHttpError as exc:
            if exc.status == 401:
                self._revoke_local_state()
                raise AgentRevoked("device was revoked") from None
            raise

    def _revoke_local_state(self) -> None:
        try:
            self.state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _collect(self) -> dict:
        save_baseline = not self.baseline_path.exists()
        report = dict(self.runner(self.baseline_path, save_baseline))
        report.pop("baseline_saved", None)
        return validate_report(report)

    def _save_report(self, state: dict, report: dict, **updates) -> None:
        state.update(updates)
        state["last_report"] = report
        state["last_check_completed_at_ms"] = self.clock()
        _write_private_json(self.state_path, state)

    def _report_command(self, state: dict, command: dict) -> str:
        command_id = command.get("command_id")
        if (not isinstance(command_id, str)
                or not command_id.startswith("cmd-")
                or command.get("action") != "security.check"):
            raise ValueError("invalid LAN command")
        if (state.get("last_command_id") == command_id
                and isinstance(state.get("last_report"), dict)):
            report = validate_report(state["last_report"])
        else:
            report = self._collect()
            self._save_report(
                state, report, last_command_id=command_id,
                last_report_pending=True,
            )
        self._request(
            state,
            "/api/v1/agent/results",
            {
                "version": LAN_VERSION,
                "command_id": command_id,
                "report": report,
            },
        )
        state["last_report_pending"] = False
        _write_private_json(self.state_path, state)
        return "command_reported"

    def run_once(self) -> dict:
        state = _load_state(self.state_path)
        try:
            heartbeat = self._request(
                state,
                "/api/v1/agent/heartbeat",
                {
                    "version": LAN_VERSION,
                    "agent_version": AGENT_VERSION,
                    "status": "ready",
                },
            )
        except AgentRevoked:
            raise
        commands = heartbeat.get("commands")
        if not isinstance(commands, list) or len(commands) > 10:
            raise ValueError("invalid LAN heartbeat response")
        for command in commands:
            if not isinstance(command, dict):
                raise ValueError("invalid LAN command")
            return {
                "status": self._report_command(state, command),
                "device_id": state["device_id"],
            }

        last_check = state.get("last_check_completed_at_ms")
        if (type(last_check) is int
                and self.clock() - last_check < self.check_interval_ms):
            return {"status": "heartbeat", "device_id": state["device_id"]}
        report = self._collect()
        self._save_report(state, report)
        self._request(
            state, "/api/v1/agent/report",
            {"version": LAN_VERSION, "report": report},
        )
        return {"status": "reported", "device_id": state["device_id"]}

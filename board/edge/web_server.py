"""TLS web page, Feishu login and lan-web-v1 WebSocket transport for the board.

Only the Python standard library and websockets are required.  The transport
owns no camera, audio or hardware handles: Monitor consumes bounded intents and
offers already-produced JPEG frames.  httpx is imported lazily only when the
real Feishu identity lookup runs.
"""
import asyncio
import base64
import copy
import ipaddress
import json
import logging
import math
from pathlib import Path
import re
import secrets
import ssl
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from queue import Empty, Full, Queue
from urllib.parse import parse_qs, urlsplit

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.frames import (
    CloseCode,
    OP_BINARY,
    OP_CONT,
    OP_TEXT,
)
from websockets.http11 import Request, Response
from websockets.protocol import CLOSED, CLOSING, OPEN
from websockets.server import ServerProtocol

if __package__:
    from .web_auth import (
        LOGIN_COOKIE,
        LOGIN_TTL,
        SESSION_COOKIE,
        SESSION_TTL,
        WebAuth,
        _required_text,
        is_loopback_host,
        origin_with_port,
        parse_origin,
    )
else:
    from web_auth import (
        LOGIN_COOKIE,
        LOGIN_TTL,
        SESSION_COOKIE,
        SESSION_TTL,
        WebAuth,
        _required_text,
        is_loopback_host,
        origin_with_port,
        parse_origin,
    )


PROTOCOL = "lan-web-v1"
MAX_CONTROL_BYTES = 16 * 1024
MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_HTTP_HEAD_BYTES = 16 * 1024
MAX_HTTP_BODY_BYTES = 4096
INTENT_LIMIT = 16
OUTBOX_LIMIT = 16
VIEW_TTL = 120.0
REQUEST_TTL = 15.0
VIEW_TTL_MS = 120000
ACTIONS = ("photo", "watch_start", "watch_stop", "all_stop")
END_REASONS = ("ended", "privacy", "revoked")

CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"
)

_HEADER_NAME = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_QUIET = logging.getLogger("spiderman.edge.web")
_QUIET.addHandler(logging.NullHandler())
_QUIET.propagate = False
_QUIET.setLevel(logging.CRITICAL + 1)

_ASSETS = {
    "/": ("web_center.html", "text/html; charset=utf-8"),
    "/web_center.html": ("web_center.html", "text/html; charset=utf-8"),
    "/web_center.css": ("web_center.css", "text/css; charset=utf-8"),
    "/web_center.js": ("web_center.js", "text/javascript; charset=utf-8"),
}


class WebError(Exception):
    """Base class for safe, non-sensitive web lifecycle errors."""


class WebConfigError(WebError, ValueError):
    pass


class WebStartError(WebError, RuntimeError):
    pass


def _json_dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _message(kind, **fields):
    return _json_dumps({"v": PROTOCOL, "type": kind, **fields})


def _state_message(seq, snapshot):
    return _json_dumps({"v": PROTOCOL, "type": "state", "seq": seq, "state": snapshot})


def _error_message(code):
    return _json_dumps({"v": PROTOCOL, "type": "error", "code": code})


def _cookie(name, value, max_age):
    return (
        f"{name}={value}; Max-Age={int(max_age)}; Path=/; Secure; HttpOnly; "
        "SameSite=Lax"
    )


def _clear_cookie(name):
    return _cookie(name, "", 0)


def _parse_cookies(headers):
    out = {}
    for value in headers.get_all("Cookie") or []:
        if not isinstance(value, str):
            continue
        for part in value.split(";"):
            if "=" not in part:
                continue
            name, item = part.split("=", 1)
            name, item = name.strip(), item.strip()
            if name and name not in out:
                out[name] = item
    return out


def _response(status, body=b"", *, content_type="application/json; charset=utf-8", extra=()):
    if isinstance(body, str):
        body = body.encode("utf-8")
    status = int(status)
    pairs = [
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("Pragma", "no-cache"),
        ("Referrer-Policy", "no-referrer"),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", CSP),
        ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
        ("Cross-Origin-Resource-Policy", "same-origin"),
        ("Connection", "close"),
    ]
    pairs.extend(extra)
    return Response(status, HTTPStatus(status).phrase, Headers(pairs), body)


def _error_response(status, code, *, extra=()):
    return _response(status, _json_dumps({"error": code}), extra=extra)


def _json_response(status, payload):
    return _response(status, _json_dumps(payload))


def _certificate_time(value):
    if not isinstance(value, str):
        raise WebConfigError("web certificate unavailable")
    try:
        return datetime.strptime(value, "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=timezone.utc
        ).timestamp()
    except (ValueError, OverflowError):
        raise WebConfigError("web certificate unavailable") from None


def _dns_match(pattern, host):
    pattern = pattern.lower().rstrip(".")
    host = host.lower().rstrip(".")
    if pattern == host:
        return True
    if pattern.startswith("*."):
        suffix = pattern[2:]
        if "." in suffix and host.endswith("." + suffix):
            prefix = host[: -(len(suffix) + 1)]
            return bool(prefix) and "." not in prefix
    return False


def _common_names(info):
    names = []
    for rdn in info.get("subject", ()):
        for item in rdn:
            if (isinstance(item, (tuple, list)) and len(item) == 2
                    and item[0] == "commonName" and isinstance(item[1], str)):
                names.append(item[1])
    return names


def _certificate_host_ok(info, hostname):
    san = info.get("subjectAltName") or ()
    dns, ips = [], []
    for item in san:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        kind, value = item[0], item[1]
        if kind == "DNS" and isinstance(value, str):
            dns.append(value)
        elif kind == "IP Address" and isinstance(value, str):
            ips.append(value)
    try:
        wanted = ipaddress.ip_address(hostname)
    except ValueError:
        patterns = dns or _common_names(info)
        return any(_dns_match(pattern, hostname) for pattern in patterns)
    for value in ips:
        try:
            if ipaddress.ip_address(value) == wanted:
                return True
        except ValueError:
            continue
    return False


def _certificate_allowed(info, hostname, now=None):
    now = time.time() if now is None else now
    not_before = _certificate_time(info.get("notBefore"))
    not_after = _certificate_time(info.get("notAfter"))
    return not_before <= now < not_after and _certificate_host_ok(info, hostname)


def _build_tls_context(certfile, keyfile, hostname):
    certfile, keyfile = Path(certfile), Path(keyfile)
    if not certfile.is_file() or not keyfile.is_file():
        raise WebConfigError("web certificate unavailable")
    try:
        info = ssl._ssl._test_decode_cert(str(certfile))
    except Exception:
        raise WebConfigError("web certificate unavailable") from None
    try:
        allowed = _certificate_allowed(info, hostname, time.time())
    except WebConfigError:
        raise
    except Exception:
        raise WebConfigError("web certificate unavailable") from None
    if not allowed:
        raise WebConfigError("web certificate invalid")
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(certfile), str(keyfile), password=b"")
    except Exception:
        raise WebConfigError("web certificate unavailable") from None
    return context


class _HttpError(Exception):
    def __init__(self, status=400, code="bad_request"):
        self.status = status
        self.code = code
        super().__init__(code)


@dataclass
class _HttpRequest:
    method: str
    target: str
    path: str
    query: str
    version: str
    headers: Headers
    body: bytes = b""
    raw_head: bytes = b""


def _parse_http_head(head):
    if len(head) > MAX_HTTP_HEAD_BYTES:
        raise _HttpError(431, "headers_too_large")
    if not head.endswith(b"\r\n\r\n"):
        raise _HttpError(400, "bad_request")
    lines = head[:-4].split(b"\r\n")
    if not lines:
        raise _HttpError(400, "bad_request")
    try:
        method_b, target_b, version_b = lines[0].split(b" ", 2)
        method = method_b.decode("ascii")
        target = target_b.decode("ascii")
        version = version_b.decode("ascii")
    except (ValueError, UnicodeDecodeError):
        raise _HttpError(400, "bad_request") from None
    if (not method or not target or version not in ("HTTP/1.1", "HTTP/1.0")
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in target)
            or not target.startswith("/")):
        raise _HttpError(400, "bad_request")
    if len(lines) - 1 > 100:
        raise _HttpError(431, "headers_too_large")
    pairs = []
    for line in lines[1:]:
        if not line or line[0] in (32, 9) or b":" not in line:
            raise _HttpError(400, "bad_request")
        name_b, value_b = line.split(b":", 1)
        if not _HEADER_NAME.fullmatch(name_b):
            raise _HttpError(400, "bad_request")
        name = name_b.decode("ascii")
        value = value_b.strip().decode("latin-1")
        if "\x00" in value:
            raise _HttpError(400, "bad_request")
        pairs.append((name, value))
    headers = Headers(pairs)
    if (headers.get_all("Transfer-Encoding") or []):
        raise _HttpError(400, "bad_request")
    lengths = headers.get_all("Content-Length") or []
    if any(not re.fullmatch(r"[0-9]+", item.strip()) for item in lengths):
        raise _HttpError(400, "bad_request")
    unique_lengths = {int(item.strip()) for item in lengths}
    if len(unique_lengths) > 1:
        raise _HttpError(400, "bad_request")
    length = next(iter(unique_lengths), 0)
    if length > MAX_HTTP_BODY_BYTES:
        raise _HttpError(413, "too_large")
    path, _, query = target.partition("?")
    return method, target, path, query, version, headers, length


async def _read_http_request(reader):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
    except asyncio.IncompleteReadError:
        return None
    except asyncio.LimitOverrunError:
        raise _HttpError(431, "headers_too_large") from None
    except asyncio.TimeoutError:
        return None
    method, target, path, query, version, headers, length = _parse_http_head(head)
    body = b""
    if length:
        try:
            body = await asyncio.wait_for(reader.readexactly(length), timeout=5.0)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            raise _HttpError(400, "bad_request") from None
    return _HttpRequest(method, target, path, query, version, headers, body, head)


def _host_ok(headers, origin):
    hosts = headers.get_all("Host") or []
    if len(hosts) != 1:
        return False
    return hosts[0].strip().lower() == urlsplit(origin).netloc.lower()


def _origin_ok(headers, origin):
    origins = headers.get_all("Origin") or []
    return len(origins) == 1 and origins[0] == origin


def _valid_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 128
            and value.strip() == value and value.isprintable())


def _safe_reason(reason):
    if (isinstance(reason, str) and 1 <= len(reason) <= 32
            and all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in reason)):
        return reason
    return "denied"


@dataclass
class _Frame:
    seq: int
    jpeg: bytes
    observed_ms: object


@dataclass
class _Pending:
    id: str
    client: object
    expires: float


@dataclass
class _Active:
    id: str
    client: object
    deadline: float


@dataclass
class _Client:
    channel: object
    session_id: str
    cookie_token: str
    outbox: object
    closed_event: object
    hello_done: bool = False
    frame_in_flight: bool = False
    terminating: bool = False
    closed: bool = False
    disconnected: bool = False
    writer_task: object = None


class _WSChannel:
    """Small adapter around websockets' sans-I/O ServerProtocol."""

    def __init__(self, protocol, reader, writer):
        self.protocol = protocol
        self.reader = reader
        self.writer = writer

    async def flush(self):
        chunks = self.protocol.data_to_send()
        wrote = False
        for chunk in chunks:
            if chunk:
                self.writer.write(chunk)
                wrote = True
        if wrote and not self.writer.is_closing():
            await self.writer.drain()

    async def send_text(self, text):
        if self.protocol.state is not OPEN:
            raise ConnectionError("closed")
        if isinstance(text, str):
            text = text.encode("utf-8")
        self.protocol.send_text(text)
        await self.flush()

    async def send_close(self, code=1000, reason=""):
        if self.protocol.state is OPEN:
            try:
                self.protocol.send_close(CloseCode(int(code)), str(reason)[:120])
            except Exception:
                self.protocol.send_close(CloseCode.INTERNAL_ERROR)
            await self.flush()

    async def abort(self):
        try:
            if not self.writer.is_closing():
                self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


class WebCenter:
    """TLS HTTP/WSS center with one Feishu web session and one media view."""

    def __init__(self, origin, *, app_id, secret, tenant_key, open_id, chat_id=None,
                 host="0.0.0.0", port=443, certfile=None, keyfile=None,
                 static_dir=None, lookup=None, allow_plaintext=False,
                 clock=time.monotonic, wall_clock=time.time,
                 view_ttl=VIEW_TTL, request_ttl=REQUEST_TTL,
                 login_ttl=LOGIN_TTL, session_ttl=SESSION_TTL,
                 max_frame_bytes=MAX_FRAME_BYTES, intent_limit=INTENT_LIMIT,
                 outbox_limit=OUTBOX_LIMIT):
        if type(allow_plaintext) is not bool:
            raise ValueError("invalid plaintext option")
        if not isinstance(host, str) or not host or any(ch.isspace() for ch in host):
            raise ValueError("invalid bind host")
        if type(port) is not int or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("invalid port")
        parsed = parse_origin(origin, allow_plaintext=allow_plaintext, port=port)
        if parsed.scheme == "http" and not is_loopback_host(host):
            raise ValueError("plaintext is loopback only")
        if not all(_required_text(v) for v in (app_id, secret, tenant_key, open_id)):
            raise ValueError("invalid web identity configuration")
        if chat_id is not None and not _required_text(chat_id):
            raise ValueError("invalid chat binding")
        if not callable(clock) or not callable(wall_clock):
            raise ValueError("invalid clock")
        for value in (view_ttl, request_ttl, login_ttl, session_ttl):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError("invalid timing")
        if (type(max_frame_bytes) is not int or max_frame_bytes < 1
                or type(intent_limit) is not int or intent_limit < 1
                or type(outbox_limit) is not int or outbox_limit < 1):
            raise ValueError("invalid limit")

        self._origin = parsed.canonical
        self._scheme = parsed.scheme
        self._origin_host = parsed.host
        self._host = host
        self._port_config = port
        self._actual_port = None
        self._allow_plaintext = allow_plaintext
        self._clock = clock
        self._wall_clock = wall_clock
        self._view_ttl = float(view_ttl)
        self._view_ttl_ms = int(round(self._view_ttl * 1000))
        self._request_ttl = float(request_ttl)
        self._max_frame_bytes = max_frame_bytes
        self._intent_limit = intent_limit
        self._outbox_limit = outbox_limit
        self._chat_id = chat_id
        static_path = Path(static_dir) if static_dir is not None else Path(__file__).parent
        if static_path.exists() and not static_path.is_dir():
            raise WebConfigError("web static directory unavailable")
        self._static_dir = static_path

        if parsed.scheme == "https":
            if not certfile or not keyfile:
                raise WebConfigError("web certificate unavailable")
            self._certfile = Path(certfile)
            self._keyfile = Path(keyfile)
            self._ssl_context = _build_tls_context(certfile, keyfile, parsed.host)
        else:
            self._certfile = None
            self._keyfile = None
            self._ssl_context = None

        self._auth = WebAuth(
            parsed.canonical,
            app_id=app_id,
            secret=secret,
            tenant_key=tenant_key,
            open_id=open_id,
            lookup=lookup,
            clock=clock,
            login_ttl=login_ttl,
            session_ttl=session_ttl,
        )
        self._lock = threading.RLock()
        self._state = None
        self._seq = 0
        self._intents = Queue(maxsize=intent_limit)
        self._clients = {}
        self._pending = None
        self._active = None
        self._latest = None
        self._frame_seq = 0
        self._used_ids = {}
        self._loop = None
        self._loop_thread_id = None
        self._thread = None
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._start_error = None
        self._shutdown_event = None
        self._maintenance_task = None
        self._server = None
        self._connection_tasks = set()
        self._running = False
        self._stopping = False

    # ----- configuration and lifecycle --------------------------------------

    @classmethod
    def from_config(cls, config, home, *, static_dir=None, lookup=None,
                    allow_plaintext=False, clock=time.monotonic,
                    wall_clock=time.time):
        """Build from the existing board config, failing closed on bad input."""
        try:
            if not isinstance(config, dict):
                return None
            section = config.get("web")
            if not isinstance(section, dict):
                return None
            enabled = section.get("enabled", False)
            if not isinstance(enabled, bool) or not enabled:
                return None
            origin = section.get("origin")
            host = section.get("host", "0.0.0.0")
            port = section.get("port", 443)
            if (not isinstance(host, str) or not host
                    or type(port) is not int or isinstance(port, bool)
                    or not 0 <= port <= 65535):
                raise WebConfigError("web configuration invalid")
            parsed = parse_origin(origin, allow_plaintext=allow_plaintext, port=port)
            creds = []
            for key in ("app_id", "secret", "tenant_key", "open_id", "chat_id"):
                value = config.get(key)
                if not _required_text(value):
                    raise WebConfigError("web configuration invalid")
                creds.append(value)
            certfile = keyfile = None
            if parsed.scheme == "https":
                root = Path(home)
                cert_value, key_value = section.get("certfile"), section.get("keyfile")
                if (not isinstance(cert_value, str) or not cert_value
                        or not isinstance(key_value, str) or not key_value):
                    raise WebConfigError("web certificate unavailable")
                cert_path = Path(cert_value)
                key_path = Path(key_value)
                certfile = cert_path if cert_path.is_absolute() else root / cert_path
                keyfile = key_path if key_path.is_absolute() else root / key_path
                if not certfile.is_file() or not keyfile.is_file():
                    raise WebConfigError("web certificate unavailable")
            app_id, secret, tenant_key, open_id, chat_id = creds
            return cls(
                origin,
                app_id=app_id,
                secret=secret,
                tenant_key=tenant_key,
                open_id=open_id,
                chat_id=chat_id,
                host=host,
                port=port,
                certfile=certfile,
                keyfile=keyfile,
                static_dir=static_dir,
                lookup=lookup,
                allow_plaintext=allow_plaintext,
                clock=clock,
                wall_clock=wall_clock,
            )
        except WebConfigError:
            raise
        except Exception:
            raise WebConfigError("web configuration invalid") from None

    @property
    def origin(self):
        with self._lock:
            return self._origin

    @property
    def url(self):
        with self._lock:
            return self._origin + "/"

    @property
    def port(self):
        with self._lock:
            return self._actual_port if self._actual_port is not None else self._port_config

    @property
    def running(self):
        with self._lock:
            return self._running

    @property
    def enabled(self):
        return self._auth.enabled

    @property
    def active_session(self):
        return self._auth.active_session

    def has_active_session(self):
        return self._auth.active_session

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self._running:
                    return
                raise WebStartError("web server unavailable")
            if self._scheme == "https":
                try:
                    self._ssl_context = _build_tls_context(
                        self._certfile, self._keyfile, self._origin_host
                    )
                except WebConfigError:
                    raise WebStartError("web certificate invalid") from None
            self._ready = threading.Event()
            self._stopped = threading.Event()
            self._start_error = None
            self._stopping = False
            self._running = False
            self._actual_port = None
            self._server = None
            self._shutdown_event = None
            thread = threading.Thread(target=self._thread_main, name="edge-web", daemon=True)
            self._thread = thread
            thread.start()
        if not self._ready.wait(5.0):
            loop = self._loop
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(self._signal_shutdown)
                except Exception:
                    pass
            thread.join(timeout=1.0)
            raise WebStartError("web server unavailable")
        with self._lock:
            failed = bool(self._start_error)
        if failed:
            thread.join(timeout=2.0)
            raise WebStartError("web server unavailable")

    def stop(self):
        with self._lock:
            self._stopping = True
            loop = self._loop
            thread = self._thread
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._signal_shutdown)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=6.0)
            if thread.is_alive():
                loop = self._loop
                if loop is not None:
                    try:
                        loop.call_soon_threadsafe(loop.stop)
                    except Exception:
                        pass
                thread.join(timeout=1.0)
        with self._lock:
            if thread is None or not thread.is_alive():
                self._running = False
                self._thread = None
                self._clear_for_shutdown_locked()
            self._stopping = False

    def _signal_shutdown(self):
        event = self._shutdown_event
        if event is not None:
            event.set()

    def _thread_main(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        # Keep TLS handshakes, malformed requests and socket errors out of logs.
        loop.set_exception_handler(lambda _loop, _context: None)
        self._loop = loop
        self._loop_thread_id = threading.get_ident()
        try:
            loop.run_until_complete(self._serve())
        except BaseException:
            self._start_error = "web server unavailable"
            if not self._ready.is_set():
                self._ready.set()
        finally:
            with self._lock:
                self._running = False
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except BaseException:
                pass
            loop.close()
            self._loop = None
            self._loop_thread_id = None
            if not self._ready.is_set():
                self._start_error = "web server unavailable"
                self._ready.set()
            self._stopped.set()

    async def _serve(self):
        self._shutdown_event = asyncio.Event()
        kwargs = dict(host=self._host, port=self._port_config, limit=65536, backlog=16)
        if self._ssl_context is not None:
            kwargs.update(ssl=self._ssl_context, ssl_handshake_timeout=5.0,
                          ssl_shutdown_timeout=1.0)
        server = await asyncio.start_server(self._client_connected, **kwargs)
        self._server = server
        sockets = server.sockets or []
        actual = sockets[0].getsockname()[1] if sockets else self._port_config
        with self._lock:
            self._actual_port = actual
            if self._port_config == 0:
                self._origin = origin_with_port(self._origin, actual)
                self._auth.origin = self._origin
                self._auth.redirect = self._origin + "/oauth/callback"
            self._running = True
        self._maintenance_task = asyncio.create_task(self._maintenance())
        self._ready.set()
        try:
            await self._shutdown_event.wait()
        finally:
            if self._maintenance_task is not None:
                self._maintenance_task.cancel()
                await asyncio.gather(self._maintenance_task, return_exceptions=True)
            with self._lock:
                self._clear_for_shutdown_locked()
                server_obj = self._server
            if server_obj is not None:
                server_obj.close()
                try:
                    await server_obj.wait_closed()
                except Exception:
                    pass
            with self._lock:
                clients = list(self._clients.values())
                tasks = [t for t in list(self._connection_tasks)
                         if t is not asyncio.current_task()]
            if clients:
                await asyncio.gather(
                    *(conn.channel.abort() for conn in clients),
                    return_exceptions=True,
                )
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            with self._lock:
                self._running = False

    async def _maintenance(self):
        while True:
            try:
                await asyncio.sleep(0.05)
                self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    def tick(self):
        """Expire sessions, pending requests and active views deterministically."""
        with self._lock:
            self._tick_locked(self._clock())

    # ----- auth and permission switches -------------------------------------

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        with self._lock:
            self._auth.set_enabled(enabled)
            if not enabled:
                self._invalidate_all_locked("revoked", enqueue_stop=False)

    def invalidate_sessions(self):
        with self._lock:
            self._auth.invalidate_sessions()
            self._invalidate_all_locked("revoked", enqueue_stop=False)

    def _clear_state_locked(self):
        if self._state is not None:
            self._state = None
            self._seq += 1

    def _clear_intents_locked(self):
        while True:
            try:
                self._intents.get_nowait()
            except Empty:
                break

    def _invalidate_all_locked(self, reason, *, enqueue_stop):
        self._clear_intents_locked()
        pending, self._pending = self._pending, None
        if pending is not None:
            self._post_text_locked(
                pending.client,
                _message("view", id=pending.id, status="rejected", reason=reason),
            )
        self._clear_active_locked(reason, notify=True, enqueue_stop=enqueue_stop)
        self._clear_state_locked()
        for conn in list(self._clients.values()):
            self._close_client_locked(conn, 1008, reason)

    def _clear_active_locked(self, reason, *, notify, enqueue_stop):
        active, self._active = self._active, None
        self._latest = None
        if active is None:
            return None
        if notify:
            self._post_text_locked(active.client, _message("end", reason=reason))
        if enqueue_stop:
            self._enqueue_intent_locked({
                "type": "view_stop", "id": active.id, "reason": reason
            }, stop_priority=True)
        return active

    def _on_new_login_locked(self):
        # The old browser session is invalid as soon as WebAuth issues the new
        # token.  End its transport, stop any old view and drop old actions.
        self._clear_intents_locked()
        for conn in list(self._clients.values()):
            self._terminate_conn_locked(conn, "revoked", enqueue_stop=True,
                                        clear_intents=False)

    def _clear_for_shutdown_locked(self):
        self._auth.invalidate_sessions()
        self._clear_intents_locked()
        self._pending = None
        self._active = None
        self._latest = None
        self._frame_seq = 0
        self._used_ids.clear()
        for conn in list(self._clients.values()):
            conn.terminating = True
            conn.closed = True
        self._clear_state_locked()

    # ----- frame/view/state API ---------------------------------------------

    @property
    def state_seq(self):
        with self._lock:
            return self._seq

    @property
    def state(self):
        with self._lock:
            return copy.deepcopy(self._state)

    def set_state(self, snapshot):
        if snapshot is not None and not isinstance(snapshot, dict):
            raise TypeError("state must be a dict or None")
        normalized = None
        if snapshot is not None:
            try:
                normalized = json.loads(_json_dumps(snapshot))
            except (TypeError, ValueError, OverflowError):
                raise TypeError("state must be JSON serializable") from None
        with self._lock:
            self._tick_locked(self._clock())
            seq = self._seq + 1
            self._seq = seq
            self._state = normalized
            text = _state_message(seq, normalized)
            for conn in list(self._clients.values()):
                if conn.hello_done and not conn.closed and not conn.terminating:
                    self._post_text_locked(conn, text)
            return seq

    def view_active(self):
        with self._lock:
            self._tick_locked(self._clock())
            return self._active is not None

    def view_id(self):
        with self._lock:
            self._tick_locked(self._clock())
            return self._active.id if self._active is not None else None

    def view_remaining_ms(self):
        with self._lock:
            now = self._clock()
            self._tick_locked(now)
            active = self._active
            if active is None:
                return 0
            return max(0, int(round((active.deadline - now) * 1000)))

    def activate_view(self, view_id):
        with self._lock:
            now = self._clock()
            self._tick_locked(now)
            pending = self._pending
            if (not self._auth.enabled or pending is None or pending.id != view_id
                    or pending.client.closed or pending.client.terminating
                    or not self._auth.session_token_valid(pending.client.cookie_token)
                    or now >= pending.expires):
                if pending is not None and pending.id == view_id and now >= pending.expires:
                    self._pending = None
                raise ValueError("view request unavailable")
            self._pending = None
            self._active = _Active(view_id, pending.client, now + self._view_ttl)
            self._latest = None
            self._frame_seq = 0
            self._post_text_locked(
                pending.client,
                _message("view", id=view_id, status="active",
                         expiresInMs=self._view_ttl_ms),
            )
            return True

    def deny_view(self, view_id, reason="denied"):
        reason = _safe_reason(reason)
        with self._lock:
            self._tick_locked(self._clock())
            pending = self._pending
            if pending is None or pending.id != view_id:
                return False
            self._pending = None
            self._post_text_locked(
                pending.client,
                _message("view", id=view_id, status="rejected", reason=reason),
            )
            return True

    def end_view(self, reason="ended", from_server=True):
        if reason not in END_REASONS:
            raise ValueError("invalid end reason")
        with self._lock:
            self._tick_locked(self._clock())
            pending, self._pending = self._pending, None
            if pending is not None:
                self._post_text_locked(
                    pending.client,
                    _message("view", id=pending.id, status="rejected", reason=reason),
                )
            active = self._clear_active_locked(
                reason, notify=True, enqueue_stop=not from_server
            )
            return active is not None

    def offer_frame(self, jpeg, observed_ms, *, view_id=None):
        if not isinstance(jpeg, (bytes, bytearray, memoryview)):
            return False
        try:
            data = bytes(jpeg)
        except Exception:
            return False
        if not data or len(data) > self._max_frame_bytes:
            return False
        if (isinstance(observed_ms, bool)
                or not isinstance(observed_ms, (int, float))
                or not math.isfinite(observed_ms) or observed_ms < 0):
            return False
        with self._lock:
            self._tick_locked(self._clock())
            active = self._active
            if active is None or not self._auth.enabled:
                return False
            if view_id is not None and view_id != active.id:
                return False
            self._frame_seq += 1
            self._latest = _Frame(self._frame_seq, data, observed_ms)
            return True

    # ----- bounded intents ---------------------------------------------------

    def _epoch_ms(self):
        try:
            return int(self._wall_clock() * 1000)
        except Exception:
            return int(time.time() * 1000)

    def _enqueue_intent_locked(self, intent, *, stop_priority=False):
        intent.setdefault("at", self._epoch_ms())
        try:
            self._intents.put_nowait(intent)
            return True
        except Full:
            if stop_priority or intent.get("type") == "view_stop":
                try:
                    self._intents.get_nowait()
                except Empty:
                    pass
                try:
                    self._intents.put_nowait(intent)
                    return True
                except Full:
                    return False
            return False

    def take_intent(self, timeout=0.0):
        try:
            if timeout and timeout > 0:
                return self._intents.get(timeout=timeout)
            return self._intents.get_nowait()
        except Empty:
            return None

    def drain_intents(self):
        out = []
        while True:
            try:
                out.append(self._intents.get_nowait())
            except Empty:
                return out

    # ----- expiry ------------------------------------------------------------

    def _prune_used_locked(self, now):
        for key, expires in list(self._used_ids.items()):
            if now >= expires:
                self._used_ids.pop(key, None)

    def _remember_id_locked(self, item_id, now, *, retention=None):
        self._prune_used_locked(now)
        while len(self._used_ids) >= 1024:
            self._used_ids.pop(next(iter(self._used_ids)))
        lifetime = self._request_ttl if retention is None else retention
        self._used_ids[item_id] = now + lifetime

    def _tick_locked(self, now):
        self._prune_used_locked(now)
        expired_view = None
        pending = self._pending
        if pending is not None and now >= pending.expires:
            self._pending = None
            self._post_text_locked(
                pending.client,
                _message("view", id=pending.id, status="rejected", reason="expired"),
            )
        active = self._active
        if active is not None and now >= active.deadline:
            self._active = None
            self._latest = None
            expired_view = active.id
            self._post_text_locked(active.client, _message("end", reason="expired"))
            self._enqueue_intent_locked({
                "type": "view_stop", "id": active.id, "reason": "expired"
            }, stop_priority=True)
        expired = self._auth.expire_session()
        invalid = []
        for conn in list(self._clients.values()):
            if conn.closed or conn.terminating:
                continue
            if (not self._auth.enabled
                    or not self._auth.session_token_valid(conn.cookie_token)):
                invalid.append(conn)
        if expired or invalid:
            self._clear_intents_locked()
            if expired_view is not None:
                self._enqueue_intent_locked({
                    "type": "view_stop", "id": expired_view, "reason": "expired"
                }, stop_priority=True)
            self._clear_state_locked()
            reason = "expired" if self._auth.enabled else "revoked"
            for conn in invalid:
                self._terminate_conn_locked(
                    conn, reason, enqueue_stop=True, clear_intents=False
                )

    def _terminate_conn_locked(self, conn, reason, *, enqueue_stop, clear_intents):
        if conn.terminating or conn.closed:
            return
        if clear_intents:
            self._clear_intents_locked()
        pending = self._pending
        if pending is not None and pending.client is conn:
            self._pending = None
            self._post_text_locked(
                pending.client,
                _message("view", id=pending.id, status="rejected", reason=reason),
            )
        active = self._active
        if active is not None and active.client is conn:
            self._active = None
            self._latest = None
            self._post_text_locked(active.client, _message("end", reason=reason))
            if enqueue_stop:
                self._enqueue_intent_locked({
                    "type": "view_stop", "id": active.id, "reason": reason
                }, stop_priority=True)
        self._close_client_locked(conn, 1008, reason)

    # ----- outbound queues ---------------------------------------------------

    def _post_text_locked(self, conn, text, *, kind="text"):
        if conn is None or conn.closed:
            return False
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(
                self._enqueue_on_loop, conn, (kind, text)
            )
            return True
        except Exception:
            return False

    def _enqueue_on_loop(self, conn, item):
        if conn.closed:
            return
        try:
            conn.outbox.put_nowait(item)
        except asyncio.QueueFull:
            self._abort_on_loop(conn, 1013, "slow")

    def _close_client_locked(self, conn, code, reason):
        if conn is None or conn.terminating or conn.closed:
            return
        conn.terminating = True
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._close_on_loop, conn, int(code), str(reason))
        except Exception:
            pass

    def _close_on_loop(self, conn, code, reason):
        if conn.closed:
            return
        try:
            conn.outbox.put_nowait(("close", code, reason))
        except asyncio.QueueFull:
            self._abort_on_loop(conn, code, reason)

    def _abort_on_loop(self, conn, code, reason):
        conn.terminating = True
        conn.frame_in_flight = False
        loop = asyncio.get_running_loop()
        loop.create_task(self._force_abort(conn, code, reason))

    async def _force_abort(self, conn, code, reason):
        try:
            await conn.channel.send_close(code, reason)
        except Exception:
            pass
        try:
            await asyncio.wait_for(conn.closed_event.wait(), timeout=0.5)
        except Exception:
            await conn.channel.abort()

    async def _writer(self, conn):
        try:
            while True:
                item = await conn.outbox.get()
                kind = item[0]
                if kind == "close":
                    _, code, reason = item
                    try:
                        await conn.channel.send_close(code, reason)
                    except Exception:
                        await conn.channel.abort()
                        return
                    try:
                        await asyncio.wait_for(conn.closed_event.wait(), timeout=1.0)
                    except Exception:
                        await conn.channel.abort()
                    return
                text = item[1]
                try:
                    await conn.channel.send_text(text)
                finally:
                    if kind == "frame":
                        conn.frame_in_flight = False
        except (ConnectionError, ConnectionClosed, OSError, asyncio.CancelledError):
            return
        except Exception:
            try:
                await conn.channel.abort()
            except Exception:
                pass
            return

    async def _write_response(self, writer, response):
        try:
            writer.write(response.serialize())
            await writer.drain()
        except Exception:
            pass

    # ----- HTTP --------------------------------------------------------------

    async def _client_connected(self, reader, writer):
        task = asyncio.current_task()
        self._connection_tasks.add(task)
        try:
            try:
                request = await _read_http_request(reader)
            except _HttpError as exc:
                await self._write_response(
                    writer, _error_response(exc.status, exc.code)
                )
                return
            except Exception:
                return
            if request is None:
                return
            if request.path == "/ws" and request.method == "GET":
                client = await self._upgrade_ws(reader, writer, request)
                if client is not None:
                    await self._run_ws(client, reader, writer)
                return
            try:
                response = await self._handle_http(request)
            except _HttpError as exc:
                response = _error_response(exc.status, exc.code)
            except Exception:
                response = _error_response(500, "internal")
            await self._write_response(writer, response)
        except asyncio.CancelledError:
            pass
        finally:
            self._connection_tasks.discard(task)
            try:
                if not writer.is_closing():
                    writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_http(self, request):
        with self._lock:
            origin = self._origin
        if not _host_ok(request.headers, origin):
            raise _HttpError(403, "forbidden")
        method, path = request.method, request.path
        if path in _ASSETS:
            if method != "GET":
                return _error_response(405, "method_not_allowed", extra=(("Allow", "GET"),))
            name, content_type = _ASSETS[path]
            try:
                target = self._static_dir / name
                if not target.is_file():
                    raise FileNotFoundError
                data = target.read_bytes()
            except OSError:
                return _error_response(404, "not_found")
            return _response(200, data, content_type=content_type)
        if path == "/api/state":
            if method != "GET":
                return _error_response(405, "method_not_allowed", extra=(("Allow", "GET"),))
            with self._lock:
                self._tick_locked(self._clock())
                if not self._auth.enabled:
                    return _error_response(403, "forbidden")
                cookies = _parse_cookies(request.headers)
                token = cookies.get(SESSION_COOKIE)
                if not self._auth.session_token_valid(token):
                    return _error_response(401, "unauthorized")
                snapshot = self._state
                seq = self._seq
            return _json_response(200, {"v": PROTOCOL, "seq": seq, "state": snapshot})
        if path == "/api/logout":
            if method != "POST":
                return _error_response(405, "method_not_allowed", extra=(("Allow", "POST"),))
            with self._lock:
                self._tick_locked(self._clock())
                if not _origin_ok(request.headers, self._origin):
                    return _error_response(403, "forbidden")
                if not self._auth.enabled:
                    return _error_response(403, "forbidden")
                cookies = _parse_cookies(request.headers)
                token = cookies.get(SESSION_COOKIE)
                if not self._auth.session_token_valid(token):
                    return _error_response(401, "unauthorized")
                self._auth.invalidate_sessions()
                self._invalidate_all_locked("revoked", enqueue_stop=False)
            return _response(
                200,
                _json_dumps({"ok": True}),
                extra=(
                    ("Set-Cookie", _clear_cookie(SESSION_COOKIE)),
                    ("Set-Cookie", _clear_cookie(LOGIN_COOKIE)),
                ),
            )
        if path == "/oauth/start":
            if method != "GET":
                return _error_response(405, "method_not_allowed", extra=(("Allow", "GET"),))
            with self._lock:
                self._tick_locked(self._clock())
                if not self._auth.enabled:
                    return _error_response(403, "forbidden")
                try:
                    key, location, ttl = self._auth.begin_login()
                except PermissionError:
                    return _error_response(429, "rate_limited")
            return _response(
                302,
                b"",
                extra=(
                    ("Location", location),
                    ("Set-Cookie", _cookie(LOGIN_COOKIE, key, ttl)),
                ),
            )
        if path == "/oauth/callback":
            if method != "GET":
                return _error_response(405, "method_not_allowed", extra=(("Allow", "GET"),))
            return await self._handle_callback(request)
        return _error_response(404, "not_found")

    def _callback_denied(self):
        return _error_response(
            403,
            "forbidden",
            extra=(("Set-Cookie", _clear_cookie(LOGIN_COOKIE)),),
        )

    async def _handle_callback(self, request):
        query = parse_qs(request.query, keep_blank_values=True)
        cookies = _parse_cookies(request.headers)
        browser = cookies.get(LOGIN_COOKIE)
        if query.get("error") or len(query.get("code", [])) != 1 or len(query.get("state", [])) != 1:
            self._auth.discard_login(browser)
            return self._callback_denied()
        state = query["state"][0]
        code = query["code"][0]
        with self._lock:
            self._tick_locked(self._clock())
            if not self._auth.enabled:
                return self._callback_denied()
            try:
                attempt = self._auth.take_callback_attempt(browser, state, code)
            except PermissionError:
                return self._callback_denied()
        try:
            identity = await self._auth.resolve_attempt(attempt, code)
        except PermissionError:
            return self._callback_denied()
        with self._lock:
            self._tick_locked(self._clock())
            if not self._auth.enabled:
                return self._callback_denied()
            try:
                token = self._auth.finish_login(attempt, identity)
            except PermissionError:
                return self._callback_denied()
            self._on_new_login_locked()
            session_ttl = self._auth.session_ttl
        return _response(
            303,
            b"",
            extra=(
                ("Location", "/"),
                ("Set-Cookie", _cookie(SESSION_COOKIE, token, session_ttl)),
                ("Set-Cookie", _clear_cookie(LOGIN_COOKIE)),
            ),
        )

    # ----- WebSocket handshake and loop --------------------------------------

    async def _upgrade_ws(self, reader, writer, request):
        with self._lock:
            origin = self._origin
            if not _host_ok(request.headers, origin):
                resp = _error_response(403, "forbidden")
            elif request.query:
                resp = _error_response(404, "not_found")
            elif request.version != "HTTP/1.1":
                resp = _error_response(400, "bad_request")
            elif not _origin_ok(request.headers, origin):
                resp = _error_response(403, "forbidden")
            elif not self._auth.enabled:
                resp = _error_response(403, "forbidden")
            else:
                cookies = _parse_cookies(request.headers)
                token = cookies.get(SESSION_COOKIE)
                self._tick_locked(self._clock())
                if not self._auth.session_token_valid(token):
                    resp = _error_response(401, "unauthorized")
                else:
                    resp = None
        if resp is not None:
            await self._write_response(writer, resp)
            return None
        protocol = ServerProtocol(
            origins=[origin],
            extensions=None,
            max_size=MAX_CONTROL_BYTES,
            logger=_QUIET,
        )
        try:
            protocol.receive_data(request.raw_head)
            ws_events = protocol.events_received()
            ws_request = next(
                (event for event in ws_events if isinstance(event, Request)), None
            )
        except Exception:
            ws_request = None
        if ws_request is None:
            await self._write_response(writer, _error_response(400, "bad_request"))
            return None
        handshake = protocol.accept(ws_request)
        if handshake.status_code != 101:
            await self._write_response(
                writer, _error_response(handshake.status_code, "bad_request")
            )
            return None
        protocol.send_response(handshake)
        try:
            chunks = protocol.data_to_send()
            for chunk in chunks:
                if chunk:
                    writer.write(chunk)
            await writer.drain()
        except Exception:
            return None
        with self._lock:
            self._tick_locked(self._clock())
            if not self._auth.enabled or not self._auth.session_token_valid(token):
                closing = True
            else:
                closing = False
                channel = _WSChannel(protocol, reader, writer)
                conn = _Client(
                    channel=channel,
                    session_id=secrets.token_urlsafe(18),
                    cookie_token=token,
                    outbox=asyncio.Queue(maxsize=self._outbox_limit),
                    closed_event=asyncio.Event(),
                )
                self._clients[conn.session_id] = conn
        if closing:
            await _WSChannel(protocol, reader, writer).send_close(1008, "revoked")
            return None
        return conn

    async def _run_ws(self, conn, reader, writer):
        conn.writer_task = asyncio.create_task(self._writer(conn))
        protocol = conn.channel.protocol
        fragment_type = None
        fragment = bytearray()
        failed = False
        try:
            while not conn.closed:
                try:
                    data = await reader.read(65536)
                except asyncio.CancelledError:
                    raise
                except (ConnectionError, OSError):
                    data = b""
                if not data:
                    try:
                        protocol.receive_eof()
                        await conn.channel.flush()
                    except Exception:
                        pass
                    break
                try:
                    protocol.receive_data(data)
                except Exception:
                    try:
                        await conn.channel.flush()
                    except Exception:
                        pass
                    break
                try:
                    await conn.channel.flush()
                except Exception:
                    break
                events = protocol.events_received()
                for frame in events:
                    opcode = frame.opcode
                    if opcode is OP_TEXT or opcode is OP_BINARY:
                        if not frame.fin:
                            fragment_type = opcode
                            fragment = bytearray(frame.data)
                            continue
                        complete_type, complete = opcode, bytes(frame.data)
                    elif opcode is OP_CONT:
                        if fragment_type is None:
                            continue
                        fragment.extend(frame.data)
                        if not frame.fin:
                            continue
                        complete_type, complete = fragment_type, bytes(fragment)
                        fragment_type = None
                        fragment.clear()
                    else:
                        continue
                    if conn.terminating:
                        continue
                    if complete_type is OP_BINARY:
                        with self._lock:
                            self._post_text_locked(conn, _error_message("bad_request"))
                            self._close_client_locked(conn, 1003, "text_required")
                        continue
                    try:
                        text = complete.decode("utf-8")
                    except UnicodeDecodeError:
                        protocol.fail(CloseCode.INVALID_DATA)
                        try:
                            await conn.channel.flush()
                        except Exception:
                            pass
                        failed = True
                        break
                    self._handle_ws_text(conn, text)
                if failed or protocol.parser_exc is not None:
                    break
                if protocol.state is CLOSED:
                    break
                if (protocol.state is CLOSING and protocol.close_sent is not None
                        and protocol.close_rcvd is not None):
                    break
        except asyncio.CancelledError:
            pass
        finally:
            conn.closed = True
            try:
                await conn.channel.abort()
            except Exception:
                pass
            conn.closed_event.set()
            writer_task = conn.writer_task
            if writer_task is not None and not writer_task.done():
                writer_task.cancel()
                await asyncio.gather(writer_task, return_exceptions=True)
            self._disconnect(conn)

    def _disconnect(self, conn):
        with self._lock:
            self._clients.pop(conn.session_id, None)
            if conn.disconnected:
                return
            conn.disconnected = True
            pending = self._pending
            if pending is not None and pending.client is conn:
                self._pending = None
            active = self._active
            if active is not None and active.client is conn:
                self._active = None
                self._latest = None
                self._enqueue_intent_locked({
                    "type": "view_stop", "id": active.id, "reason": "disconnected"
                }, stop_priority=True)

    def _send_error_locked(self, conn, code):
        self._post_text_locked(conn, _error_message(code))

    def _protocol_close_locked(self, conn, error_code, close_code, reason):
        if error_code:
            self._send_error_locked(conn, error_code)
        self._close_client_locked(conn, close_code, reason)

    def _handle_ws_text(self, conn, raw):
        if len(raw.encode("utf-8")) > MAX_CONTROL_BYTES:
            with self._lock:
                self._protocol_close_locked(conn, "bad_request", 1009, "too_large")
            return
        try:
            msg = json.loads(raw)
        except Exception:
            with self._lock:
                self._send_error_locked(conn, "bad_request")
            return
        if not isinstance(msg, dict):
            with self._lock:
                self._send_error_locked(conn, "bad_request")
            return
        with self._lock:
            self._tick_locked(self._clock())
            if conn.terminating or conn.closed:
                return
            if msg.get("v") != PROTOCOL:
                self._protocol_close_locked(conn, "bad_version", 1008, "bad_version")
                return
            if not self._auth.enabled:
                self._protocol_close_locked(conn, "forbidden", 1008, "disabled")
                return
            if not self._auth.session_token_valid(conn.cookie_token):
                self._terminate_conn_locked(
                    conn, "expired", enqueue_stop=True, clear_intents=True
                )
                return
            kind = msg.get("type")
            if not conn.hello_done:
                if kind != "hello":
                    self._protocol_close_locked(conn, "bad_request", 1008, "hello_required")
                    return
                conn.hello_done = True
                self._post_text_locked(
                    conn,
                    _json_dumps({
                        "v": PROTOCOL,
                        "type": "hello",
                        "session": conn.session_id,
                        "seq": self._seq,
                        "state": self._state,
                    }),
                )
                return
            if kind == "hello":
                self._send_error_locked(conn, "bad_request")
            elif kind == "ping":
                self._post_text_locked(conn, _message("pong"))
            elif kind == "state":
                self._post_text_locked(conn, _state_message(self._seq, self._state))
            elif kind == "view":
                self._handle_view_locked(conn, msg)
            elif kind == "frame_request":
                self._handle_frame_request_locked(conn, msg)
            elif kind == "action":
                self._handle_action_locked(conn, msg)
            elif kind == "bye":
                self._handle_bye_locked(conn)
            else:
                self._send_error_locked(conn, "bad_request")

    def _handle_view_locked(self, conn, msg):
        now = self._clock()
        item_id = msg.get("id")
        action = msg.get("action")
        if not _valid_id(item_id) or action not in ("start", "stop"):
            self._send_error_locked(conn, "bad_request")
            return
        if action == "start":
            pending = self._pending
            active = self._active
            if (item_id in self._used_ids
                    or (pending is not None and pending.id == item_id)
                    or (active is not None and active.id == item_id)):
                self._post_text_locked(
                    conn,
                    _message("view", id=item_id, status="rejected", reason="duplicate"),
                )
                return
            # Keep a view id out of reuse through the view and a request-TTL
            # cooldown after its maximum lifetime.
            self._remember_id_locked(
                item_id, now, retention=self._view_ttl + self._request_ttl
            )
            if pending is not None or active is not None:
                self._post_text_locked(
                    conn,
                    _message("view", id=item_id, status="rejected", reason="busy"),
                )
                return
            self._pending = _Pending(item_id, conn, now + self._request_ttl)
            intent = {
                "type": "view_start", "id": item_id, "session": conn.session_id
            }
            if not self._enqueue_intent_locked(intent):
                if self._pending is not None and self._pending.id == item_id:
                    self._pending = None
                self._post_text_locked(
                    conn,
                    _message("view", id=item_id, status="rejected", reason="rate_limited"),
                )
                return
            self._post_text_locked(
                conn, _message("view", id=item_id, status="requested")
            )
            return
        pending = self._pending
        if pending is not None and pending.client is conn and pending.id == item_id:
            self._pending = None
            self._post_text_locked(
                conn, _message("view", id=item_id, status="stopped")
            )
            return
        active = self._active
        if active is not None and active.client is conn and active.id == item_id:
            self._active = None
            self._latest = None
            self._post_text_locked(
                conn, _message("view", id=item_id, status="stopped")
            )
            self._enqueue_intent_locked({
                "type": "view_stop", "id": item_id, "reason": "client_stop"
            }, stop_priority=True)
            return
        self._post_text_locked(
            conn, _message("view", id=item_id, status="rejected", reason="unknown")
        )

    def _handle_frame_request_locked(self, conn, msg):
        n = msg.get("n")
        if type(n) is not int or n < 0:
            self._send_error_locked(conn, "bad_request")
            return
        active = self._active
        if active is None or active.client is not conn:
            self._post_text_locked(
                conn,
                _message("frame", n=n, seq=self._frame_seq, jpeg=None, reason="ended"),
            )
            return
        if self._latest is None or conn.frame_in_flight:
            self._post_text_locked(
                conn,
                _message("frame", n=n, seq=self._frame_seq, jpeg=None, reason="waiting"),
            )
            return
        frame, self._latest = self._latest, None
        text = _json_dumps({
            "v": PROTOCOL,
            "type": "frame",
            "n": n,
            "seq": frame.seq,
            "observedMs": frame.observed_ms,
            "jpeg": base64.b64encode(frame.jpeg).decode("ascii"),
        })
        conn.frame_in_flight = True
        if not self._post_text_locked(conn, text, kind="frame"):
            conn.frame_in_flight = False

    def _handle_action_locked(self, conn, msg):
        now = self._clock()
        item_id = msg.get("id")
        action = msg.get("action")
        if not _valid_id(item_id) or action not in ACTIONS:
            self._send_error_locked(conn, "bad_request")
            return
        pending, active = self._pending, self._active
        if (item_id in self._used_ids
                or (pending is not None and pending.id == item_id)
                or (active is not None and active.id == item_id)):
            self._post_text_locked(
                conn,
                _message("action", id=item_id, status="rejected", reason="duplicate"),
            )
            return
        self._remember_id_locked(item_id, now)
        intent = {"type": "action", "id": item_id, "action": action}
        if not self._enqueue_intent_locked(intent):
            self._post_text_locked(
                conn,
                _message("action", id=item_id, status="rejected", reason="rate_limited"),
            )
            return
        self._post_text_locked(
            conn, _message("action", id=item_id, status="accepted")
        )

    def _handle_bye_locked(self, conn):
        pending = self._pending
        if pending is not None and pending.client is conn:
            self._pending = None
        active = self._active
        if active is not None and active.client is conn:
            self._active = None
            self._latest = None
            self._enqueue_intent_locked({
                "type": "view_stop", "id": active.id, "reason": "disconnected"
            }, stop_priority=True)
        self._close_client_locked(conn, 1000, "bye")

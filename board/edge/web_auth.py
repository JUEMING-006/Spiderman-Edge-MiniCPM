"""Web login, PKCE and single-session state for the board's LAN page.

This module is deliberately transport-free.  It never logs credentials, codes,
state values or session tokens.  The one browser cookie binds an authorization
request; the second cookie is issued only after the provider confirms both the
bound tenant and open_id.  Sessions are fixed at 30 minutes once issued.
"""
import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import inspect
import ipaddress
import re
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit

from spiderman.notifications.feishu_web import (
    AUTHORIZE,
    CHALLENGE as LOGIN_COOKIE,
    PROFILE,
    SESSION as SESSION_COOKIE,
    TOKEN,
)


LOGIN_TTL = 180.0
SESSION_TTL = 1800.0
MAX_PENDING_LOGINS = 16
LOOKUP_TIMEOUT = 10.0

_DNS_NAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*\Z"
)


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_host(host):
    """Return True only for localhost and IP loopback literals."""
    if not isinstance(host, str) or not host:
        return False
    host = host.lower().rstrip(".")
    return _is_loopback(host)


def _format_host(host):
    return "[" + host + "]" if ":" in host else host


@dataclass(frozen=True)
class ParsedOrigin:
    scheme: str
    host: str
    port: int
    canonical: str


def parse_origin(value, *, allow_plaintext=False, port=None):
    """Validate and canonicalize a strict web origin.

    Plain HTTP is accepted only with an explicit test opt-in and a loopback
    hostname.  A configured port, when supplied, must agree with the origin's
    effective port.  Port 0 is a loopback-test convenience and is rewritten
    to the actual bound port once the listener starts.
    """
    if (not isinstance(value, str) or not value or len(value) > 512
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or value.endswith("/") or "?" in value or "#" in value):
        raise ValueError("invalid origin")
    parts = urlsplit(value)
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise ValueError("invalid origin")
    if scheme == "http" and not allow_plaintext:
        raise ValueError("https required")
    if parts.username is not None or parts.password is not None:
        raise ValueError("invalid origin")
    if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError("invalid origin")
    host = parts.hostname
    if not isinstance(host, str) or not host or "%" in host:
        raise ValueError("invalid origin")
    host = host.lower()
    if host.endswith("."):
        raise ValueError("invalid origin")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not host.isascii() or not _DNS_NAME.fullmatch(host):
            raise ValueError("invalid origin") from None
    try:
        explicit = parts.port
    except ValueError:
        raise ValueError("invalid origin") from None
    if explicit is not None and not 0 <= explicit <= 65535:
        raise ValueError("invalid origin")
    if explicit == 0 and not (allow_plaintext and scheme == "http" and port in (0, None)):
        raise ValueError("invalid origin")
    effective = explicit if explicit is not None else (443 if scheme == "https" else 80)
    if port is not None:
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("invalid port")
        if port == 0:
            if not (allow_plaintext and scheme == "http"):
                raise ValueError("port 0 is only for loopback tests")
        elif effective != port:
            raise ValueError("origin and bind port differ")
    if scheme == "http" and not _is_loopback(host):
        raise ValueError("plaintext is loopback only")
    default = 443 if scheme == "https" else 80
    suffix = "" if explicit is None or explicit == default else ":" + str(explicit)
    canonical = scheme + "://" + _format_host(host) + suffix
    return ParsedOrigin(scheme, host, effective, canonical)


def origin_with_port(canonical, port):
    """Return canonical origin for a known bound port, omitting defaults."""
    parts = urlsplit(canonical)
    scheme = parts.scheme.lower()
    host = parts.hostname
    if not host:
        raise ValueError("invalid origin")
    default = 443 if scheme == "https" else 80
    suffix = "" if port == default else ":" + str(int(port))
    return scheme + "://" + _format_host(host) + suffix


def pkce_challenge(verifier):
    """RFC 7636 S256 challenge for a generated ASCII verifier."""
    if not isinstance(verifier, str) or not verifier or not verifier.isascii():
        raise ValueError("invalid verifier")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


@dataclass(frozen=True)
class LoginAttempt:
    key: str = field(repr=False)
    expires: float
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    challenge: str = field(repr=False)
    method: str = "S256"


def _safe_equal(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if len(left) > 2048 or len(right) > 2048:
        return False
    return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _required_text(value, limit=2048):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value.isprintable() and value.strip() == value)


async def exchange_lookup(app_id, secret, redirect, code, verifier):
    """Default identity lookup using optional httpx, never aiohttp.

    Only the tenant and open_id are returned.  The access token and provider
    bodies never leave this function, and failures carry no response text.
    """
    try:
        import httpx
    except Exception:
        raise PermissionError from None
    try:
        timeout = httpx.Timeout(8.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            form = dict(
                grant_type="authorization_code",
                client_id=app_id,
                client_secret=secret,
                code=code,
                redirect_uri=redirect,
                code_verifier=verifier,
            )
            response = await client.post(TOKEN, json=form)
            if response.status_code != 200:
                raise PermissionError
            token_body = response.json()
            token = token_body.get("access_token")
            if (token_body.get("code") != 0 or not isinstance(token, str)
                    or not token or not token.isascii() or not token.isprintable()):
                raise PermissionError
            response = await client.get(
                PROFILE, headers={"Authorization": "Bearer " + token}
            )
            if response.status_code != 200:
                raise PermissionError
            profile = response.json()
            if profile.get("code") != 0:
                raise PermissionError
            data = profile.get("data")
            if not isinstance(data, dict):
                raise PermissionError
            tenant, open_id = data.get("tenant_key"), data.get("open_id")
            if not isinstance(tenant, str) or not isinstance(open_id, str):
                raise PermissionError
            return tenant, open_id
    except PermissionError:
        raise
    except Exception:
        raise PermissionError from None


class WebAuth:
    """Thread-safe login attempts and one fixed-lived browser session."""

    def __init__(self, origin, *, app_id, secret, tenant_key, open_id,
                 lookup=None, clock=time.monotonic, login_ttl=LOGIN_TTL,
                 session_ttl=SESSION_TTL, max_pending=MAX_PENDING_LOGINS,
                 lookup_timeout=LOOKUP_TIMEOUT):
        parsed = parse_origin(origin, allow_plaintext=True)
        if not all(_required_text(v) for v in (app_id, secret, tenant_key, open_id)):
            raise ValueError("invalid web identity configuration")
        if lookup is not None and not callable(lookup):
            raise ValueError("invalid lookup")
        if not callable(clock):
            raise ValueError("invalid clock")
        for value in (login_ttl, session_ttl, lookup_timeout):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not value > 0):
                raise ValueError("invalid timing")
        if type(max_pending) is not int or max_pending < 1:
            raise ValueError("invalid pending limit")
        self.origin = parsed.canonical
        self.redirect = self.origin + "/oauth/callback"
        self.app_id = app_id
        self.secret = secret
        self.tenant_key = tenant_key
        self.open_id = open_id
        self.lookup = lookup or exchange_lookup
        self._clock = clock
        self.login_ttl = float(login_ttl)
        self.session_ttl = float(session_ttl)
        self.lookup_timeout = float(lookup_timeout)
        self._max_pending = max_pending
        self._lock = threading.RLock()
        self._enabled = False
        self._pending = {}
        self._session = None
        self._session_expires = 0.0

    @property
    def enabled(self):
        with self._lock:
            return self._enabled

    @property
    def active_session(self):
        with self._lock:
            self._expire_session_locked(self._clock())
            return bool(self._enabled and self._session is not None)

    def has_active_session(self):
        return self.active_session

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        with self._lock:
            self._enabled = enabled
            if not enabled:
                self._invalidate_locked()

    def _invalidate_locked(self):
        self._session = None
        self._session_expires = 0.0
        self._pending.clear()

    def invalidate_sessions(self):
        with self._lock:
            self._invalidate_locked()

    def clear_pending_logins(self):
        with self._lock:
            self._pending.clear()

    def _prune_pending_locked(self, now):
        for key, attempt in list(self._pending.items()):
            if now >= attempt.expires:
                self._pending.pop(key, None)

    def begin_login(self):
        with self._lock:
            if not self._enabled:
                raise PermissionError
            now = self._clock()
            self._prune_pending_locked(now)
            if len(self._pending) >= self._max_pending:
                raise PermissionError
            for _ in range(4):
                key = secrets.token_urlsafe(32)
                if key not in self._pending:
                    break
            else:
                raise PermissionError
            state = secrets.token_urlsafe(32)
            verifier = secrets.token_urlsafe(32)
            challenge = pkce_challenge(verifier)
            expires = now + self.login_ttl
            self._pending[key] = LoginAttempt(
                key=key,
                expires=expires,
                state=state,
                verifier=verifier,
                challenge=challenge,
            )
            query = urlencode((
                ("client_id", self.app_id),
                ("response_type", "code"),
                ("redirect_uri", self.redirect),
                ("state", state),
                ("code_challenge", challenge),
                ("code_challenge_method", "S256"),
            ))
            return key, AUTHORIZE + "?" + query, self.login_ttl

    def discard_login(self, browser):
        if not isinstance(browser, str) or not browser:
            return
        with self._lock:
            self._pending.pop(browser, None)

    @staticmethod
    def _check_pkce(attempt):
        if attempt.method != "S256":
            raise PermissionError
        try:
            expected = pkce_challenge(attempt.verifier)
        except ValueError:
            raise PermissionError from None
        if not _safe_equal(expected, attempt.challenge):
            raise PermissionError

    def take_callback_attempt(self, browser, state, code):
        """Consume one browser-bound attempt before any provider lookup."""
        with self._lock:
            if not self._enabled:
                raise PermissionError
            if not isinstance(browser, str) or not browser:
                raise PermissionError
            attempt = self._pending.pop(browser, None)
            if attempt is None:
                raise PermissionError
            now = self._clock()
            if now >= attempt.expires:
                raise PermissionError
            if (not isinstance(state, str) or not state.isascii()
                    or not _safe_equal(state, attempt.state)):
                raise PermissionError
            if (not isinstance(code, str) or not code.isascii()
                    or not 0 < len(code) <= 1024 or not code.isprintable()):
                raise PermissionError
            self._check_pkce(attempt)
            return attempt

    async def resolve_attempt(self, attempt, code):
        """Call the injected provider lookup with bounded time and no leaks."""
        try:
            result = self.lookup(
                self.app_id, self.secret, self.redirect, code, attempt.verifier
            )
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=self.lookup_timeout)
            return result
        except Exception:
            raise PermissionError from None

    def finish_login(self, attempt, identity):
        """Check bound identity and issue the one fixed-lived session."""
        with self._lock:
            if not self._enabled:
                raise PermissionError
            now = self._clock()
            if now >= attempt.expires:
                raise PermissionError
            self._check_pkce(attempt)
            if not isinstance(identity, (tuple, list)) or len(identity) != 2:
                raise PermissionError
            tenant, open_id = identity
            if not (_safe_equal(tenant, self.tenant_key)
                    and _safe_equal(open_id, self.open_id)):
                raise PermissionError
            token = secrets.token_urlsafe(32)
            self._session = token
            self._session_expires = now + self.session_ttl
            self._pending.clear()
            return token

    async def verify_callback(self, browser, state, code):
        attempt = self.take_callback_attempt(browser, state, code)
        identity = await self.resolve_attempt(attempt, code)
        return self.finish_login(attempt, identity)

    def _expire_session_locked(self, now):
        if self._session is not None and now >= self._session_expires:
            self._session = None
            self._session_expires = 0.0
            return True
        return False

    def expire_session(self):
        with self._lock:
            return self._expire_session_locked(self._clock())

    def session_token_valid(self, token):
        with self._lock:
            self._expire_session_locked(self._clock())
            if not self._enabled or self._session is None:
                return False
            if not isinstance(token, str) or not token or len(token) > 2048:
                return False
            return _safe_equal(token, self._session)

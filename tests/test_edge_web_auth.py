"""Synthetic authorization tests; no Feishu network, real credentials or hardware."""
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from board.edge.web_auth import (
    LOGIN_COOKIE,
    LOGIN_TTL,
    SESSION_COOKIE,
    SESSION_TTL,
    WebAuth,
    is_loopback_host,
    parse_origin,
    pkce_challenge,
)
from board.edge.web_server import WebCenter
from spiderman.notifications.feishu_web import AUTHORIZE


ORIGIN = "https://studio.example.test"
APP_ID = "cli_synthetic"
SECRET = "synthetic-secret-value-not-real"
TENANT = "tenant_synthetic"
OPEN_ID = "ou_synthetic"
CHAT_ID = "oc_synthetic"


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class AuthPrimitiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.lookup = AsyncMock(return_value=(TENANT, OPEN_ID))
        self.auth = WebAuth(
            ORIGIN,
            app_id=APP_ID,
            secret=SECRET,
            tenant_key=TENANT,
            open_id=OPEN_ID,
            lookup=self.lookup,
            clock=self.clock,
        )
        self.auth.set_enabled(True)

    async def login(self):
        key, url, ttl = self.auth.begin_login()
        query = parse_qs(urlsplit(url).query)
        token = await self.auth.verify_callback(key, query["state"][0], "synthetic-code")
        return token, key, query

    async def test_disabled_by_default_and_requires_explicit_enable(self):
        self.auth.set_enabled(False)
        self.assertFalse(self.auth.enabled)
        self.assertFalse(self.auth.active_session)
        with self.assertRaises(PermissionError):
            self.auth.begin_login()
        self.assertFalse(self.auth.session_token_valid("anything"))
        self.auth.set_enabled(True)
        self.assertTrue(self.auth.enabled)
        key, _, _ = self.auth.begin_login()
        self.assertTrue(key)
        self.auth.set_enabled(False)
        self.assertFalse(self.auth.enabled)
        with self.assertRaises(PermissionError):
            self.auth.take_callback_attempt(key, "state", "code")
        with self.assertRaises(TypeError):
            self.auth.set_enabled(1)

    async def test_pkce_s256_binding_and_one_time_state(self):
        key, url, ttl = self.auth.begin_login()
        self.assertEqual(ttl, LOGIN_TTL)
        self.assertTrue(url.startswith(AUTHORIZE + "?"))
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["redirect_uri"], [ORIGIN + "/oauth/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertNotIn(SECRET, url)
        state = query["state"][0]
        challenge = query["code_challenge"][0]
        token = await self.auth.verify_callback(key, state, "synthetic-code")
        self.assertEqual(self.lookup.await_count, 1)
        args = self.lookup.await_args.args
        self.assertEqual(args[:4], (
            APP_ID, SECRET, ORIGIN + "/oauth/callback", "synthetic-code"
        ))
        verifier = args[4]
        self.assertNotEqual(verifier, challenge)
        self.assertEqual(pkce_challenge(verifier), challenge)
        self.assertTrue(self.auth.session_token_valid(token))
        self.assertTrue(self.auth.active_session)
        # A repeated callback is rejected before another provider lookup.
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback(key, state, "synthetic-code")
        self.assertEqual(self.lookup.await_count, 1)
        self.assertTrue(self.auth.session_token_valid(token))

    async def test_wrong_state_and_invalid_code_reject_without_lookup(self):
        key, url, _ = self.auth.begin_login()
        state = parse_qs(urlsplit(url).query)["state"][0]
        # Wrong browser binding does not touch the pending attempt.
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback("other-browser", state, "code")
        self.lookup.assert_not_awaited()
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback(key, "wrong-state", "code")
        self.lookup.assert_not_awaited()
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback(key, state, "code")
        self.lookup.assert_not_awaited()
        # A second browser attempt with an empty code is also one-time.
        key2, url2, _ = self.auth.begin_login()
        state2 = parse_qs(urlsplit(url2).query)["state"][0]
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback(key2, state2, "")
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback(key2, state2, "late-code")
        self.lookup.assert_not_awaited()

    async def test_wrong_tenant_user_and_malformed_profile_are_rejected(self):
        for profile in (("other-tenant", OPEN_ID), (TENANT, "ou_other"),
                        (TENANT,), ("", OPEN_ID), None):
            self.lookup.return_value = profile
            key, url, _ = self.auth.begin_login()
            state = parse_qs(urlsplit(url).query)["state"][0]
            with self.assertRaises(PermissionError) as raised:
                await self.auth.verify_callback(key, state, "synthetic-code")
            self.assertFalse(self.auth.active_session)
            message = str(raised.exception)
            self.assertNotIn(SECRET, message)
            self.assertNotIn("synthetic-code", message)
            self.assertNotIn(state, message)

    async def test_provider_and_pkce_failures_become_empty_permission_errors(self):
        self.lookup.side_effect = RuntimeError("provider body with " + SECRET)
        key, url, _ = self.auth.begin_login()
        state = parse_qs(urlsplit(url).query)["state"][0]
        with self.assertRaises(PermissionError) as raised:
            await self.auth.verify_callback(key, state, "synthetic-code")
        self.assertEqual(str(raised.exception), "")
        self.assertFalse(self.auth.active_session)
        self.lookup.side_effect = None
        self.lookup.return_value = (TENANT, OPEN_ID)
        key, url, _ = self.auth.begin_login()
        state = parse_qs(urlsplit(url).query)["state"][0]
        attempt = self.auth.take_callback_attempt(key, state, "synthetic-code")
        broken = type(attempt)(attempt.key, attempt.expires, attempt.state,
                               attempt.verifier, "not-the-challenge")
        with self.assertRaises(PermissionError):
            self.auth.finish_login(broken, (TENANT, OPEN_ID))

    async def test_login_request_expires_after_three_minutes(self):
        key, url, _ = self.auth.begin_login()
        state = parse_qs(urlsplit(url).query)["state"][0]
        self.clock.advance(LOGIN_TTL)
        with self.assertRaises(PermissionError):
            await self.auth.verify_callback(key, state, "synthetic-code")
        self.lookup.assert_not_awaited()
        self.assertFalse(self.auth.active_session)

    async def test_session_is_fixed_thirty_minutes_not_sliding(self):
        token, _, _ = await self.login()
        self.clock.advance(1000)
        self.assertTrue(self.auth.session_token_valid(token))
        self.assertTrue(self.auth.active_session)
        self.clock.advance(799.9)
        self.assertTrue(self.auth.session_token_valid(token))
        self.clock.advance(0.2)
        self.assertFalse(self.auth.session_token_valid(token))
        self.assertFalse(self.auth.active_session)
        self.assertEqual(SESSION_TTL, 1800.0)

    async def test_new_login_replaces_single_session_and_invalidation_clears(self):
        first, _, _ = await self.login()
        second, _, _ = await self.login()
        self.assertNotEqual(first, second)
        self.assertFalse(self.auth.session_token_valid(first))
        self.assertTrue(self.auth.session_token_valid(second))
        self.auth.invalidate_sessions()
        self.assertFalse(self.auth.session_token_valid(second))
        self.assertTrue(self.auth.enabled)
        self.assertFalse(self.auth.active_session)
        third, _, _ = await self.login()
        self.assertTrue(self.auth.session_token_valid(third))
        self.auth.set_enabled(False)
        self.assertFalse(self.auth.session_token_valid(third))
        self.auth.set_enabled(True)
        self.assertFalse(self.auth.session_token_valid(third))

    async def test_pending_login_requests_are_bounded(self):
        keys = []
        for _ in range(16):
            key, _, _ = self.auth.begin_login()
            keys.append(key)
        with self.assertRaises(PermissionError):
            self.auth.begin_login()
        self.clock.advance(LOGIN_TTL)
        key, _, _ = self.auth.begin_login()
        self.assertTrue(key)


class OriginTests(unittest.TestCase):
    def test_origin_validation_and_canonicalization(self):
        self.assertEqual(parse_origin("https://Host.Example:443").canonical,
                         "https://host.example")
        self.assertEqual(parse_origin("https://host.example:8443", port=8443).canonical,
                         "https://host.example:8443")
        self.assertEqual(parse_origin("https://127.0.0.1:8443", port=8443).port, 8443)
        self.assertEqual(parse_origin("http://127.0.0.1:3000", allow_plaintext=True,
                                      port=3000).canonical, "http://127.0.0.1:3000")
        self.assertTrue(is_loopback_host("localhost"))
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("::1"))
        self.assertFalse(is_loopback_host("192.168.1.10"))
        bad = [
            "http://host.example", "https://user@host.example", "https://host.example/",
            "https://host.example/path", "https://host.example?x", "https://host.example#x",
            "https://host example", "https://host..example", "https://*.example",
            "https://[::1", "ftp://host.example", "",
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_origin(value)
        with self.assertRaises(ValueError):
            parse_origin("http://192.168.1.2:3000", allow_plaintext=True, port=3000)
        with self.assertRaises(ValueError):
            parse_origin("https://host.example:8443", port=443)
        with self.assertRaises(ValueError):
            parse_origin("https://host.example", port=8443)
        with self.assertRaises(ValueError):
            parse_origin("https://host.example", port=0)


class AuthHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.static = Path(self.tmp.name)
        self.clock = FakeClock()
        self.lookup = AsyncMock(return_value=(TENANT, OPEN_ID))
        self.port = free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.center = WebCenter(
            self.origin,
            app_id=APP_ID,
            secret=SECRET,
            tenant_key=TENANT,
            open_id=OPEN_ID,
            chat_id=CHAT_ID,
            host="127.0.0.1",
            port=self.port,
            static_dir=self.static,
            lookup=self.lookup,
            allow_plaintext=True,
            clock=self.clock,
        )
        self.addCleanup(self.center.stop)
        self.center.set_enabled(True)
        self.center.start()

    def request(self, method, path, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            connection.close()

    @staticmethod
    def cookies(headers, name=None):
        values = [value for key, value in headers if key.lower() == "set-cookie"]
        if name is not None:
            values = [value for value in values if value.startswith(name + "=")]
        return values

    def begin(self):
        status, headers, body = self.request("GET", "/oauth/start")
        self.assertEqual(status, 302)
        location = dict(headers)["Location"]
        cookie_headers = self.cookies(headers, LOGIN_COOKIE)
        self.assertEqual(len(cookie_headers), 1)
        cookie = cookie_headers[0].split(";", 1)[0]
        return cookie, cookie_headers[0], location, headers, body

    def finish(self, cookie, state, code="synthetic-code", extra=""):
        return self.request(
            "GET",
            f"/oauth/callback?{extra}code={code}&state={state}",
            {"Cookie": cookie},
        )

    def login(self):
        cookie, _, location, _, _ = self.begin()
        state = parse_qs(urlsplit(location).query)["state"][0]
        status, headers, _ = self.finish(cookie, state)
        self.assertEqual(status, 303)
        session_headers = self.cookies(headers, SESSION_COOKIE)
        self.assertEqual(len(session_headers), 1)
        return session_headers[0].split(";", 1)[0]

    def test_browser_cookie_pkce_callback_cookie_flags_and_no_cache(self):
        status, headers, body = self.request("GET", "/api/state")
        self.assertEqual(status, 401)
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")
        self.assertEqual(dict(headers)["Referrer-Policy"], "no-referrer")
        self.assertEqual(dict(headers)["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", dict(headers)["Content-Security-Policy"])
        self.assertNotIn(b"state", body)
        self.assertEqual(body, b'{"error":"unauthorized"}')

        cookie, raw_cookie, location, headers, _ = self.begin()
        self.assertTrue(location.startswith(AUTHORIZE + "?"))
        lower_cookie = raw_cookie.lower()
        for flag in ("secure", "httponly", "samesite=lax", "path=/", "max-age=180"):
            self.assertIn(flag, lower_cookie)
        self.assertNotIn("domain=", lower_cookie)
        query = parse_qs(urlsplit(location).query)
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["redirect_uri"], [self.origin + "/oauth/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")
        self.assertNotIn(SECRET, location)

        # Missing browser cookie, caller cancellation and wrong identity all fail.
        state = query["state"][0]
        status, _, body = self.request(
            "GET", f"/oauth/callback?code=code&state={state}"
        )
        self.assertEqual(status, 403)
        self.assertNotIn(b"state", body)
        cancel_cookie, _, cancel_location, _, _ = self.begin()
        cancel_state = parse_qs(urlsplit(cancel_location).query)["state"][0]
        status, headers, body = self.request(
            "GET",
            f"/oauth/callback?error=access_denied&state={cancel_state}",
            {"Cookie": cancel_cookie},
        )
        self.assertEqual(status, 403)
        self.assertNotIn(cancel_state.encode(), body)
        status, headers, body = self.finish(cancel_cookie, cancel_state)
        self.assertEqual(status, 403)
        self.assertEqual(self.cookies(headers, SESSION_COOKIE), [])
        self.lookup.assert_not_awaited()

        for wrong in (("wrong-tenant", OPEN_ID), (TENANT, "ou_wrong")):
            self.lookup.return_value = wrong
            wrong_cookie, _, wrong_location, _, _ = self.begin()
            wrong_state = parse_qs(urlsplit(wrong_location).query)["state"][0]
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                status, headers, body = self.finish(wrong_cookie, wrong_state)
            self.assertEqual(status, 403)
            self.assertEqual(self.cookies(headers, SESSION_COOKIE), [])
            self.assertNotIn(b"state", body)
            self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
            self.assertNotIn(wrong_state, out.getvalue() + err.getvalue())
            self.assertEqual(self.request("GET", "/api/state")[0], 401)

        self.lookup.return_value = (TENANT, OPEN_ID)
        good_cookie, _, good_location, _, _ = self.begin()
        good_state = parse_qs(urlsplit(good_location).query)["state"][0]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status, headers, body = self.finish(good_cookie, good_state)
        self.assertEqual(status, 303)
        self.assertEqual(dict(headers)["Location"], "/")
        session_headers = self.cookies(headers, SESSION_COOKIE)
        self.assertEqual(len(session_headers), 1)
        raw_session = session_headers[0]
        session_cookie = raw_session.split(";", 1)[0]
        lower_session = raw_session.lower()
        for flag in ("secure", "httponly", "samesite=lax", "path=/", "max-age=1800"):
            self.assertIn(flag, lower_session)
        self.assertNotIn("domain=", lower_session)
        # The challenge cookie is cleared, never turned into a session.
        cleared = self.cookies(headers, LOGIN_COOKIE)
        self.assertEqual(len(cleared), 1)
        self.assertIn("max-age=0", cleared[0].lower())
        self.assertNotIn(b"state", body)
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
        self.assertNotIn("synthetic-code", out.getvalue() + err.getvalue())
        self.assertNotIn(session_cookie.split("=", 1)[1], out.getvalue() + err.getvalue())

        # Repeating the successful callback cannot mint another session.
        status, headers, body = self.finish(good_cookie, good_state)
        self.assertEqual(status, 403)
        self.assertEqual(self.cookies(headers, SESSION_COOKIE), [])
        # The original session remains valid.
        self.assertEqual(self.center.set_state({"armed": True, "people": 2}), 1)
        status, headers, body = self.request(
            "GET", "/api/state", {"Cookie": session_cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")
        self.assertEqual(dict(headers)["Content-Security-Policy"],
                         "default-src 'none'; style-src 'self'; script-src 'self'; "
                         "connect-src 'self'; img-src 'self' data: blob:; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        payload = json.loads(body)
        self.assertEqual(payload, {"v": "lan-web-v1", "seq": 1,
                                   "state": {"armed": True, "people": 2}})
        self.assertNotIn(SECRET, body.decode())
        self.assertNotIn(session_cookie.split("=", 1)[1], body.decode())

        # Logout is same-origin only and clears the session cookie.
        status, _, _ = self.request("POST", "/api/logout", {"Cookie": session_cookie})
        self.assertEqual(status, 403)
        status, _, _ = self.request(
            "POST", "/api/logout",
            {"Cookie": session_cookie, "Origin": "https://other.example"},
        )
        self.assertEqual(status, 403)
        status, headers, body = self.request(
            "POST", "/api/logout",
            {"Cookie": session_cookie, "Origin": self.origin},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"ok":true}')
        self.assertTrue(any("max-age=0" in value.lower()
                            for value in self.cookies(headers, SESSION_COOKIE)))
        self.assertEqual(self.request("GET", "/api/state",
                                      {"Cookie": session_cookie})[0], 401)

    def test_disabled_returns_403_and_invalidation_clears_old_cookie(self):
        session = self.login()
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 200)
        self.center.set_enabled(False)
        self.assertFalse(self.center.enabled)
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 403)
        self.assertEqual(self.request("GET", "/oauth/start")[0], 403)
        self.center.set_enabled(True)
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 401)
        session = self.login()
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 200)
        self.center.invalidate_sessions()
        self.assertTrue(self.center.enabled)
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 401)
        self.assertFalse(self.center.active_session)

    def test_fixed_session_expiry_in_http(self):
        session = self.login()
        self.clock.advance(1000)
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 200)
        self.clock.advance(800)
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": session})[0], 401)
        self.assertFalse(self.center.active_session)

    def test_wrong_host_and_missing_state_do_not_leak(self):
        status, _, _ = self.request("GET", "/api/state", {"Host": "other.example"})
        self.assertEqual(status, 403)
        # Challenge cookie alone is not a web session.
        cookie, _, _, _, _ = self.begin()
        self.assertEqual(self.request("GET", "/api/state",
                                      {"Cookie": cookie})[0], 401)
        status, _, body = self.request(
            "GET", "/oauth/callback?code=x&state=", {"Cookie": cookie}
        )
        self.assertEqual(status, 403)
        self.assertNotIn(b"state", body)


if __name__ == "__main__":
    unittest.main()

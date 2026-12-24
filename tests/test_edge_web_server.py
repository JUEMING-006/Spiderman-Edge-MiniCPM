"""Loopback HTTP/WSS contract tests with synthetic identity and media data."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPSConnection
from importlib.util import find_spec
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import threading
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from board.edge.web_server import (
    CSP,
    PROTOCOL,
    REQUEST_TTL,
    WebCenter,
    WebConfigError,
    WebStartError,
    _certificate_allowed,
)


APP_ID = "cli_synthetic"
SECRET = "synthetic-secret-value-not-real"
TENANT = "tenant_synthetic"
OPEN_ID = "ou_synthetic"
CHAT_ID = "oc_synthetic"
SYNTHETIC_CREDS = dict(
    app_id=APP_ID,
    secret=SECRET,
    tenant_key=TENANT,
    open_id=OPEN_ID,
    chat_id=CHAT_ID,
)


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


class LoopbackCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.static = Path(self.tmp.name)
        (self.static / "web_center.html").write_text(
            "<!doctype html><title>合成值守</title><link rel='stylesheet' href='/web_center.css'>"
            "<script src='/web_center.js'></script>",
            "utf-8",
        )
        (self.static / "web_center.css").write_text("body{color:#111}", "utf-8")
        (self.static / "web_center.js").write_text(
            "console.log('synthetic page');", "utf-8"
        )
        self.clock = FakeClock()
        self.wall = [1700000000.123]
        self.lookup = AsyncMock(return_value=(TENANT, OPEN_ID))
        self.port = free_port()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.center = WebCenter(
            self.origin,
            **SYNTHETIC_CREDS,
            host="127.0.0.1",
            port=self.port,
            static_dir=self.static,
            lookup=self.lookup,
            allow_plaintext=True,
            clock=self.clock,
            wall_clock=lambda: self.wall[0],
        )
        self.addCleanup(self.center.stop)
        self.center.set_enabled(True)
        self.center.start()
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws"

    def request(self, method, path, headers=None, body=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            connection.close()

    @staticmethod
    def set_cookie(headers, name):
        values = [value for key, value in headers
                  if key.lower() == "set-cookie" and value.startswith(name + "=")]
        return values

    def login(self):
        status, headers, _ = self.request("GET", "/oauth/start")
        self.assertEqual(status, 302)
        raw_cookie = self.set_cookie(headers, "__Host-studio-login")[0]
        cookie = raw_cookie.split(";", 1)[0]
        location = dict(headers)["Location"]
        state = parse_qs(urlsplit(location).query)["state"][0]
        status, headers, _ = self.request(
            "GET",
            f"/oauth/callback?code=synthetic-code&state={state}",
            {"Cookie": cookie},
        )
        self.assertEqual(status, 303)
        raw_session = self.set_cookie(headers, "__Host-studio")[0]
        return raw_session.split(";", 1)[0]

    def connect_ws(self, cookie=None, origin="__default__", **kwargs):
        headers = {"Cookie": cookie} if cookie else None
        chosen_origin = self.origin if origin == "__default__" else origin
        return connect(
            self.ws_url,
            origin=chosen_origin,
            additional_headers=headers,
            open_timeout=3,
            close_timeout=1,
            **kwargs,
        )

    @staticmethod
    def send(ws, payload):
        ws.send(json.dumps(payload))

    @staticmethod
    def recv(ws, timeout=2):
        return json.loads(ws.recv(timeout=timeout))

    def hello(self, ws):
        self.send(ws, {"v": PROTOCOL, "type": "hello"})
        reply = self.recv(ws)
        self.assertEqual(reply["type"], "hello")
        self.assertEqual(reply["v"], PROTOCOL)
        self.assertTrue(isinstance(reply["session"], str) and reply["session"])
        return reply

    def open_client(self, cookie=None):
        cookie = cookie or self.login()
        ws = self.connect_ws(cookie)
        self.addCleanup(lambda: self._quiet_close(ws))
        hello = self.hello(ws)
        return ws, cookie, hello

    @staticmethod
    def _quiet_close(ws):
        try:
            ws.close()
        except Exception:
            pass

    def start_view(self, ws, view_id):
        self.send(ws, {"v": PROTOCOL, "type": "view", "id": view_id,
                       "action": "start"})
        reply = self.recv(ws)
        self.assertEqual(reply, {"v": PROTOCOL, "type": "view",
                                 "id": view_id, "status": "requested"})
        return reply


class StaticAndConfigTests(LoopbackCase):
    def test_static_assets_headers_csp_and_cache(self):
        for path, name, content_type in (
            ("/", "web_center.html", "text/html; charset=utf-8"),
            ("/web_center.css", "web_center.css", "text/css; charset=utf-8"),
            ("/web_center.js", "web_center.js", "text/javascript; charset=utf-8"),
        ):
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(body, (self.static / name).read_bytes())
            lower = {key.lower(): value for key, value in headers}
            self.assertEqual(lower["content-type"], content_type)
            self.assertEqual(lower["cache-control"], "no-store")
            self.assertEqual(lower["referrer-policy"], "no-referrer")
            self.assertEqual(lower["x-content-type-options"], "nosniff")
            self.assertEqual(lower["content-security-policy"], CSP)
            self.assertNotIn(SECRET, body.decode("utf-8"))
            self.assertNotIn(TENANT, body.decode("utf-8"))
        status, headers, body = self.request("GET", "/web_center.html")
        self.assertEqual(status, 200)
        self.assertEqual(body, (self.static / "web_center.html").read_bytes())
        status, _, body = self.request("GET", "/missing.js")
        self.assertEqual(status, 404)
        self.assertEqual(body, b'{"error":"not_found"}')
        status, headers, _ = self.request("POST", "/")
        self.assertEqual(status, 405)
        self.assertEqual(dict(headers)["Allow"], "GET")

    def test_from_config_missing_disabled_invalid_and_busy_port_fail_closed(self):
        self.assertIsNone(WebCenter.from_config({}, self.static))
        disabled = {**SYNTHETIC_CREDS, "web": {"enabled": False}}
        self.assertIsNone(WebCenter.from_config(disabled, self.static))
        for section in (
            {"enabled": True},
            {"enabled": True, "origin": "not-an-origin"},
            {"enabled": True, "origin": "https://studio.example.test"},
            {"enabled": True, "origin": "https://studio.example.test",
             "certfile": "missing.pem", "keyfile": "missing.key"},
            {"enabled": True, "origin": "http://studio.example.test:8080",
             "port": 8080, "host": "0.0.0.0"},
            {"enabled": True, "origin": f"http://127.0.0.1:{self.port}",
             "port": self.port, "host": "0.0.0.0"},
        ):
            with self.subTest(section=section):
                config = {**SYNTHETIC_CREDS, "web": section}
                with self.assertRaises(WebConfigError):
                    WebCenter.from_config(
                        config, self.static,
                        allow_plaintext=section.get("origin", "").startswith("http://"),
                    )
        # A positive loopback config uses only the existing board fields.
        port = free_port()
        config = {
            **SYNTHETIC_CREDS,
            "web": {"enabled": True, "origin": f"http://127.0.0.1:{port}",
                    "host": "127.0.0.1", "port": port},
        }
        center = WebCenter.from_config(
            config, self.static, static_dir=self.static,
            lookup=self.lookup, allow_plaintext=True,
        )
        self.assertIsNotNone(center)
        self.assertFalse(center.enabled)
        center.set_enabled(True)
        center.start()
        self.addCleanup(center.stop)
        self.assertTrue(center.running)

        # A busy port raises a safe startup error and leaves the center stopped.
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            busy_port = busy.getsockname()[1]
            blocked = WebCenter(
                f"http://127.0.0.1:{busy_port}", **SYNTHETIC_CREDS,
                host="127.0.0.1", port=busy_port, static_dir=self.static,
                lookup=self.lookup, allow_plaintext=True,
            )
            self.addCleanup(blocked.stop)
            blocked.set_enabled(True)
            with self.assertRaises(WebStartError) as raised:
                blocked.start()
            self.assertNotIn(SECRET, str(raised.exception))
            self.assertFalse(blocked.running)

    def test_certificate_rule_rejects_expiry_future_and_hostname_mismatch(self):
        now = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc).timestamp()
        info = {
            "notBefore": "Dec 23 09:00:00 2026 GMT",
            "notAfter": "Dec 23 11:00:00 2026 GMT",
            "subjectAltName": [("DNS", "studio.example.test"),
                               ("DNS", "*.edge.example.test"),
                               ("IP Address", "127.0.0.1")],
            "subject": ((("commonName", "ignored.example.test"),),),
        }
        self.assertTrue(_certificate_allowed(info, "studio.example.test", now))
        self.assertTrue(_certificate_allowed(info, "a.edge.example.test", now))
        self.assertTrue(_certificate_allowed(info, "127.0.0.1", now))
        self.assertFalse(_certificate_allowed(info, "a.b.edge.example.test", now))
        self.assertFalse(_certificate_allowed(info, "other.example.test", now))
        self.assertFalse(_certificate_allowed(info, "studio.example.test", now - 3601))
        self.assertFalse(_certificate_allowed(info, "studio.example.test", now + 3600))

    @unittest.skipUnless(find_spec("cryptography"),
                         "optional cryptography needed for a real TLS fixture")
    def test_real_tls_https_and_wss_and_certificate_fail_closed(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        def make_cert(folder, *, before, after, sans):
            key = ec.generate_private_key(ec.SECP256R1())
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic")])
            cert = (
                x509.CertificateBuilder()
                .subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(before).not_valid_after(after)
                .add_extension(x509.SubjectAlternativeName(sans), critical=False)
                .sign(key, hashes.SHA256())
            )
            cert_path = folder / "cert.pem"
            key_path = folder / "key.pem"
            cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            key_path.write_bytes(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
            return cert_path, key_path

        now = datetime.now(timezone.utc)
        good_dir = self.static / "good"
        good_dir.mkdir()
        cert, key = make_cert(
            good_dir,
            before=now - timedelta(minutes=5),
            after=now + timedelta(days=1),
            sans=[x509.IPAddress(ipaddress.ip_address("127.0.0.1"))],
        )
        # Valid config and actual TLS/WSS loopback round trip.
        port = free_port()
        origin = f"https://127.0.0.1:{port}"
        config = {
            **SYNTHETIC_CREDS,
            "web": {"enabled": True, "origin": origin, "host": "127.0.0.1",
                    "port": port, "certfile": str(cert), "keyfile": str(key)},
        }
        center = WebCenter.from_config(
            config, self.static, static_dir=self.static, lookup=self.lookup,
            clock=self.clock, wall_clock=lambda: self.wall[0],
        )
        self.assertIsNotNone(center)
        self.assertFalse(center.enabled)
        center.set_enabled(True)
        center.start()
        self.addCleanup(center.stop)
        self.assertTrue(center.running)
        self.assertIs(center._ssl_context.minimum_version, ssl.TLSVersion.TLSv1_2)
        context = ssl.create_default_context(cafile=str(cert))
        connection = HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
        finally:
            connection.close()
        # Login over HTTPS, then HELLO/PING over WSS with the trusted fixture.
        connection = HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
        try:
            connection.request("GET", "/oauth/start")
            response = connection.getresponse()
            headers = response.getheaders()
            response.read()
        finally:
            connection.close()
        cookie = self.set_cookie(headers, "__Host-studio-login")[0].split(";", 1)[0]
        state = parse_qs(urlsplit(dict(headers)["Location"]).query)["state"][0]
        connection = HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
        try:
            connection.request("GET", f"/oauth/callback?code=synthetic-code&state={state}",
                               headers={"Cookie": cookie})
            response = connection.getresponse()
            headers = response.getheaders()
            response.read()
            self.assertEqual(response.status, 303)
        finally:
            connection.close()
        session = self.set_cookie(headers, "__Host-studio")[0].split(";", 1)[0]
        with connect(
            f"wss://127.0.0.1:{port}/ws", ssl=context, origin=origin,
            additional_headers={"Cookie": session}, open_timeout=3, close_timeout=1,
        ) as ws:
            ws.send(json.dumps({"v": PROTOCOL, "type": "hello"}))
            reply = json.loads(ws.recv(timeout=2))
            self.assertEqual(reply["type"], "hello")

        # Expired and wrong-host certificates are rejected by from_config.
        expired_dir = self.static / "expired"
        expired_dir.mkdir()
        expired_cert, expired_key = make_cert(
            expired_dir,
            before=now - timedelta(days=2),
            after=now - timedelta(days=1),
            sans=[x509.IPAddress(ipaddress.ip_address("127.0.0.1"))],
        )
        mismatch_dir = self.static / "mismatch"
        mismatch_dir.mkdir()
        mismatch_cert, mismatch_key = make_cert(
            mismatch_dir,
            before=now - timedelta(minutes=5),
            after=now + timedelta(days=1),
            sans=[x509.DNSName("other.example.test")],
        )
        for certificate, private_key in (
            (expired_cert, expired_key), (mismatch_cert, mismatch_key)
        ):
            bad_port = free_port()
            bad = {
                **SYNTHETIC_CREDS,
                "web": {"enabled": True, "origin": f"https://127.0.0.1:{bad_port}",
                        "port": bad_port, "certfile": str(certificate),
                        "keyfile": str(private_key)},
            }
            with self.assertRaises(WebConfigError):
                WebCenter.from_config(bad, self.static, static_dir=self.static)
        # Removing the certificate before start also prevents listening.
        removed_dir = self.static / "removed"
        removed_dir.mkdir()
        cert2, key2 = make_cert(
            removed_dir,
            before=now - timedelta(minutes=5),
            after=now + timedelta(days=1),
            sans=[x509.IPAddress(ipaddress.ip_address("127.0.0.1"))],
        )
        p2 = free_port()
        removed = WebCenter(
            f"https://127.0.0.1:{p2}", **SYNTHETIC_CREDS, host="127.0.0.1",
            port=p2, certfile=cert2, keyfile=key2, static_dir=self.static,
            lookup=self.lookup,
        )
        self.addCleanup(removed.stop)
        cert2.unlink()
        with self.assertRaises(WebStartError):
            removed.start()
        self.assertFalse(removed.running)


class WebSocketContractTests(LoopbackCase):
    def test_ws_handshake_requires_exact_origin_cookie_and_enabled(self):
        cookie = self.login()
        wrong_origins = [
            "https://127.0.0.1:" + str(self.port),
            self.origin + "/",
            "http://127.0.0.1:1",
            None,
        ]
        for origin in wrong_origins:
            with self.subTest(origin=origin):
                with self.assertRaises(InvalidStatus) as raised:
                    self.connect_ws(cookie, origin=origin)
                self.assertEqual(raised.exception.response.status_code, 403)
        with self.assertRaises(InvalidStatus) as raised:
            self.connect_ws(None)
        self.assertEqual(raised.exception.response.status_code, 401)
        with self.assertRaises(InvalidStatus) as raised:
            self.connect_ws("__Host-studio=wrong")
        self.assertEqual(raised.exception.response.status_code, 401)
        with self.assertRaises(InvalidStatus) as raised:
            connect(f"{self.ws_url}?extra=1", origin=self.origin,
                    additional_headers={"Cookie": cookie}, open_timeout=3)
        self.assertEqual(raised.exception.response.status_code, 404)
        # Disabled returns 403 and invalidates the old cookie.
        self.center.set_enabled(False)
        with self.assertRaises(InvalidStatus) as raised:
            self.connect_ws(cookie)
        self.assertEqual(raised.exception.response.status_code, 403)
        self.center.set_enabled(True)
        with self.assertRaises(InvalidStatus) as raised:
            self.connect_ws(cookie)
        self.assertEqual(raised.exception.response.status_code, 401)

    def test_hello_state_ping_bad_type_version_and_binary(self):
        self.assertEqual(self.center.set_state({"armed": False, "note": "合成"}), 1)
        ws, cookie, hello = self.open_client()
        self.assertEqual(hello["seq"], 1)
        self.assertEqual(hello["state"], {"armed": False, "note": "合成"})
        # State broadcasts only after hello and carries the current sequence.
        self.assertEqual(self.center.set_state({"armed": True, "people": 2}), 2)
        pushed = self.recv(ws)
        self.assertEqual(pushed, {"v": PROTOCOL, "type": "state", "seq": 2,
                                  "state": {"armed": True, "people": 2}})
        self.send(ws, {"v": PROTOCOL, "type": "state"})
        self.assertEqual(self.recv(ws), pushed)
        self.send(ws, {"v": PROTOCOL, "type": "ping"})
        self.assertEqual(self.recv(ws), {"v": PROTOCOL, "type": "pong"})
        for bad in (
            {"v": PROTOCOL, "type": "unknown"},
            {"v": PROTOCOL, "type": "hello"},
            {"v": PROTOCOL, "type": "view", "id": "v", "action": "reboot"},
            {"v": PROTOCOL, "type": "view", "id": "", "action": "start"},
            {"v": PROTOCOL, "type": "frame_request", "n": "1"},
            {"v": PROTOCOL, "type": "action", "id": "a", "action": "reboot"},
        ):
            self.send(ws, bad)
            self.assertEqual(self.recv(ws),
                             {"v": PROTOCOL, "type": "error", "code": "bad_request"})
        ws.send("{")
        self.assertEqual(self.recv(ws),
                         {"v": PROTOCOL, "type": "error", "code": "bad_request"})
        # An error does not poison a healthy connection.
        self.send(ws, {"v": PROTOCOL, "type": "ping"})
        self.assertEqual(self.recv(ws), {"v": PROTOCOL, "type": "pong"})
        # None is a valid offline/unknown state and increments seq.
        self.assertEqual(self.center.set_state(None), 3)
        self.assertEqual(self.recv(ws), {"v": PROTOCOL, "type": "state",
                                         "seq": 3, "state": None})
        with self.assertRaises(TypeError):
            self.center.set_state("not-a-dict")
        self.assertEqual(self.center.state_seq, 3)

        with self.connect_ws(cookie) as second:
            self.hello(second)
            self.send(second, {"v": "lan-web-v2", "type": "ping"})
            self.assertEqual(self.recv(second),
                             {"v": PROTOCOL, "type": "error", "code": "bad_version"})
            with self.assertRaises(ConnectionClosed) as closed:
                second.recv(timeout=2)
            self.assertEqual(closed.exception.rcvd.code, 1008)

        with self.connect_ws(cookie) as third:
            self.hello(third)
            third.send(b'{"v":"lan-web-v1","type":"ping"}')
            self.assertEqual(self.recv(third),
                             {"v": PROTOCOL, "type": "error", "code": "bad_request"})
            with self.assertRaises(ConnectionClosed) as closed:
                third.recv(timeout=2)
            self.assertEqual(closed.exception.rcvd.code, 1003)

    def test_oversized_control_message_is_closed_as_too_big(self):
        ws, _, _ = self.open_client()
        payload = json.dumps({
            "v": PROTOCOL, "type": "ping", "padding": "x" * 17000
        })
        self.assertGreater(len(payload.encode()), 16 * 1024)
        try:
            ws.send(payload)
            with self.assertRaises(ConnectionClosed) as closed:
                ws.recv(timeout=2)
        except ConnectionClosed as exc:
            closed = type("Closed", (), {"exception": exc})()
        self.assertEqual(closed.exception.rcvd.code, 1009)

    def test_view_lifecycle_latest_frame_no_repeat_and_old_id_reuse(self):
        ws, _, hello = self.open_client()
        self.assertFalse(self.center.view_active())
        self.assertIsNone(self.center.view_id())
        self.assertEqual(self.center.view_remaining_ms(), 0)
        self.start_view(ws, "view-1")
        intents = self.center.drain_intents()
        self.assertEqual(intents, [{
            "type": "view_start", "id": "view-1",
            "session": hello["session"], "at": 1700000000123,
        }])
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.center.take_intent(), None)
        self.assertTrue(self.center.activate_view("view-1"))
        active = self.recv(ws)
        self.assertEqual(active, {"v": PROTOCOL, "type": "view",
                                  "id": "view-1", "status": "active",
                                  "expiresInMs": 120000})
        self.assertTrue(self.center.view_active())
        self.assertEqual(self.center.view_id(), "view-1")
        self.assertEqual(self.center.view_remaining_ms(), 120000)
        for invalid in ("view-1", "unknown", "", None):
            with self.assertRaises((ValueError, PermissionError)):
                self.center.activate_view(invalid)
        self.clock.advance(30)
        self.assertEqual(self.center.view_remaining_ms(), 90000)

        self.assertFalse(self.center.offer_frame(b"", 1, view_id="view-1"))
        self.assertFalse(self.center.offer_frame(b"x" * (2 * 1024 * 1024 + 1), 1,
                                                 view_id="view-1"))
        self.assertFalse(self.center.offer_frame("not-bytes", 1, view_id="view-1"))
        self.assertFalse(self.center.offer_frame(b"x", 1, view_id="wrong"))
        self.assertFalse(self.center.offer_frame(b"x", True, view_id="view-1"))
        first = b"\xff\xd8first\xff\xd9"
        second = b"\xff\xd8second\xff\xd9"
        third = b"\xff\xd8third\xff\xd9"
        self.assertTrue(self.center.offer_frame(first, 101, view_id="view-1"))
        self.assertTrue(self.center.offer_frame(second, 102, view_id="view-1"))
        self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": 7})
        frame = self.recv(ws)
        self.assertEqual(frame, {
            "v": PROTOCOL, "type": "frame", "n": 7, "seq": 2,
            "observedMs": 102, "jpeg": base64.b64encode(second).decode("ascii"),
        })
        # The same frame is cleared after one response; the first is never replayed.
        self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": 8})
        self.assertEqual(self.recv(ws), {
            "v": PROTOCOL, "type": "frame", "n": 8, "seq": 2, "jpeg": None,
            "reason": "waiting",
        })
        self.assertTrue(self.center.offer_frame(third, 103))  # None means active view
        self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": 9})
        self.assertEqual(self.recv(ws), {
            "v": PROTOCOL, "type": "frame", "n": 9, "seq": 3,
            "observedMs": 103, "jpeg": base64.b64encode(third).decode("ascii"),
        })
        self.send(ws, {"v": PROTOCOL, "type": "view", "id": "view-1",
                       "action": "stop"})
        self.assertEqual(self.recv(ws), {"v": PROTOCOL, "type": "view",
                                         "id": "view-1", "status": "stopped"})
        self.assertEqual(self.center.drain_intents(), [{
            "type": "view_stop", "id": "view-1", "reason": "client_stop",
            "at": 1700000000123,
        }])
        self.assertFalse(self.center.view_active())
        self.assertIsNone(self.center.view_id())
        self.assertEqual(self.center.view_remaining_ms(), 0)
        self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": 10})
        self.assertEqual(self.recv(ws), {
            "v": PROTOCOL, "type": "frame", "n": 10, "seq": 3, "jpeg": None,
            "reason": "ended",
        })
        # A completed request id cannot be reused in the cooldown window.
        self.send(ws, {"v": PROTOCOL, "type": "view", "id": "view-1",
                       "action": "start"})
        self.assertEqual(self.recv(ws), {
            "v": PROTOCOL, "type": "view", "id": "view-1",
            "status": "rejected", "reason": "duplicate",
        })
        with self.assertRaises((ValueError, PermissionError)):
            self.center.activate_view("view-1")

    def test_busy_second_client_pending_expiry_and_deny(self):
        cookie = self.login()
        ws1 = self.connect_ws(cookie)
        ws2 = self.connect_ws(cookie)
        self.addCleanup(lambda: self._quiet_close(ws1))
        self.addCleanup(lambda: self._quiet_close(ws2))
        hello1, hello2 = self.hello(ws1), self.hello(ws2)
        self.assertNotEqual(hello1["session"], hello2["session"])
        self.start_view(ws1, "first")
        self.assertEqual(len(self.center.drain_intents()), 1)
        self.send(ws2, {"v": PROTOCOL, "type": "view", "id": "second",
                        "action": "start"})
        self.assertEqual(self.recv(ws2), {
            "v": PROTOCOL, "type": "view", "id": "second",
            "status": "rejected", "reason": "busy",
        })
        self.assertEqual(self.center.drain_intents(), [])
        self.center.activate_view("first")
        self.assertEqual(self.recv(ws1)["status"], "active")
        self.send(ws2, {"v": PROTOCOL, "type": "view", "id": "third",
                        "action": "start"})
        self.assertEqual(self.recv(ws2)["reason"], "busy")
        self.send(ws2, {"v": PROTOCOL, "type": "frame_request", "n": 1})
        self.assertEqual(self.recv(ws2)["reason"], "ended")
        self.send(ws2, {"v": PROTOCOL, "type": "view", "id": "first",
                        "action": "stop"})
        self.assertEqual(self.recv(ws2)["status"], "rejected")
        self.assertTrue(self.center.view_active())
        self.assertEqual(self.center.view_id(), "first")
        self.send(ws1, {"v": PROTOCOL, "type": "view", "id": "first",
                        "action": "stop"})
        self.assertEqual(self.recv(ws1)["status"], "stopped")
        self.center.drain_intents()

        # A pending request expires without activation and cannot be used later.
        self.start_view(ws1, "pending-expiry")
        self.center.drain_intents()
        self.clock.advance(REQUEST_TTL)
        self.center.tick()
        self.assertEqual(self.recv(ws1), {
            "v": PROTOCOL, "type": "view", "id": "pending-expiry",
            "status": "rejected", "reason": "expired",
        })
        with self.assertRaises((ValueError, PermissionError)):
            self.center.activate_view("pending-expiry")
        self.assertFalse(self.center.view_active())

        self.start_view(ws1, "denied")
        self.center.drain_intents()
        self.assertTrue(self.center.deny_view("denied", "denied"))
        self.assertEqual(self.recv(ws1), {
            "v": PROTOCOL, "type": "view", "id": "denied",
            "status": "rejected", "reason": "denied",
        })
        self.assertFalse(self.center.deny_view("denied", "denied"))
        with self.assertRaises((ValueError, PermissionError)):
            self.center.activate_view("denied")

    def test_active_expiry_end_view_disconnect_and_bye(self):
        ws, cookie, _ = self.open_client()
        self.start_view(ws, "expiry")
        self.center.drain_intents()
        self.center.activate_view("expiry")
        self.recv(ws)
        self.clock.advance(120.0)
        # Maintenance expires the grant automatically without waiting 120 seconds.
        self.assertEqual(self.recv(ws, timeout=2), {
            "v": PROTOCOL, "type": "end", "reason": "expired",
        })
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.center.view_remaining_ms(), 0)
        self.assertEqual(self.center.drain_intents(), [{
            "type": "view_stop", "id": "expiry", "reason": "expired",
            "at": 1700000000123,
        }])
        self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": 1})
        self.assertEqual(self.recv(ws)["reason"], "ended")

        # Server-initiated end does not bounce a view_stop to Monitor.
        self.start_view(ws, "privacy-2")
        self.center.drain_intents()
        self.center.activate_view("privacy-2")
        self.recv(ws)
        self.assertTrue(self.center.end_view("privacy", from_server=True))
        self.assertEqual(self.recv(ws), {
            "v": PROTOCOL, "type": "end", "reason": "privacy",
        })
        self.assertEqual(self.center.drain_intents(), [])
        self.assertFalse(self.center.view_active())
        with self.assertRaises(ValueError):
            self.center.end_view("not-a-reason")

        # from_server=False explicitly queues a stop intent.
        self.start_view(ws, "external-stop")
        self.center.drain_intents()
        self.center.activate_view("external-stop")
        self.recv(ws)
        self.assertTrue(self.center.end_view("revoked", from_server=False))
        self.assertEqual(self.recv(ws)["type"], "end")
        self.assertEqual(self.center.drain_intents(), [{
            "type": "view_stop", "id": "external-stop", "reason": "revoked",
            "at": 1700000000123,
        }])

        # Disconnecting an active viewer clears media and queues a stop intent.
        self.start_view(ws, "disconnect")
        self.center.drain_intents()
        self.center.activate_view("disconnect")
        self.recv(ws)
        ws.close()
        deadline = time.monotonic() + 2.5
        while self.center.view_active() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.center.drain_intents(), [{
            "type": "view_stop", "id": "disconnect", "reason": "disconnected",
            "at": 1700000000123,
        }])

        # bye behaves like a clean disconnect and closes the socket.
        ws2 = self.connect_ws(cookie)
        self.addCleanup(lambda: self._quiet_close(ws2))
        self.hello(ws2)
        self.start_view(ws2, "bye-view")
        self.center.drain_intents()
        self.center.activate_view("bye-view")
        self.recv(ws2)
        self.send(ws2, {"v": PROTOCOL, "type": "bye"})
        with self.assertRaises(ConnectionClosed):
            ws2.recv(timeout=2)
        deadline = time.monotonic() + 2.5
        while self.center.view_active() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.center.drain_intents(), [{
            "type": "view_stop", "id": "bye-view", "reason": "disconnected",
            "at": 1700000000123,
        }])

    def test_action_queue_is_bounded_and_intents_have_at_only(self):
        ws, _, _ = self.open_client()
        for index in range(16):
            action = ("photo", "watch_start", "watch_stop", "all_stop")[index % 4]
            self.send(ws, {"v": PROTOCOL, "type": "action",
                           "id": f"act-{index}", "action": action})
            self.assertEqual(self.recv(ws), {
                "v": PROTOCOL, "type": "action", "id": f"act-{index}",
                "status": "accepted",
            })
        first = self.center.take_intent()
        self.assertEqual(first, {
            "type": "action", "id": "act-0", "action": "photo",
            "at": 1700000000123,
        })
        self.send(ws, {"v": PROTOCOL, "type": "action",
                       "id": "act-16", "action": "watch_start"})
        self.assertEqual(self.recv(ws)["status"], "accepted")
        self.send(ws, {"v": PROTOCOL, "type": "action",
                       "id": "act-17", "action": "photo"})
        self.assertEqual(self.recv(ws), {
            "v": PROTOCOL, "type": "action", "id": "act-17",
            "status": "rejected", "reason": "rate_limited",
        })
        queued = self.center.drain_intents()
        self.assertEqual(len(queued), 16)
        self.assertTrue(all(set(item) == {"type", "id", "action", "at"}
                            for item in queued))
        self.assertTrue(all(item["at"] == 1700000000123 for item in queued))
        self.assertEqual(self.center.take_intent(), None)
        self.send(ws, {"v": PROTOCOL, "type": "action",
                       "id": "act-0", "action": "photo"})
        self.assertEqual(self.recv(ws)["reason"], "duplicate")
        self.assertEqual(self.center.drain_intents(), [])

    def test_logout_invalidate_and_disable_close_ws_and_end_media(self):
        ws, cookie, _ = self.open_client()
        self.start_view(ws, "logout-view")
        self.center.drain_intents()
        self.center.activate_view("logout-view")
        self.recv(ws)
        status, headers, _ = self.request(
            "POST", "/api/logout", {"Cookie": cookie, "Origin": self.origin}
        )
        self.assertEqual(status, 200)
        received = []
        try:
            while True:
                received.append(self.recv(ws))
        except ConnectionClosed as closed:
            self.assertEqual(closed.rcvd.code, 1008)
        self.assertIn({"v": PROTOCOL, "type": "end", "reason": "revoked"}, received)
        self.assertFalse(self.center.view_active())
        self.assertFalse(self.center.active_session)
        self.assertEqual(self.center.drain_intents(), [])

        cookie = self.login()
        ws2 = self.connect_ws(cookie)
        self.addCleanup(lambda: self._quiet_close(ws2))
        self.hello(ws2)
        self.start_view(ws2, "invalidate-view")
        self.center.drain_intents()
        self.center.activate_view("invalidate-view")
        self.recv(ws2)
        self.center.invalidate_sessions()
        received = []
        try:
            while True:
                received.append(self.recv(ws2))
        except ConnectionClosed as closed:
            self.assertEqual(closed.rcvd.code, 1008)
        self.assertIn({"v": PROTOCOL, "type": "end", "reason": "revoked"}, received)
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": cookie})[0], 401)

        cookie = self.login()
        ws3 = self.connect_ws(cookie)
        self.addCleanup(lambda: self._quiet_close(ws3))
        self.hello(ws3)
        self.start_view(ws3, "disable-view")
        self.center.drain_intents()
        self.center.activate_view("disable-view")
        self.recv(ws3)
        self.center.set_enabled(False)
        received = []
        try:
            while True:
                received.append(self.recv(ws3))
        except ConnectionClosed as closed:
            self.assertEqual(closed.rcvd.code, 1008)
        self.assertIn({"v": PROTOCOL, "type": "end", "reason": "revoked"}, received)
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": cookie})[0], 403)

    def test_new_login_replaces_old_session_and_stops_old_media(self):
        old_ws, old_cookie, _ = self.open_client()
        self.assertTrue(self.center.active_session)
        self.start_view(old_ws, "old-session-view")
        self.center.drain_intents()
        self.center.activate_view("old-session-view")
        self.recv(old_ws)
        new_cookie = self.login()
        received = []
        try:
            while True:
                received.append(self.recv(old_ws))
        except ConnectionClosed as closed:
            self.assertEqual(closed.rcvd.code, 1008)
        self.assertIn({"v": PROTOCOL, "type": "end", "reason": "revoked"}, received)
        self.assertFalse(self.center.view_active())
        self.assertEqual(self.center.drain_intents(), [{
            "type": "view_stop", "id": "old-session-view", "reason": "revoked",
            "at": 1700000000123,
        }])
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": old_cookie})[0], 401)
        self.assertEqual(self.request("GET", "/api/state", {"Cookie": new_cookie})[0], 200)
        self.assertTrue(self.center.active_session)

    def test_slow_consumer_is_bounded_and_receives_at_most_one_frame(self):
        ws, _, _ = self.open_client()
        self.start_view(ws, "slow")
        self.center.drain_intents()
        self.center.activate_view("slow")
        self.recv(ws)
        with self.center._lock:
            conn = next(iter(self.center._clients.values()))
        original = conn.channel.send_text
        frame_started = threading.Event()
        frame_submissions = 0

        async def slow_send(text):
            nonlocal frame_submissions
            if '"type":"frame"' in text and '"jpeg":"' in text:
                frame_submissions += 1
                frame_started.set()
                await asyncio.sleep(0.35)
            await original(text)

        conn.channel.send_text = slow_send
        self.assertTrue(self.center.offer_frame(os.urandom(4096), 501, view_id="slow"))
        self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": 0})
        self.assertTrue(frame_started.wait(1))
        # Do not read while issuing many requests: the outbox is bounded, and
        # only one frame response may ever be in flight per connection.
        # Backpressure may abort the connection while these sends are still in
        # progress, so the 1013 close can be observed by either operation.
        frames = 0
        received = 0
        closed = None
        for number in range(1, 40):
            try:
                self.send(ws, {"v": PROTOCOL, "type": "frame_request", "n": number})
            except ConnectionClosed as exc:
                closed = exc.rcvd.code if exc.rcvd else None
                break
        try:
            while True:
                message = self.recv(ws, timeout=3)
                received += 1
                if message.get("type") == "frame" and message.get("jpeg") is not None:
                    frames += 1
        except ConnectionClosed as exc:
            if closed is None:
                closed = exc.rcvd.code if exc.rcvd else None
        except TimeoutError:
            pass
        self.assertLessEqual(frames, 1)
        self.assertLessEqual(received, 40)
        self.assertEqual(frame_submissions, 1)
        self.assertEqual(closed, 1013)
        # The abort path also clears media and informs Monitor.
        deadline = time.monotonic() + 2.5
        while self.center.view_active() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.center.view_active())
        stop = self.center.take_intent()
        self.assertEqual(stop["type"], "view_stop")
        self.assertEqual(stop["id"], "slow")
        self.assertEqual(stop["reason"], "disconnected")


if __name__ == "__main__":
    unittest.main()

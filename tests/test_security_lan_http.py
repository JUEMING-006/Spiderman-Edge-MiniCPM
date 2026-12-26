import json
import threading
import unittest
import urllib.error
import urllib.request

from spiderman.security.lan.server import (
    create_server,
    is_trusted_client,
)


ADMIN_TOKEN = "admin-test-token-0123456789abcdef"
REPORT = {
    "version": "security-v1",
    "checked_at_ms": 1_100,
    "summary": {
        "normal": True,
        "events": 0,
        "warning": 0,
        "critical": 0,
        "unknown": 0,
    },
    "events": [],
    "limitations": [],
}


class Clock:
    def __init__(self):
        self.value = 1_000

    def __call__(self):
        return self.value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


class LanHttpTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temporary = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.server = create_server(
            "127.0.0.1", 0,
            data_dir=self.temporary.name,
            admin_token=ADMIN_TOKEN,
            clock=self.clock,
            quiet=True,
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(NoRedirect())

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def request(self, method, path, body=None, token=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=3) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def json_request(self, method, path, body=None, token=None):
        status, headers, raw = self.request(method, path, body, token)
        return status, headers, json.loads(raw.decode("utf-8"))

    def test_private_client_rules_and_dashboard_headers(self):
        self.assertTrue(is_trusted_client("127.0.0.1"))
        self.assertTrue(is_trusted_client("192.168.1.20"))
        self.assertTrue(is_trusted_client("10.0.0.5"))
        self.assertFalse(is_trusted_client("8.8.8.8"))
        status, headers, raw = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"LAN Security", raw)
        self.assertNotIn(ADMIN_TOKEN.encode(), raw)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("no-store", headers["Cache-Control"])
        status, _, script = self.request("GET", "/dashboard.js")
        self.assertEqual(status, 200)
        self.assertNotIn(b"localStorage", script)
        self.assertNotIn(b"sessionStorage", script)
        self.assertIn(b"lan-security-v1", script)

    def test_pair_enroll_heartbeat_command_result_and_revoke(self):
        status, _, error = self.json_request(
            "POST", "/api/v1/pairing-codes",
            {"version": "lan-security-v1"})
        self.assertEqual(status, 401)
        self.assertEqual(error["error"]["code"], "unauthorized")

        status, _, pairing = self.json_request(
            "POST", "/api/v1/pairing-codes",
            {"version": "lan-security-v1"}, ADMIN_TOKEN)
        self.assertEqual(status, 201)
        self.assertRegex(pairing["code"], r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")

        status, _, enrolled = self.json_request(
            "POST", "/api/v1/devices/enroll",
            {
                "version": "lan-security-v1",
                "code": pairing["code"],
                "label": "工作室电脑 A",
                "agent_version": "lan-agent-v1",
                "capabilities": ["security.check"],
            },
        )
        self.assertEqual(status, 201)
        device_id = enrolled["device_id"]
        device_token = enrolled["device_token"]

        status, _, heartbeat = self.json_request(
            "POST", "/api/v1/agent/heartbeat",
            {
                "version": "lan-security-v1",
                "agent_version": "lan-agent-v1", "status": "ready",
            },
            device_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(heartbeat["commands"], [])

        status, _, overview = self.json_request(
            "GET", "/api/v1/overview", token=ADMIN_TOKEN)
        self.assertEqual(status, 200)
        self.assertTrue(overview["devices"][0]["online"])
        self.assertEqual(overview["devices"][0]["last_ip"], "127.0.0.1")

        status, _, command = self.json_request(
            "POST", f"/api/v1/devices/{device_id}/commands",
            {"version": "lan-security-v1", "action": "security.check"}, ADMIN_TOKEN)
        self.assertEqual(status, 201)
        status, _, heartbeat = self.json_request(
            "POST", "/api/v1/agent/heartbeat",
            {
                "version": "lan-security-v1",
                "agent_version": "lan-agent-v1", "status": "ready",
            },
            device_token,
        )
        self.assertEqual(
            heartbeat["commands"][0]["command_id"], command["command_id"])

        status, _, accepted = self.json_request(
            "POST", "/api/v1/agent/results",
            {
                "version": "lan-security-v1",
                "command_id": command["command_id"], "report": REPORT,
            },
            device_token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(accepted["accepted"])
        status, _, overview = self.json_request(
            "GET", "/api/v1/overview", token=ADMIN_TOKEN)
        self.assertEqual(
            overview["devices"][0]["last_report"]["version"], "security-v1")

        status, _, _ = self.request(
            "DELETE", f"/api/v1/devices/{device_id}", token=ADMIN_TOKEN)
        self.assertEqual(status, 204)
        status, _, error = self.json_request(
            "POST", "/api/v1/agent/heartbeat",
            {
                "version": "lan-security-v1",
                "agent_version": "lan-agent-v1", "status": "ready",
            },
            device_token,
        )
        self.assertEqual(status, 401)
        self.assertEqual(error["error"]["code"], "unauthorized")

    def test_bad_actions_and_large_bodies_are_rejected(self):
        _, _, pairing = self.json_request(
            "POST", "/api/v1/pairing-codes",
            {"version": "lan-security-v1"}, ADMIN_TOKEN)
        _, _, enrolled = self.json_request(
            "POST", "/api/v1/devices/enroll",
            {
                "version": "lan-security-v1",
                "code": pairing["code"],
                "label": "测试电脑",
                "agent_version": "lan-agent-v1",
                "capabilities": ["security.check"],
            },
        )
        status, _, error = self.json_request(
            "POST", f"/api/v1/devices/{enrolled['device_id']}/commands",
            {"version": "lan-security-v1", "action": "run_shell"}, ADMIN_TOKEN)
        self.assertEqual(status, 422)
        self.assertEqual(error["error"]["code"], "validation_error")
        status, _, error = self.json_request(
            "POST", f"/api/v1/devices/{enrolled['device_id']}/commands",
            {"version": "lan-security-v0", "action": "security.check"}, ADMIN_TOKEN)
        self.assertEqual(status, 422)
        self.assertEqual(error["error"]["code"], "validation_error")

        request = urllib.request.Request(
            self.base + "/api/v1/pairing-codes",
            data=b"{" + b" " * 70_000 + b"}",
            headers={
                "Authorization": f"Bearer {ADMIN_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self.opener.open(request, timeout=3)
        self.assertEqual(raised.exception.code, 413)

    def test_control_cli_refuses_accidental_non_loopback_binding(self):
        from spiderman.security.lan.cli import run_control
        with self.assertRaises(ValueError):
            run_control(
                host="192.168.1.20", port=18770,
                data_dir=self.temporary.name, lan=False,
            )


if __name__ == "__main__":
    unittest.main()

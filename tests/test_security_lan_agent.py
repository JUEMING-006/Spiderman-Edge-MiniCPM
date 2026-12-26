import json
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler
from pathlib import Path

from spiderman.security.lan.agent import (
    AgentRevoked,
    LanAgent,
    LanTransport,
    enroll_agent,
)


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


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, server, path, body, *, token=None):
        self.calls.append((path, body, token))
        if not self.responses:
            raise AssertionError(f"unexpected request: {path}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class LanAgentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.state_path = self.root / "agent.json"
        self.baseline_path = self.root / "baseline.json"

    def tearDown(self):
        self.temporary.cleanup()

    def enroll(self, transport):
        transport.responses.insert(0, {
            "device_id": "pc-0123abcd",
            "device_token": "device-token-0123456789abcdef",
            "server_time_ms": 1_000,
        })
        return enroll_agent(
            "http://192.168.1.20:18770",
            "ABCD-2345",
            "工作室电脑 A",
            self.state_path,
            transport=transport,
        )

    def test_enrollment_saves_private_state_without_returning_token(self):
        transport = FakeTransport([])
        result = self.enroll(transport)
        self.assertEqual(result["device_id"], "pc-0123abcd")
        self.assertNotIn("device-token", repr(result))
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["device_token"], "device-token-0123456789abcdef")
        self.assertEqual(transport.calls[0][0], "/api/v1/devices/enroll")
        self.assertEqual(transport.calls[0][1]["version"], "lan-security-v1")
        self.assertEqual(transport.calls[0][1]["code"], "ABCD-2345")

    def test_command_result_is_cached_and_not_collected_twice(self):
        transport = FakeTransport([
            {
                "server_time_ms": 1_100,
                "commands": [{
                    "command_id": "cmd-001",
                    "action": "security.check",
                    "expires_at_ms": 61_000,
                }],
            },
            {"accepted": True},
            {
                "server_time_ms": 1_200,
                "commands": [{
                    "command_id": "cmd-001",
                    "action": "security.check",
                    "expires_at_ms": 61_000,
                }],
            },
            {"accepted": True, "duplicate": True},
        ])
        self.enroll(transport)
        calls = []

        def runner(baseline_path, save_baseline):
            calls.append((baseline_path, save_baseline))
            return REPORT

        agent = LanAgent(
            self.state_path,
            self.baseline_path,
            runner=runner,
            transport=transport,
            clock=lambda: 1_100,
        )
        first = agent.run_once()
        second = agent.run_once()
        self.assertEqual(first["status"], "command_reported")
        self.assertEqual(second["status"], "command_reported")
        self.assertEqual(len(calls), 1)
        result_calls = [
            call for call in transport.calls
            if call[0] == "/api/v1/agent/results"
        ]
        self.assertEqual(len(result_calls), 2)
        self.assertEqual(result_calls[0][1]["command_id"], "cmd-001")

    def test_startup_report_and_revoked_token_handling(self):
        transport = FakeTransport([
            {"server_time_ms": 1_100, "commands": []},
            {"accepted": True},
        ])
        self.enroll(transport)
        calls = []
        agent = LanAgent(
            self.state_path,
            self.baseline_path,
            runner=lambda baseline, save: calls.append(save) or REPORT,
            transport=transport,
            clock=lambda: 1_100,
        )
        result = agent.run_once()
        self.assertEqual(result["status"], "reported")
        self.assertEqual(calls, [True])
        self.assertTrue(self.baseline_path.parent.is_dir())

        local_only = {**REPORT, "baseline_saved": {
            "version": "security-baseline-v1", "listening_port_count": 3}}
        local_transport = FakeTransport([
            {"server_time_ms": 1_100, "commands": []},
            {"accepted": True},
        ])
        second_root = self.root / "second"
        second_state = second_root / "agent.json"
        local_transport.responses.insert(0, {
            "device_id": "pc-0123abcd",
            "device_token": "device-token-0123456789abcdef",
            "server_time_ms": 1_000,
        })
        enroll_agent(
            "http://192.168.1.20:18770", "ABCD-2345", "第二台电脑",
            second_state, transport=local_transport)
        normalized = LanAgent(
            second_state,
            second_root / "baseline.json",
            runner=lambda baseline, save: local_only,
            transport=local_transport,
            clock=lambda: 1_100,
        ).run_once()
        self.assertEqual(normalized["status"], "reported")
        posted = [
            call for call in local_transport.calls
            if call[0] == "/api/v1/agent/report"
        ][0][1]["report"]
        self.assertNotIn("baseline_saved", posted)

        revoked_transport = FakeTransport([AgentRevoked("revoked")])
        revoked = LanAgent(
            self.state_path,
            self.baseline_path,
            runner=lambda baseline, save: REPORT,
            transport=revoked_transport,
            clock=lambda: 1_100,
        )
        with self.assertRaises(AgentRevoked):
            revoked.run_once()
        self.assertFalse(self.state_path.exists())

    def test_transport_rejects_non_private_server_urls(self):
        with self.assertRaises(ValueError):
            LanTransport("https://example.com")
        with self.assertRaises(ValueError):
            LanTransport("http://8.8.8.8:18770")

    def test_pairing_and_reports_ignore_system_proxy(self):
        with patch("urllib.request.getproxies", return_value={"http": "http://proxy.invalid"}):
            transport = LanTransport("http://192.168.1.20:18770")
        self.assertFalse(any(isinstance(handler, ProxyHandler) and handler.proxies
                             for handler in transport._opener.handlers))


if __name__ == "__main__":
    unittest.main()

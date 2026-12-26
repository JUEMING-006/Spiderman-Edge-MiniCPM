import socket
import unittest

from spiderman.security.explain import SecurityExplainer
from spiderman.security.lab import run_loopback_burst


REPORT = {
    "version": "security-v1",
    "checked_at_ms": 1234,
    "summary": {"normal": False, "events": 1, "warning": 1, "unknown": 0},
    "events": [{
        "version": "security-v1",
        "event_id": "SEC-deadbeef",
        "observed_at_ms": 1234,
        "source": "network",
        "event_type": "gateway_unreachable",
        "status": "suspected",
        "severity": "warning",
        "summary": "默认网关连续不可达",
        "evidence": {"failures": 3, "attempts": 3},
        "limitations": ["ICMP 可能被网络策略阻止"],
    }],
    "limitations": [],
}


class FakeModel:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def complete_json(self, system, user):
        self.calls.append((system, user))
        return self.reply


class SecurityExplainerTests(unittest.TestCase):
    def test_explainer_accepts_only_bounded_advice_fields(self):
        model = FakeModel({
            "summary": "当前只能确认默认网关不可达。",
            "possible_causes": ["网络中断", "网关或本地网络策略阻止探测"],
            "checks": ["检查本机网络接口", "在本地确认网关连通性"],
            "uncertainty": ["ICMP 可能被阻止"],
        })
        result = SecurityExplainer(model).explain(REPORT)
        self.assertTrue(result["available"])
        self.assertEqual(result["model"], "MiniCPM-V-4.7-1B")
        self.assertEqual(len(result["checks"]), 2)
        self.assertNotIn("192.168", model.calls[0][1])

    def test_explainer_rejects_actions_extra_fields_and_long_text(self):
        bad = FakeModel({
            "summary": "执行封禁", "possible_causes": [], "checks": [],
            "uncertainty": [], "actions": [{"tool": "block_ip"}],
        })
        result = SecurityExplainer(bad).explain(REPORT)
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "invalid_reply")

        too_long = FakeModel({
            "summary": "x" * 501, "possible_causes": [], "checks": [],
            "uncertainty": [],
        })
        self.assertFalse(SecurityExplainer(too_long).explain(REPORT)["available"])

    def test_explainer_failure_keeps_rule_report_unchanged(self):
        before = repr(REPORT)
        result = SecurityExplainer(FakeModel({})).explain(REPORT)
        self.assertFalse(result["available"])
        self.assertEqual(repr(REPORT), before)

    def test_loopback_burst_is_bounded_local_and_labeled_synthetic(self):
        result = run_loopback_burst(connections=8)
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["kind"], "loopback_connection_burst")
        self.assertEqual(result["connections"], 8)
        self.assertEqual(result["bind_scope"], "loopback_only")
        self.assertTrue(result["server_closed"])
        self.assertNotIn("0.0.0.0", repr(result))

    def test_loopback_burst_rejects_unbounded_count(self):
        with self.assertRaises(ValueError):
            run_loopback_burst(connections=1000)


if __name__ == "__main__":
    unittest.main()

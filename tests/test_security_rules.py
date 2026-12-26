import json
from pathlib import Path
import unittest

from spiderman.security.contracts import SecurityContractError, validate_report
from spiderman.security.rules import evaluate


def snapshot(*, host=None, network=None, services=None, lab=None):
    value = {
        "observed_at_ms": 1_700_000_000_000,
        "host": host or {
            "available": True,
            "cpu_percent": 10.0,
            "memory_percent": 20.0,
            "disk_percent": 30.0,
            "uptime_s": 600,
        },
        "network": network or {
            "available": True,
            "interfaces_up": 2,
            "interfaces_total": 2,
            "gateway_reachable": True,
            "gateway_attempts": 3,
            "gateway_failures": 0,
            "listening_ports": [18761],
            "connection_count": 2,
        },
        "services": services or [],
    }
    if lab is not None:
        value["lab"] = lab
    return value


class SecurityRuleTests(unittest.TestCase):
    def test_healthy_snapshot_with_known_baseline_has_no_events(self):
        report = evaluate(snapshot(), {"listening_ports": [18761]})
        self.assertEqual(report["version"], "security-v1")
        self.assertEqual(report["events"], [])
        self.assertTrue(report["summary"]["normal"])
        self.assertEqual(report["summary"]["warning"], 0)
        self.assertEqual(report["summary"]["unknown"], 0)

    def test_high_resource_thresholds_create_deterministic_events(self):
        report = evaluate(snapshot(host={
            "available": True,
            "cpu_percent": 90.0,
            "memory_percent": 91.0,
            "disk_percent": 92.0,
            "uptime_s": 600,
        }), {"listening_ports": [18761]})
        events = [event for event in report["events"]
                  if event["event_type"] == "host_resource_high"]
        self.assertEqual({event["evidence"]["metric"] for event in events},
                         {"cpu_percent", "memory_percent", "disk_percent"})
        self.assertTrue(all(event["status"] == "suspected" for event in events))
        self.assertTrue(all(event["severity"] == "warning" for event in events))
        self.assertFalse(report["summary"]["normal"])

    def test_collector_failure_is_unknown_not_normal_or_attack(self):
        report = evaluate(snapshot(host={"available": False, "reason": "psutil_unavailable"}),
                          {"listening_ports": [18761]})
        event, = report["events"]
        self.assertEqual(event["event_type"], "collector_unavailable")
        self.assertEqual(event["status"], "unknown")
        self.assertEqual(event["evidence"]["collector"], "host")
        self.assertEqual(event["evidence"]["reason"], "psutil_unavailable")
        self.assertEqual(report["summary"]["unknown"], 1)
        self.assertFalse(report["summary"]["normal"])

    def test_gateway_failure_is_suspected_connectivity_event(self):
        network = {
            "available": True,
            "interfaces_up": 2,
            "interfaces_total": 2,
            "gateway_reachable": False,
            "gateway_attempts": 3,
            "gateway_failures": 3,
            "listening_ports": [18761],
            "connection_count": 2,
        }
        report = evaluate(snapshot(network=network), {"listening_ports": [18761]})
        event, = report["events"]
        self.assertEqual(event["event_type"], "gateway_unreachable")
        self.assertEqual(event["status"], "suspected")
        self.assertEqual(event["evidence"]["failures"], 3)
        self.assertEqual(event["evidence"]["attempts"], 3)
        self.assertNotIn("attack", event["summary"].lower())

    def test_all_interfaces_down_is_reported(self):
        network = {
            "available": True,
            "interfaces_up": 0,
            "interfaces_total": 2,
            "gateway_reachable": None,
            "gateway_attempts": 3,
            "gateway_failures": 0,
            "listening_ports": [],
            "connection_count": 0,
        }
        report = evaluate(snapshot(network=network), {"listening_ports": []})
        kinds = {event["event_type"] for event in report["events"]}
        self.assertIn("interface_down", kinds)
        self.assertIn("gateway_unknown", kinds)

    def test_missing_baseline_does_not_treat_every_port_as_new(self):
        report = evaluate(snapshot(), None)
        self.assertEqual(report["events"], [])
        self.assertIn("baseline_missing", report["limitations"])

    def test_saved_baseline_reports_only_new_listening_ports(self):
        network = {
            "available": True,
            "interfaces_up": 1,
            "interfaces_total": 1,
            "gateway_reachable": True,
            "gateway_attempts": 3,
            "gateway_failures": 0,
            "listening_ports": [18761, 445, 8080],
            "connection_count": 2,
        }
        report = evaluate(snapshot(network=network), {"listening_ports": [18761, 445]})
        event, = report["events"]
        self.assertEqual(event["event_type"], "new_listening_port")
        self.assertEqual(event["evidence"]["ports"], [8080])
        self.assertEqual(event["status"], "suspected")

    def test_service_states_remain_distinct(self):
        services = [
            {"name": "studio-api", "state": "reachable"},
            {"name": "studio-db", "state": "unreachable", "reason": "refused"},
            {"name": "router-admin", "state": "unknown", "reason": "timeout"},
        ]
        report = evaluate(snapshot(services=services), {"listening_ports": [18761]})
        by_name = {(event["event_type"], event["evidence"].get("service")): event
                   for event in report["events"]}
        self.assertEqual(by_name[("service_unreachable", "studio-db")]["status"], "suspected")
        self.assertEqual(by_name[("service_unknown", "router-admin")]["status"], "unknown")
        self.assertNotIn(("service_unreachable", "studio-api"), by_name)

    def test_loopback_lab_burst_is_labeled_synthetic_and_suspected(self):
        lab = {
            "kind": "loopback_connection_burst",
            "synthetic": True,
            "connections": 30,
            "window_s": 2.0,
            "source_count": 1,
        }
        report = evaluate(snapshot(lab=lab), {"listening_ports": [18761]})
        event, = report["events"]
        self.assertEqual(event["event_type"], "connection_burst")
        self.assertEqual(event["status"], "suspected")
        self.assertTrue(event["evidence"]["synthetic"])
        self.assertEqual(event["evidence"]["connections"], 30)
        self.assertEqual(event["source"], "security-lab")

    def test_event_identity_is_stable_and_contains_no_raw_addresses(self):
        network = {
            "available": True,
            "interfaces_up": 1,
            "interfaces_total": 1,
            "gateway_reachable": True,
            "gateway_attempts": 3,
            "gateway_failures": 0,
            "listening_ports": [18761, 8080],
            "connection_count": 2,
        }
        first = evaluate(snapshot(network=network), {"listening_ports": [18761]})
        second = evaluate(snapshot(network=network), {"listening_ports": [18761]})
        self.assertEqual(first["events"][0]["event_id"], second["events"][0]["event_id"])
        serialized = repr(first)
        self.assertNotIn("127.0.0.1", serialized)
        self.assertNotIn("192.168.", serialized)
        self.assertNotIn("TOKEN", serialized)

    def test_report_contract_rejects_unknown_fields_and_bad_versions(self):
        report = evaluate(snapshot(), {"listening_ports": [18761]})
        self.assertIs(validate_report(report), report)
        bad_field = {**report, "unexpected": True}
        with self.assertRaises(SecurityContractError):
            validate_report(bad_field)
        bad_version = {**report, "version": "security-v0"}
        with self.assertRaises(SecurityContractError):
            validate_report(bad_version)

    def test_public_sample_is_a_valid_security_report(self):
        sample = json.loads(
            (Path(__file__).resolve().parents[1] / "examples" / "security"
             / "security-report.json").read_text(encoding="utf-8"))
        self.assertIs(validate_report(sample), sample)


if __name__ == "__main__":
    unittest.main()

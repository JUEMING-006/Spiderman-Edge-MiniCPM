import unittest

from spiderman.protocol import validate
from spiderman.security.agent import SecurityAgent
from spiderman.security.service import SecurityService


class Host:
    def collect(self, observed_at_ms):
        return {
            "available": True,
            "cpu_percent": 10.0,
            "memory_percent": 20.0,
            "disk_percent": 30.0,
            "uptime_s": 100,
        }


class Network:
    def __init__(self, reachable=True, ports=(18761,)):
        self.reachable = reachable
        self.ports = list(ports)

    def collect(self, observed_at_ms):
        return {
            "available": True,
            "interfaces_up": 1,
            "interfaces_total": 1,
            "gateway_reachable": self.reachable,
            "gateway_attempts": 3,
            "gateway_failures": 0 if self.reachable else 3,
            "listening_ports": self.ports,
            "connection_count": 0,
        }


class Services:
    def collect(self, observed_at_ms):
        return []


class SecurityServiceAgentTests(unittest.TestCase):
    def test_service_combines_collectors_without_device_access(self):
        service = SecurityService(
            Host(), Network(), Services(), clock=lambda: 1234,
            baseline={"listening_ports": [18761]},
        )
        report = service.check()
        self.assertEqual(report["checked_at_ms"], 1234)
        self.assertTrue(report["summary"]["normal"])

    def test_agent_observation_uses_existing_protocol(self):
        service = SecurityService(
            Host(), Network(reachable=False), Services(), clock=lambda: 1234,
            baseline={"listening_ports": [18761]},
        )
        observation = SecurityAgent(service).observe({
            "version": "0.1", "kind": "task", "task_id": "security-1",
            "instruction": "检查设备与网络状态", "image_ref": "not-required",
        })
        validated = validate(observation, "observation")
        self.assertEqual(validated["task_id"], "security-1")
        self.assertEqual(validated["source"], "security-monitor")
        self.assertEqual(validated["finding"], "present")
        self.assertLessEqual(len(validated["detail"]), 256)
        self.assertIn("gateway_unreachable", validated["detail"])

    def test_agent_unknown_when_collector_unavailable(self):
        class Broken:
            def collect(self, observed_at_ms):
                return {"available": False, "reason": "permission_denied"}

        service = SecurityService(
            Broken(), Network(), Services(), clock=lambda: 1,
            baseline={"listening_ports": [18761]},
        )
        observation = SecurityAgent(service).observe({
            "version": "0.1", "kind": "task", "task_id": "security-2",
            "instruction": "检查", "image_ref": "not-required",
        })
        self.assertEqual(observation["finding"], "uncertain")


if __name__ == "__main__":
    unittest.main()

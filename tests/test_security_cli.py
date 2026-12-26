import tempfile
import unittest
from pathlib import Path

from spiderman.security.cli import parse_service_targets, run_security_check
from spiderman.security.lab import run_loopback_burst
from spiderman.security.rules import evaluate_lab
from spiderman.security.service import load_baseline


class FakeHost:
    def collect(self, observed_at_ms):
        return {
            "available": True,
            "cpu_percent": 10.0,
            "memory_percent": 20.0,
            "disk_percent": 30.0,
            "uptime_s": 100,
        }


class FakeNetwork:
    def collect(self, observed_at_ms):
        return {
            "available": True,
            "interfaces_up": 1,
            "interfaces_total": 1,
            "gateway_reachable": True,
            "gateway_attempts": 3,
            "gateway_failures": 0,
            "listening_ports": [18761, 8080],
            "connection_count": 0,
        }


class FakeServices:
    def collect(self, observed_at_ms):
        return []


class FakeModel:
    def complete_json(self, system, user):
        return {
            "summary": "发现新的监听端口。",
            "possible_causes": ["新服务启动或配置变化"],
            "checks": ["确认端口对应进程"],
            "uncertainty": ["当前只有监听信息"],
        }


class SecurityCliTests(unittest.TestCase):
    def test_parse_service_targets_is_strict(self):
        targets = parse_service_targets(["studio-api=127.0.0.1:18761"])
        self.assertEqual(targets[0].name, "studio-api")
        self.assertEqual(targets[0].port, 18761)
        for value in ("missing-port", "name=host:0", "bad name=127.0.0.1:80",
                      "name=127.0.0.1:99999"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_service_targets([value])

    def test_run_check_loads_baseline_and_can_save_explicitly(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "baseline.json"
            first = run_security_check(
                host=FakeHost(), network=FakeNetwork(), services=FakeServices(),
                baseline_path=path, save_baseline=True, clock=lambda: 100,
            )
            self.assertEqual(first["events"], [])
            self.assertTrue(path.is_file())
            second = run_security_check(
                host=FakeHost(), network=FakeNetwork(), services=FakeServices(),
                baseline_path=path, clock=lambda: 101,
            )
            self.assertTrue(second["summary"]["normal"])

    def test_explanation_is_opt_in_and_keeps_rule_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "baseline.json"
            path.write_text(
                '{"version":"security-baseline-v1","listening_ports":[18761]}',
                encoding="utf-8",
            )
            report = run_security_check(
                host=FakeHost(), network=FakeNetwork(), services=FakeServices(),
                baseline_path=path, clock=lambda: 100, explain_model=FakeModel(),
            )
            self.assertEqual(report["events"][0]["event_type"], "new_listening_port")
            self.assertTrue(report["explanation"]["available"])
            self.assertEqual(report["explanation"]["model"], "MiniCPM-V-4.7-1B")

    def test_lab_report_is_explicitly_synthetic(self):
        lab = run_loopback_burst(connections=30)
        report = evaluate_lab(lab, 123)
        self.assertEqual(report["version"], "security-v1")
        self.assertFalse(report["summary"]["normal"])
        self.assertEqual(report["events"][0]["event_type"], "connection_burst")
        self.assertTrue(report["events"][0]["evidence"]["synthetic"])

    def test_valid_json_that_is_not_a_baseline_object_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "baseline.json"
            for value in ("[]", "null", '"text"'):
                with self.subTest(value=value):
                    path.write_text(value, encoding="utf-8")
                    self.assertIsNone(load_baseline(path))

    def test_small_lab_run_does_not_claim_a_connection_burst(self):
        report = evaluate_lab({
            "kind": "loopback_connection_burst",
            "connections": 3,
            "window_s": 0.01,
            "source_count": 1,
        }, 123)
        self.assertEqual(report["events"], [])
        self.assertTrue(report["summary"]["normal"])
        self.assertIn("不代表真实网络攻击检测", report["limitations"][0])


if __name__ == "__main__":
    unittest.main()

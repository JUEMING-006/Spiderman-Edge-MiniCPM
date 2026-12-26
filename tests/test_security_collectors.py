import socket
import unittest

from spiderman.security.collectors import (
    HostCollector,
    NetworkCollector,
    ServiceCollector,
    ServiceTarget,
    parse_default_gateway,
)


class FakeMemory:
    percent = 42.5


class FakeDisk:
    percent = 63.0


class FakeStats:
    def __init__(self, up):
        self.isup = up


class FakeConnection:
    def __init__(self, status="LISTEN", port=18761):
        self.status = status
        self.laddr = type("Address", (), {"port": port})()


class FakePsutil:
    def __init__(self):
        self.raised = False

    def cpu_percent(self, interval=None):
        return 17.5

    def virtual_memory(self):
        return FakeMemory()

    def disk_usage(self, path):
        return FakeDisk()

    def boot_time(self):
        return 100.0

    def net_if_stats(self):
        return {"eth0": FakeStats(True), "wlan0": FakeStats(False)}

    def net_connections(self, kind="tcp"):
        return [FakeConnection(), FakeConnection("ESTABLISHED", 50123)]


class CollectorTests(unittest.TestCase):
    def test_host_collector_maps_bounded_metrics(self):
        data = HostCollector(psutil_module=FakePsutil(), now_s=lambda: 700.0).collect(1)
        self.assertTrue(data["available"])
        self.assertEqual(data["cpu_percent"], 17.5)
        self.assertEqual(data["memory_percent"], 42.5)
        self.assertEqual(data["disk_percent"], 63.0)
        self.assertEqual(data["uptime_s"], 600)
        self.assertEqual(set(data), {
            "available", "cpu_percent", "memory_percent", "disk_percent", "uptime_s"})

    def test_host_collector_missing_dependency_is_unavailable(self):
        data = HostCollector(psutil_module=None).collect(1)
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "psutil_unavailable")

    def test_host_collector_errors_are_fixed_and_do_not_leak_details(self):
        class Broken(FakePsutil):
            def virtual_memory(self):
                raise PermissionError("C:/Users/private/secret")

        data = HostCollector(psutil_module=Broken()).collect(1)
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "host_collection_failed")
        self.assertNotIn("private", repr(data))

    def test_network_collector_reports_gateway_and_port_summary(self):
        data = NetworkCollector(
            psutil_module=FakePsutil(),
            discover_gateway=lambda: "192.168.1.1",
            probe_gateway=lambda gateway, attempts: (2, 3),
        ).collect(1)
        self.assertTrue(data["available"])
        self.assertEqual(data["gateway_reachable"], False)
        self.assertEqual(data["gateway_failures"], 2)
        self.assertEqual(data["gateway_attempts"], 3)
        self.assertEqual(data["interfaces_up"], 1)
        self.assertEqual(data["interfaces_total"], 2)
        self.assertEqual(data["listening_ports"], [18761])
        self.assertEqual(data["connection_count"], 1)
        self.assertNotIn("192.168.1.1", repr(data))

    def test_network_collector_does_not_call_unknown_gateway_reachable(self):
        data = NetworkCollector(
            psutil_module=FakePsutil(),
            discover_gateway=lambda: None,
            probe_gateway=lambda gateway, attempts: (0, 0),
        ).collect(1)
        self.assertIsNone(data["gateway_reachable"])
        self.assertEqual(data["gateway_attempts"], 0)

    def test_default_gateway_parsers_cover_linux_and_windows_outputs(self):
        self.assertEqual(parse_default_gateway(
            "default via 192.168.1.1 dev wlan0 proto dhcp metric 600\n"), "192.168.1.1")
        windows = (
            "Active Routes:\n"
            "          0.0.0.0          0.0.0.0      10.0.0.1     10.0.0.20     25\n"
        )
        self.assertEqual(parse_default_gateway(windows), "10.0.0.1")

    def test_service_collector_only_probes_configured_loopback_by_default(self):
        target = ServiceTarget("studio-api", "127.0.0.1", 18761)
        data = ServiceCollector(
            [target], connector=lambda host, port, timeout: object()).collect(1)
        self.assertEqual(data, [{
            "name": "studio-api", "state": "reachable", "reason": ""}])

    def test_service_collector_rejects_remote_target_without_explicit_allow(self):
        target = ServiceTarget("router", "192.168.1.1", 443)
        data = ServiceCollector([target], connector=lambda *args: object()).collect(1)
        self.assertEqual(data[0]["state"], "unknown")
        self.assertEqual(data[0]["reason"], "remote_target_not_allowed")

    def test_service_collector_rejects_non_numeric_host_even_when_remote_is_allowed(self):
        target = ServiceTarget("external", "example.com", 443, allow_remote=True)
        called = []
        data = ServiceCollector(
            [target], connector=lambda *args: called.append(args)).collect(1)
        self.assertEqual(data[0]["state"], "unknown")
        self.assertEqual(data[0]["reason"], "invalid_host")
        self.assertEqual(called, [])

    def test_service_collector_distinguishes_refused_and_timeout(self):
        class Refused(ServiceCollector):
            pass

        refused = ServiceCollector(
            [ServiceTarget("db", "127.0.0.1", 1)],
            connector=lambda *args: (_ for _ in ()).throw(ConnectionRefusedError()))
        timeout = ServiceCollector(
            [ServiceTarget("api", "127.0.0.1", 2)],
            connector=lambda *args: (_ for _ in ()).throw(socket.timeout()))
        self.assertEqual(refused.collect(1)[0]["state"], "unreachable")
        self.assertEqual(refused.collect(1)[0]["reason"], "refused")
        self.assertEqual(timeout.collect(1)[0]["state"], "unknown")
        self.assertEqual(timeout.collect(1)[0]["reason"], "timeout")


if __name__ == "__main__":
    unittest.main()

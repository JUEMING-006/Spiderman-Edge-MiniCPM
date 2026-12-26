import copy
import http.client
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from jsonschema import Draft202012Validator

from board.edge.security_lan import (
    DeviceOffline,
    LAN_VERSION,
    MAX_REQUEST_BYTES,
    SecurityLanError,
    SecurityLanService,
    is_trusted_client,
    validate_report,
)
from spiderman.security.lan.agent import (
    AgentRevoked,
    LanAgent,
    LanTransport,
    enroll_agent,
)


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads(
    (ROOT / "spiderman/security/security-v1.schema.json").read_text("utf-8"))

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

EVENT = {
    "version": "security-v1",
    "event_id": "SEC-0123abcd",
    "observed_at_ms": 1_000,
    "source": "host",
    "event_type": "host_resource_high",
    "status": "suspected",
    "severity": "warning",
    "summary": "资源使用率超过阈值",
    "evidence": {
        "metric": "cpu_percent",
        "value": 91.5,
        "threshold": 90.0,
        "synthetic": False,
        "ports": [80, 443],
    },
    "limitations": ["仅用于合成测试"],
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def request(base, method, path, body=None, token=None):
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        base + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=4) as response:
            raw = response.read()
            return response.status, (json.loads(raw.decode("utf-8"))
                                     if raw else None)
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, (json.loads(raw.decode("utf-8"))
                            if raw else None)


class FakeClock:
    def __init__(self, value=1_000):
        self.value = value

    def __call__(self):
        return self.value


class BoardLanTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name)
        self.service = SecurityLanService(
            self.folder / "security-lan",
            host="127.0.0.1",
            port=0,
        )
        self.service.start()
        self.base = self.service.base_url

    def tearDown(self):
        self.service.stop()
        self.temporary.cleanup()

    def enroll_raw(self, label="测试电脑"):
        pairing = self.service.create_pairing()
        status, enrolled = request(self.base, "POST", "/api/v1/devices/enroll", {
            "version": LAN_VERSION,
            "code": pairing["code"],
            "label": label,
            "agent_version": "lan-agent-v1",
            "capabilities": ["security.check"],
        })
        self.assertEqual(status, 201)
        return enrolled

    def test_pc_agent_pair_heartbeat_command_report_and_revoke(self):
        pairing = self.service.create_pairing()
        state = self.folder / "agent.json"
        baseline = self.folder / "baseline.json"
        transport = LanTransport(self.base)

        def runner(path, save_baseline):
            self.assertEqual(path, baseline)
            return copy.deepcopy(REPORT)

        enrolled = enroll_agent(
            self.base, pairing["code"], "工作站 A", state, transport=transport)
        self.assertEqual(enrolled["label"], "工作站 A")
        self.assertTrue(state.is_file())
        token = json.loads(state.read_text("utf-8"))["device_token"]

        agent = LanAgent(
            state, baseline, runner=runner, transport=transport)
        self.assertEqual(agent.run_once()["status"], "reported")
        devices = self.service.store.list_devices()
        self.assertEqual(devices[0]["label"], "工作站 A")
        self.assertTrue(devices[0]["online"])
        self.assertEqual(
            devices[0]["last_report"]["summary"]["events"], 0)

        command = self.service.create_command(enrolled["device_id"])
        self.assertEqual(command["action"], "security.check")
        self.assertEqual(agent.run_once()["status"], "command_reported")
        devices = self.service.store.list_devices()
        self.assertEqual(devices[0]["last_checked_at_ms"], 1_100)
        self.assertEqual(self.service.store.pending_commands(
            enrolled["device_id"]), [])

        self.service.revoke_device(enrolled["device_id"])
        with self.assertRaises(AgentRevoked):
            agent.run_once()
        self.assertFalse(state.exists())

        status, error = request(
            self.base, "POST", "/api/v1/agent/heartbeat", {
                "version": LAN_VERSION,
                "agent_version": "lan-agent-v1",
                "status": "ready",
            }, token=token)
        self.assertEqual(status, 401)
        self.assertEqual(error["error"]["code"], "unauthorized")

    def test_only_agent_endpoints_and_private_boundaries(self):
        for method, path in (
                ("GET", "/"),
                ("GET", "/api/v1/overview"),
                ("POST", "/api/v1/pairing-codes"),
                ("POST", "/api/v1/devices/pc-0123abcd/commands"),
                ("DELETE", "/api/v1/devices/pc-0123abcd")):
            status, payload = request(
                self.base, method, path, {} if method == "POST" else None)
            self.assertEqual(status, 404, (method, path, payload))

        status, payload = request(
            self.base, "GET", "/api/v1/devices/enroll")
        self.assertEqual(status, 405)
        self.assertEqual(payload["error"]["code"], "method_not_allowed")

        status, payload = request(
            self.base, "POST", "/api/v1/devices/enroll", {
                "version": "lan-security-v0",
                "code": "ABCD-2345",
                "label": "测试电脑",
                "agent_version": "lan-agent-v1",
                "capabilities": ["security.check"],
            })
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "validation_error")

        self.assertFalse(is_trusted_client("8.8.8.8"))
        self.assertFalse(is_trusted_client("203.0.113.10"))
        self.assertTrue(is_trusted_client("192.168.10.20"))
        self.assertTrue(is_trusted_client("127.0.0.1"))
        self.assertFalse(is_trusted_client(
            "192.168.10.20", ("192.168.20.0/24",)))
        self.assertFalse(is_trusted_client("192.168.10.20", ("0.0.0.0/0",)))

        other = SecurityLanService(
            self.folder / "public-bind", host="0.0.0.0", port=0)
        with self.assertRaises(SecurityLanError):
            other.start()

    def test_invalid_report_and_oversized_request_are_rejected(self):
        enrolled = self.enroll_raw()
        token = enrolled["device_token"]
        bad = copy.deepcopy(REPORT)
        bad["summary"]["events"] = True
        status, payload = request(
            self.base, "POST", "/api/v1/agent/report", {
                "version": LAN_VERSION,
                "report": bad,
            }, token=token)
        self.assertEqual(status, 422)
        self.assertEqual(
            payload["error"]["code"], "invalid_security_report")

        status, payload = request(
            self.base, "POST", "/api/v1/agent/heartbeat", {
                "version": LAN_VERSION,
                "agent_version": "lan-agent-v1",
                "status": "ready",
            }, token="not-a-valid-token")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")

        connection = http.client.HTTPConnection(
            "127.0.0.1", self.service.port, timeout=4)
        try:
            connection.putrequest("POST", "/api/v1/devices/enroll")
            connection.putheader("Content-Type", "application/json")
            connection.putheader(
                "Content-Length", str(MAX_REQUEST_BYTES + 1))
            connection.endheaders()
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 413)
            self.assertEqual(payload["error"]["code"], "payload_too_large")
        finally:
            connection.close()

        connection = http.client.HTTPConnection(
            "127.0.0.1", self.service.port, timeout=4)
        try:
            body = (
                b'{"version":"lan-security-v1",'
                b'"version":"lan-security-v1"}'
            )
            connection.request(
                "POST", "/api/v1/devices/enroll", body=body,
                headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 400)
            self.assertEqual(payload["error"]["code"], "invalid_json")
        finally:
            connection.close()

    def test_pairing_code_is_one_time_and_network_filter_applies(self):
        pairing = self.service.create_pairing()
        body = {
            "version": LAN_VERSION,
            "code": pairing["code"],
            "label": "一次性配对",
            "agent_version": "lan-agent-v1",
            "capabilities": ["security.check"],
        }
        status, _ = request(
            self.base, "POST", "/api/v1/devices/enroll", body)
        self.assertEqual(status, 201)
        status, payload = request(
            self.base, "POST", "/api/v1/devices/enroll", body)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "pairing_rejected")

        restricted = SecurityLanService(
            self.folder / "restricted",
            host="127.0.0.1",
            port=0,
            allowed_networks=("192.168.50.0/24",),
        )
        restricted.start()
        self.addCleanup(restricted.stop)
        status, payload = request(
            restricted.base_url, "GET", "/api/v1/overview")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "untrusted_network")

    def test_restart_persistence_and_stop_releases_port(self):
        enrolled = self.enroll_raw("重启保留")
        token = enrolled["device_token"]
        device_id = enrolled["device_id"]
        port = self.service.port
        self.service.stop()
        self.assertFalse(self.service.running)
        self.assertIsNone(self.service.base_url)

        restarted = SecurityLanService(
            self.folder / "security-lan",
            host="127.0.0.1",
            port=port,
        )
        restarted.start()
        self.addCleanup(restarted.stop)
        self.assertEqual(restarted.port, port)
        self.assertEqual(
            restarted.store.list_devices()[0]["device_id"], device_id)
        status, heartbeat = request(
            restarted.base_url, "POST", "/api/v1/agent/heartbeat", {
                "version": LAN_VERSION,
                "agent_version": "lan-agent-v1",
                "status": "ready",
            }, token=token)
        self.assertEqual(status, 200)
        self.assertEqual(heartbeat["commands"], [])
        restarted.stop()
        self.assertFalse(restarted.running)

    def test_wifi_address_change_rebinds_without_reusing_stale_url(self):
        address = ["127.0.0.1"]
        service = SecurityLanService(
            self.folder / "rebind",
            port=0,
            address_provider=lambda: address[0],
        )
        service.start()
        self.addCleanup(service.stop)
        first = service.base_url
        address[0] = "127.0.0.2"
        self.assertTrue(service.refresh_binding())
        self.assertTrue(service.base_url.startswith("http://127.0.0.2:"))
        self.assertNotEqual(service.base_url, first)
        self.assertFalse(service.refresh_binding())

    def test_offline_device_cannot_receive_command(self):
        clock = FakeClock(1_000)
        service = SecurityLanService(
            self.folder / "offline",
            host="127.0.0.1",
            port=0,
            clock=clock,
        )
        service.start()
        self.addCleanup(service.stop)
        pairing = service.create_pairing()
        status, enrolled = request(service.base_url, "POST",
                                   "/api/v1/devices/enroll", {
            "version": LAN_VERSION,
            "code": pairing["code"],
            "label": "离线电脑",
            "agent_version": "lan-agent-v1",
            "capabilities": ["security.check"],
        })
        self.assertEqual(status, 201)
        status, _ = request(
            service.base_url, "POST", "/api/v1/agent/heartbeat", {
                "version": LAN_VERSION,
                "agent_version": "lan-agent-v1",
                "status": "ready",
            }, token=enrolled["device_token"])
        self.assertEqual(status, 200)
        clock.value += 20_000
        with self.assertRaises(DeviceOffline):
            service.create_command(enrolled["device_id"])

    def test_thread_start_failure_closes_socket_and_allows_retry(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        service = SecurityLanService(
            self.folder / "thread-start-failure",
            host="127.0.0.1",
            port=port,
        )

        class FailingThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("thread start failed")

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with patch(
                "board.edge.security_lan.threading.Thread",
                FailingThread):
            with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                service.start()

        self.assertFalse(service.running)
        self.assertIsNone(service.base_url)
        self.assertIsNone(service._server)
        self.assertIsNone(service._thread)
        self.assertIsNone(service._bound_host)
        self.assertIsNone(service._actual_port)

        service.start()
        self.addCleanup(service.stop)
        self.assertTrue(service.running)
        self.assertEqual(service.port, port)
        self.assertIsNotNone(service.base_url)

    def test_stopped_service_refuses_new_pairing_and_command_operations(self):
        service = SecurityLanService(
            self.folder / "stopped-operations",
            host="127.0.0.1",
            port=0,
        )
        service.start()
        service.stop()
        with self.assertRaises(SecurityLanError):
            service.create_pairing()
        with self.assertRaises(SecurityLanError):
            service.create_command("pc-00000000")
        with self.assertRaises(SecurityLanError):
            service.revoke_device("pc-00000000")

    def test_stop_during_pair_creation_revokes_the_new_code(self):
        service = SecurityLanService(
            self.folder / "stop-during-pairing",
            host="127.0.0.1",
            port=0,
        )
        service.start()
        self.addCleanup(service.stop)
        original = service.store.create_pairing
        created = threading.Event()
        release = threading.Event()
        issued = []

        def delayed_create(*args, **kwargs):
            grant = original(*args, **kwargs)
            issued.append(grant["code"])
            created.set()
            self.assertTrue(release.wait(3.0))
            return grant

        service.store.create_pairing = delayed_create
        result = []

        def create():
            try:
                service.create_pairing()
            except Exception as exc:
                result.append(exc)

        worker = threading.Thread(target=create, daemon=True)
        worker.start()
        self.assertTrue(created.wait(3.0))
        stopper = threading.Thread(target=service.stop, daemon=True)
        stopper.start()
        release.set()
        worker.join(3.0)
        stopper.join(3.0)
        self.assertFalse(worker.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], SecurityLanError)
        with self.assertRaises(ValueError):
            service.store.enroll(
                issued[0],
                label="late",
                agent_version="lan-agent-v1",
                capabilities=["security.check"],
                remote_ip="127.0.0.1",
            )

    def test_stop_during_start_wins_before_pairing_can_be_created(self):
        service = SecurityLanService(
            self.folder / "stop-during-start",
            host="127.0.0.1",
            port=0,
        )
        started = threading.Event()
        release = threading.Event()
        original_resolve = service._resolve_host

        def blocked_resolve():
            started.set()
            self.assertTrue(release.wait(3.0))
            return original_resolve()

        service._resolve_host = blocked_resolve
        start_result = []
        pairing_result = []

        def start():
            try:
                service.start()
            except Exception as exc:
                start_result.append(exc)

        start_thread = threading.Thread(target=start, daemon=True)
        start_thread.start()
        self.assertTrue(started.wait(3.0))
        stop_thread = threading.Thread(target=service.stop, daemon=True)
        stop_thread.start()
        deadline = time.monotonic() + 3.0
        while service._stop_sequence <= service._start_sequence:
            if time.monotonic() >= deadline:
                self.fail("stop request was not recorded")
            time.sleep(0.01)

        def create_pairing():
            try:
                service.create_pairing()
            except Exception as exc:
                pairing_result.append(exc)

        creator = threading.Thread(target=create_pairing, daemon=True)
        creator.start()
        release.set()
        for thread in (start_thread, stop_thread, creator):
            thread.join(3.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(start_result), 1)
        self.assertIsInstance(start_result[0], SecurityLanError)
        self.assertEqual(len(pairing_result), 1)
        self.assertIsInstance(pairing_result[0], SecurityLanError)
        self.assertFalse(service.running)


class ReportValidatorTests(unittest.TestCase):
    def assert_contract(self, report, expected):
        validator = Draft202012Validator(SCHEMA)
        schema_valid = validator.is_valid(report)
        self.assertEqual(schema_valid, expected)
        try:
            result = validate_report(report)
            our_valid = True
        except ValueError:
            our_valid = False
            result = None
        self.assertEqual(our_valid, expected)
        if expected:
            self.assertIs(result, report)

    def test_schema_parity_for_valid_and_invalid_reports(self):
        valid = copy.deepcopy(REPORT)
        valid["summary"] = {
            "normal": False, "events": 1, "warning": 1,
            "critical": 0, "unknown": 0,
        }
        valid["events"] = [copy.deepcopy(EVENT)]
        valid["limitations"] = ["仅合成测试"]
        self.assert_contract(valid, True)

        cases = []
        case = copy.deepcopy(valid)
        case["extra"] = True
        cases.append(case)
        case = copy.deepcopy(valid)
        case["version"] = "security-v0"
        cases.append(case)
        case = copy.deepcopy(valid)
        case["checked_at_ms"] = True
        cases.append(case)
        case = copy.deepcopy(valid)
        case["summary"]["normal"] = 1
        cases.append(case)
        case = copy.deepcopy(valid)
        case["summary"]["events"] = 101
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"] = [copy.deepcopy(EVENT)] * 101
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["event_id"] = "SEC-123"
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["source"] = []
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["summary"] = ""
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["evidence"] = {
            "a": None,
        }
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["evidence"] = {
            "a": 1_000_000_000_001,
        }
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["evidence"] = {
            "a": [1, True],
        }
        cases.append(case)
        case = copy.deepcopy(valid)
        case["events"][0]["limitations"] = ["x"] * 11
        cases.append(case)
        case = copy.deepcopy(valid)
        case["limitations"] = ["x", "x"]
        cases.append(case)
        case = copy.deepcopy(valid)
        case["limitations"] = [str(index) for index in range(21)]
        cases.append(case)

        for index, case in enumerate(cases):
            with self.subTest(index=index):
                self.assert_contract(case, False)

    def test_board_module_import_does_not_require_jsonschema(self):
        code = (
            "import sys; "
            "sys.modules['jsonschema'] = None; "
            "from board.edge.security_lan import SecurityLanService; "
            "print(SecurityLanService.__name__)"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "SecurityLanService")


if __name__ == "__main__":
    unittest.main()

"""Exercise actual mutual TLS with a synthetic WS-Man peer on loopback only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
from queue import Queue
import shutil
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from board.edge import windows_pair as board_pair
from board.edge.security_console import SecurityConsole
from board.edge.windows_devices import WindowsDevices
from board.edge.windows_pair import pair, public_cert
from spiderman.notifications.device_card import device_card
from tools.install_edge import package
from tools import windows_pair as owner


IP = "192.168.123.45"
RESOURCE = "http://schemas.microsoft.com/wbem/wsman/1/wmi/root/cimv2/"


class Peer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        doc = ElementTree.fromstring(self.rfile.read(int(self.headers["Content-Length"])))
        uri = doc.findtext(".//{*}ResourceURI")
        wql = doc.findtext(".//{*}Filter", "").lower()
        self.server.received.append((self.path, uri, self.headers.get("Authorization"), wql))
        if self.server.denied:
            self.send_error(403)
            return
        samples = {
            "Win32_OperatingSystem": dict(TotalVisibleMemorySize=4000, FreePhysicalMemory=1000,
                                         SystemDrive="C:", LastBootUpTime="2025-01-02T08:00:00Z",
                                         CSName="STUDIO-PC"),
            "Win32_Processor": dict(LoadPercentage=self.server.cpu),
            "Win32_LogicalDisk": dict(DeviceID="C:", DriveType=3, FreeSpace=10, Size=100),
        }
        name = next(key for key in samples if key.lower() in wql)
        fields = "".join(f"<p:{k}>{v}</p:{k}>" for k, v in samples[name].items())
        body = f"""<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:w="http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd"
            xmlns:n="http://schemas.xmlsoap.org/ws/2004/09/enumeration">
          <s:Body><n:EnumerateResponse><n:EnumerationContext/><w:Items>
          <p:{name} xmlns:p="{RESOURCE}{name}">{fields}</p:{name}>
          </w:Items><w:EndOfSequence/></n:EnumerateResponse></s:Body>
        </s:Envelope>""".encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/soap+xml;charset=UTF-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WindowsPairTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("PIL"), "application icon needs Pillow")
    def test_deployed_flat_import(self):
        with TemporaryDirectory() as temp, ZipFile(BytesIO(package())) as z:
            z.extractall(temp)
            subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import sys; sys.path.insert(0,'.'); import windows_pair, security_console; "
                            "assert security_console._load_windows_devices() is windows_pair.WindowsDevices"],
                           check=True, cwd=temp, timeout=20)

    def test_rejects_extra_pem_and_traversal(self):
        with self.assertRaises(ValueError):
            public_cert("-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\nprivate")
        with TemporaryDirectory() as temp, self.assertRaises(ValueError):
            pair(Path(temp), {"action": "cancel", "token": "../windows"})

    def test_owner_ssh_command_is_constant_and_errors_are_redacted(self):
        failure = subprocess.CompletedProcess([], 0, b'{"error":"private-diagnostic"}')
        request = {"action": "bind", "label": "合成'\nname"}
        with patch.object(owner, "connection", return_value=("example", ["ssh", "alias"], {})), \
                patch.object(subprocess, "run", return_value=failure) as run, \
                self.assertRaises(SystemExit) as raised:
            owner.exchange(request)
        self.assertEqual(run.call_args.args[0], ["ssh", "alias", owner.REMOTE])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), request)
        self.assertNotIn("private-diagnostic", str(raised.exception))

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI required for temporary test certs")
    def test_cancel_one_pending_identity_only(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = (pair(root, {"action": "prepare"}) for _ in range(2))
            self.assertNotEqual(first["cert"], second["cert"])
            request = {"action": "cancel", "token": first["token"]}
            self.assertTrue(pair(root, request)["cancelled"])
            self.assertEqual(pair(root, request), {"error": "missing"})
            self.assertTrue((root / "windows-pending" / second["token"] / "client.key").is_file())

    def _pending(self, root):
        token = "a" * 16
        folder = root / "windows-pending" / token
        folder.mkdir(parents=True)
        (folder / "client.pem").write_text("client certificate", encoding="ascii")
        (folder / "client.key").write_text("client key", encoding="ascii")
        return token

    def test_bind_requires_numeric_metric_and_saves_hostname(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            token = self._pending(root)
            request = dict(
                action="bind",
                host=IP,
                token=token,
                server="SERVER",
                label="合成设备",
            )
            hostname_only = dict(
                cpu_percent=None,
                memory_percent=None,
                disk_percent=None,
                boot_ms=None,
                hostname="ONLY-PC",
            )
            with patch.object(board_pair, "public_cert", return_value="SERVER"), \
                    patch.object(board_pair, "query", return_value=hostname_only):
                self.assertEqual(pair(root, request), {"error": "invalid"})
            self.assertEqual(
                WindowsDevices(root / "windows").list_devices(), [])

            readings = dict(
                cpu_percent=12.0,
                memory_percent=50.0,
                disk_percent=40.0,
                boot_ms=1234,
                hostname="STUDIO-PC",
            )
            with patch.object(board_pair, "public_cert", return_value="SERVER"), \
                    patch.object(board_pair, "query", return_value=readings):
                bound = pair(root, request)
            self.assertIn("device_id", bound)
            self.assertFalse((root / "windows-pending" / token).exists())
            stored, = WindowsDevices(root / "windows").list_devices()
            self.assertEqual(stored["label"], "合成设备")
            self.assertEqual(stored["hostname"], "STUDIO-PC")

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI required for temporary test certs")
    def test_bind_restart_refresh_deny_remove(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            prepared = pair(root, {"action": "prepare"})
            self.assertEqual(set(prepared), {"cert", "token"})
            self.assertNotIn("PRIVATE", prepared["cert"])
            server = root / "test.pem"
            key = root / "test.key"
            subprocess.run([
                "openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509", "-days", "1",
                "-subj", "/CN=example.test", "-keyout", str(key), "-out", str(server),
                "-addext", "basicConstraints=critical,CA:FALSE",
                "-addext", "extendedKeyUsage=serverAuth", "-addext", "subjectAltName=IP:" + IP,
            ], check=True, capture_output=True, timeout=30)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(server, key)
            ctx.load_verify_locations(cadata=prepared["cert"])
            ctx.verify_mode = ssl.CERT_REQUIRED
            request = dict(action="bind", host=IP, token=prepared["token"],
                           server=server.read_text("ascii"), label="合成设备")
            connect = socket.socket.connect
            store = WindowsDevices(root / "windows")
            with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
                peer.socket = ctx.wrap_socket(peer.socket, server_side=True)
                peer.cpu, peer.denied, peer.received = 21, False, []

                def loopback(sock, address):
                    self.assertEqual(address[1], 5986)
                    return connect(sock, peer.server_address)

                thread = threading.Thread(target=peer.serve_forever, daemon=True)
                thread.start()
                try:
                    with patch.object(socket.socket, "connect", loopback):
                        wrong = pair(root, dict(request, host="192.168.123.46"))
                        self.assertEqual(wrong, {"error": "identity"})
                        self.assertEqual(store.list_devices(), [])
                        self.assertEqual(peer.received, [])
                        bound = pair(root, request)
                        self.assertIn("device_id", bound)
                        uid = bound["device_id"]
                        self.assertEqual(pair(root, request), {"error": "missing"})
                        self.assertEqual(len(peer.received), 3)
                        bound_device = store.list_devices()[0]
                        self.assertEqual(bound_device["device_id"], uid)
                        self.assertEqual(bound_device["hostname"], "STUDIO-PC")
                        self.assertEqual(len(peer.received), 3)
                        peer.cpu = 42
                        # Fresh console, no PC agent and no legacy LAN service.
                        cards = Queue()
                        console = SecurityConsole(cards.put, data_dir=root,
                                                  wall_clock=lambda: time.time_ns() // 1_000_000,
                                                  service_factory=lambda: None)
                        try:
                            console.open("om_fixture")
                            listed = cards.get(timeout=3)
                            console.mark_delivery(listed, 1, "accepted", "om_fixture")
                            self.assertEqual(listed.view.rows[0].device_id, uid)
                            self.assertEqual(len(peer.received), 3)
                            console.handle("立即检查", uid)
                            detail = cards.get(timeout=5)
                            self.assertTrue(detail.view.selected.fresh)
                            rendered = json.dumps(device_card(detail.view, code=detail.code,
                                                              revision=detail.revision),
                                                  ensure_ascii=False)
                            self.assertIn("CPU 42.0%", rendered)
                            for private in (IP, "PRIVATE KEY", "CERTIFICATE", prepared["token"]):
                                self.assertNotIn(private, rendered)
                        finally:
                            console.close()
                        result, = store.list_devices()
                        self.assertEqual(result["error"], "")
                        self.assertEqual(result["hostname"], "STUDIO-PC")
                        self.assertEqual(result["metrics"], dict(cpu_percent=42, memory_percent=75,
                                                                 disk_percent=90, boot_ms=1735804800000))
                        self.assertEqual(len(peer.received), 6)
                        for path, uri, auth, wql in peer.received:
                            self.assertEqual(path, "/wsman")
                            self.assertEqual(uri, RESOURCE + "*")
                            self.assertEqual(auth, "http://schemas.dmtf.org/wbem/wsman/1/wsman/secprofile/https/mutual")
                            self.assertTrue(wql.startswith("select "))
                            self.assertNotIn("win32_computersystem", wql)
                            if "win32_operatingsystem" in wql:
                                self.assertIn("csname", wql)
                        peer.denied = True
                        failed = store.check(uid)
                        self.assertEqual(failed["error"], "denied")
                        self.assertEqual(failed["checked_at_ms"], result["checked_at_ms"])
                        self.assertEqual(failed["metrics"], result["metrics"])
                        self.assertTrue(store.remove(uid))
                        self.assertIsNone(store.check(uid))
                        self.assertFalse(list(root.rglob("client.key")))
                finally:
                    peer.shutdown()
                    thread.join(5)

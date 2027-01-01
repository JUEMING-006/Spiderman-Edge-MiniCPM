import ast
import datetime
import importlib.util
import inspect
import socket
import shutil
import subprocess
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
import xml.etree.ElementTree as ET

from board.edge import windows_probe as probe


def _temporary_certificates(folder):
    """New synthetic CA and identities per run. No key material in the source archive."""
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=folder, capture_output=True,
                       check=True, timeout=20)

    new = ("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
    openssl(*new, "-x509", "-days", "1", "-subj", "/CN=Loopback Test CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", "ca.key", "-out", "ca.pem")
    for index, name in enumerate(("server_a", "server_b", "wrong_ip", "client"), 1):
        purpose = "clientAuth" if name == "client" else "serverAuth"
        address = "127.0.0.2" if name == "wrong_ip" else "127.0.0.1"
        (folder / "extensions.cnf").write_text(
            "basicConstraints=critical,CA:FALSE\n"
            f"extendedKeyUsage={purpose}\nsubjectAltName=IP:{address}\n", encoding="ascii")
        openssl(*new, "-subj", "/CN=" + name, "-keyout", name + ".key", "-out", "test.csr")
        openssl("x509", "-req", "-in", "test.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-set_serial", str(index), "-days", "1", "-extfile", "extensions.cnf",
                "-out", name + ".pem")


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _message_id(body):
    root = ET.fromstring(body)
    for element in root.iter():
        if _local_name(element.tag) == "MessageID":
            return (element.text or "").strip()
    return ""


def _query_kind(body):
    root = ET.fromstring(body)
    for element in root.iter():
        name = _local_name(element.tag)
        if name == "Filter":
            return (element.text or "").strip()
        if name == "Pull":
            return "PULL"
    return "UNKNOWN"


def _soap_envelope(inner, relates_to=None):
    header = ""
    if relates_to:
        header = (
            "<s:Header>"
            f"<a:RelatesTo>{relates_to}</a:RelatesTo>"
            "</s:Header>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope'
        ' xmlns:s="http://www.w3.org/2003/05/soap-envelope"'
        ' xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"'
        ' xmlns:n="http://schemas.xmlsoap.org/ws/2004/09/enumeration"'
        ' xmlns:w="http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd">'
        f"{header}<s:Body>{inner}</s:Body></s:Envelope>"
    ).encode("utf-8")


def _item(properties):
    body = "".join(
        f"<{name}>{value}</{name}>" for name, value in properties.items()
    )
    return f"<w:XmlFragment>{body}</w:XmlFragment>"


def _enumerate_response(
    items,
    *,
    context=None,
    ended=True,
    relates_to=None,
    pull=False,
):
    name = "PullResponse" if pull else "EnumerateResponse"
    parts = [f"<n:{name}>"]
    if context:
        parts.append(
            f"<n:EnumerationContext>{context}</n:EnumerationContext>"
        )
    parts.append(f"<w:Items>{''.join(items)}</w:Items>")
    if ended:
        parts.append("<w:EndOfSequence/>")
    parts.append(f"</n:{name}>")
    return _soap_envelope("".join(parts), relates_to)


def _fault_response(access_denied=False, relates_to=None):
    value = "w:AccessDenied" if access_denied else "w:InternalError"
    reason = "Access is denied." if access_denied else "Provider failure."
    inner = (
        "<s:Fault>"
        "<s:Code><s:Value>s:Sender</s:Value>"
        f"<s:Subcode><s:Value>{value}</s:Value></s:Subcode></s:Code>"
        f'<s:Reason><s:Text xml:lang="en-US">{reason}</s:Text></s:Reason>'
        "</s:Fault>"
    )
    return _soap_envelope(inner, relates_to)


def _chunked(body):
    parts = []
    for index in range(0, len(body), 37):
        chunk = body[index : index + 37]
        parts.append(f"{len(chunk):X}\r\n".encode("ascii"))
        parts.append(chunk)
        parts.append(b"\r\n")
    parts.append(b"0\r\n\r\n")
    return b"".join(parts)


def _http_response(
    body=b"",
    *,
    status=200,
    reason="OK",
    headers=(),
    chunked=False,
):
    if isinstance(body, str):
        body = body.encode("utf-8")
    lines = [f"HTTP/1.1 {status} {reason}"]
    if status == 200 or body:
        lines.append("Content-Type: application/soap+xml;charset=UTF-8")
    if chunked:
        lines.append("Transfer-Encoding: chunked")
        payload = _chunked(body)
    else:
        lines.append(f"Content-Length: {len(body)}")
        payload = body
    lines.extend(f"{name}: {value}" for name, value in headers)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + payload


class _TLSServer:
    def __init__(
        self,
        folder,
        handler,
        *,
        server_cert="server_a",
        require_client=True,
    ):
        self.folder = folder
        self.handler = handler
        self.requests = []
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(0.05)
        self.port = self._listener.getsockname()[1]
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_cert_chain(
            str(folder / f"{server_cert}.pem"),
            str(folder / f"{server_cert}.key"),
        )
        if require_client:
            self.context.verify_mode = ssl.CERT_REQUIRED
            self.context.load_verify_locations(cafile=str(folder / "ca.pem"))
        else:
            self.context.verify_mode = ssl.CERT_NONE
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(2.0)

    def _run(self):
        while not self._stop.is_set():
            try:
                raw, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle,
                args=(raw,),
                daemon=True,
            ).start()

    def _handle(self, raw):
        connection = None
        try:
            raw.settimeout(2.0)
            connection = self.context.wrap_socket(raw, server_side=True)
            request = self._read_request(connection)
            if request is None:
                return
            self.requests.append(request)
            response = self.handler(
                connection,
                request,
                len(self.requests),
            )
            if response is not None:
                connection.sendall(response)
        except (ssl.SSLError, OSError, ValueError):
            pass
        finally:
            try:
                (connection or raw).close()
            except OSError:
                pass

    @staticmethod
    def _read_request(connection):
        head = bytearray()
        while b"\r\n\r\n" not in head:
            if len(head) > 128 * 1024:
                return None
            chunk = connection.recv(4096)
            if not chunk:
                return None
            head.extend(chunk)
        marker = head.find(b"\r\n\r\n")
        raw_head = bytes(head[:marker])
        rest = bytes(head[marker + 4 :])
        lines = raw_head.split(b"\r\n")
        if not lines:
            return None
        method, target, version = lines[0].decode("ascii").split(" ", 2)
        headers = {}
        for line in lines[1:]:
            name, value = line.split(b":", 1)
            headers[name.decode("ascii").lower()] = value.strip().decode(
                "latin-1"
            )
        length = int(headers.get("content-length", "0"))
        if length < 0 or length > 128 * 1024:
            return None
        body = bytearray(rest)
        while len(body) < length:
            chunk = connection.recv(min(4096, length - len(body)))
            if not chunk:
                return None
            body.extend(chunk)
        return {
            "method": method,
            "target": target,
            "version": version,
            "headers": headers,
            "body": bytes(body[:length]),
        }


def _standard_handler(
    cpu_items,
    os_items,
    disk_items,
    *,
    cpu_context=None,
    pull_items=None,
    chunked=False,
    cpu_fault=None,
    os_fault=None,
    disk_fault=None,
):
    def handler(_connection, request, _index):
        body = request["body"]
        kind = _query_kind(body)
        relates_to = _message_id(body)

        def fault(code):
            response = _fault_response(
                access_denied=code == "denied",
                relates_to=relates_to,
            )
            return _http_response(
                response,
                status=500,
                reason="Internal Server Error",
            )
        if kind == "PULL":
            response = _enumerate_response(
                pull_items or [],
                ended=True,
                relates_to=relates_to,
                pull=True,
            )
            return _http_response(response, chunked=chunked)
        if kind == probe.QUERY_CPU:
            if cpu_fault is not None:
                return fault(cpu_fault)
            response = _enumerate_response(
                cpu_items,
                context=cpu_context,
                ended=cpu_context is None,
                relates_to=relates_to,
            )
        elif kind == probe.QUERY_OS:
            if os_fault is not None:
                return fault(os_fault)
            response = _enumerate_response(
                os_items,
                relates_to=relates_to,
            )
        elif kind == probe.QUERY_DISK:
            if disk_fault is not None:
                return fault(disk_fault)
            response = _enumerate_response(
                disk_items,
                relates_to=relates_to,
            )
        else:
            return _http_response(b"", status=400, reason="Bad Request")
        return _http_response(response, chunked=chunked)

    return handler


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI needed for temporary certificates")
class WindowsProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._temp.name)
        cls.addClassCleanup(cls._temp.cleanup)
        _temporary_certificates(cls.folder)

    def _query(self, port, server_cert="server_a"):
        return probe.query(
            "127.0.0.1",
            port,
            self.folder / f"{server_cert}.pem",
            self.folder / "client.pem",
            self.folder / "client.key",
        )

    def _assert_probe_error(self, code, callable_object, *args, **kwargs):
        with self.assertRaises(probe.ProbeError) as raised:
            callable_object(*args, **kwargs)
        self.assertEqual(str(raised.exception), code)
        self.assertEqual(raised.exception.code, code)

    def test_positive_metrics_protocol_and_partial_chain(self):
        cpu_items = [
            _item({"LoadPercentage": "10"}),
            _item({"LoadPercentage": "30"}),
        ]
        os_items = [
            _item(
                {
                    "TotalVisibleMemorySize": "1000",
                    "FreePhysicalMemory": "400",
                    "SystemDrive": "C:\\",
                    "LastBootUpTime": "20260102030405.123456+480",
                    "CSName": "Studio-PC",
                }
            )
        ]
        disk_items = [
            _item(
                {
                    "DeviceID": "C:",
                    "DriveType": "2",
                    "Size": "2000",
                    "FreeSpace": "0",
                }
            ),
            _item(
                {
                    "DeviceID": "D:",
                    "DriveType": "3",
                    "Size": "1000",
                    "FreeSpace": "500",
                }
            ),
            _item(
                {
                    "DeviceID": "C:",
                    "DriveType": "3",
                    "Size": "2000",
                    "FreeSpace": "500",
                }
            ),
        ]
        handler = _standard_handler(
            cpu_items,
            os_items,
            disk_items,
        )
        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
            requests = list(server.requests)

        expected_boot = int(
            datetime.datetime(
                2026,
                1,
                1,
                19,
                4,
                5,
                123000,
                tzinfo=datetime.timezone.utc,
            ).timestamp()
            * 1000
        )
        self.assertEqual(
            result,
            {
                "cpu_percent": 20.0,
                "memory_percent": 60.0,
                "disk_percent": 75.0,
                "boot_ms": expected_boot,
                "hostname": "Studio-PC",
            },
        )
        self.assertEqual(len(requests), 3)
        seen_queries = set()
        for request in requests:
            self.assertEqual(request["method"], "POST")
            self.assertEqual(request["target"], "/wsman")
            self.assertEqual(request["version"], "HTTP/1.1")
            self.assertEqual(
                request["headers"]["authorization"],
                "http://schemas.dmtf.org/wbem/wsman/1/wsman/"
                "secprofile/https/mutual",
            )
            self.assertEqual(
                request["headers"]["content-type"],
                "application/soap+xml;charset=utf-8",
            )
            self.assertIn(probe.WMI_RESOURCE_URI.encode(), request["body"])
            self.assertNotIn(b"windows/shell", request["body"])
            root = ET.fromstring(request["body"])
            values = {}
            dialects = []
            for element in root.iter():
                values.setdefault(_local_name(element.tag), []).append(
                    (element.text or "").strip()
                )
                if _local_name(element.tag) == "Filter":
                    dialects.append(element.attrib.get("Dialect"))
            self.assertIn(probe.WMI_RESOURCE_URI, values["ResourceURI"])
            self.assertEqual(dialects, [probe.WQL_DIALECT])
            self.assertIn(
                f"https://127.0.0.1:{server.port}/wsman",
                values["To"],
            )
            self.assertEqual(values["OptimizeEnumeration"], [""])
            self.assertIn("OperationTimeout", values)
            self.assertIn("MaxEnvelopeSize", values)
            seen_queries.add(values["Filter"][0])
        self.assertEqual(
            seen_queries,
            {
                probe.QUERY_CPU,
                probe.QUERY_OS,
                probe.QUERY_DISK,
            },
        )
        self.assertIn("CSName", probe.QUERY_OS)
        self.assertNotIn("DNSHostName", probe.QUERY_OS)
        self.assertFalse(any(
            "Win32_ComputerSystem" in query for query in seen_queries
        ))
        self.assertEqual(
            [_query_kind(request["body"]) for request in requests],
            [
                probe.QUERY_CPU,
                probe.QUERY_OS,
                probe.QUERY_DISK,
            ],
        )

    def test_chunked_response_supported(self):
        handler = _standard_handler(
            [_item({"LoadPercentage": "42"})],
            [],
            [],
            chunked=True,
        )
        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
        self.assertEqual(result["cpu_percent"], 42.0)

    def test_pull_fallback_averages_all_processors(self):
        handler = _standard_handler(
            [_item({"LoadPercentage": "10"})],
            [_item({"SystemDrive": "C:"})],
            [],
            cpu_context="ctx-cpu",
            pull_items=[_item({"LoadPercentage": "30"})],
        )
        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
            count = len(server.requests)
            requests = list(server.requests)
        self.assertEqual(result["cpu_percent"], 20.0)
        self.assertEqual(count, 4)
        pull_bodies = [
            request["body"]
            for request in requests
            if b"<n:Pull" in request["body"]
        ]
        self.assertEqual(len(pull_bodies), 1)
        pull_root = ET.fromstring(pull_bodies[0])
        pull_max = [
            element
            for element in pull_root.iter()
            if _local_name(element.tag) == "MaxElements"
        ]
        self.assertEqual(len(pull_max), 1)
        self.assertEqual(
            pull_max[0].tag,
            f"{{{probe.WSEN_NS}}}MaxElements",
        )

    def test_n_items_and_nested_datetime_supported(self):
        def handler(_connection, request, _index):
            kind = _query_kind(request["body"])
            relates_to = _message_id(request["body"])
            if kind == probe.QUERY_CPU:
                return _http_response(
                    _enumerate_response(
                        [_item({"LoadPercentage": "20"})],
                        relates_to=relates_to,
                    )
                )
            if kind == probe.QUERY_OS:
                inner = (
                    "<n:EnumerateResponse><w:EnumerationContext/>"
                    f'<n:Items xmlns:n="{probe.WSEN_NS}">'
                    '<p:Win32_OperatingSystem xmlns:p="'
                    f'{probe.WMI_RESOURCE_URI[:-1]}Win32_OperatingSystem">'
                    "<p:TotalVisibleMemorySize>4000</p:TotalVisibleMemorySize>"
                    "<p:FreePhysicalMemory>1000</p:FreePhysicalMemory>"
                    "<p:SystemDrive>C:</p:SystemDrive>"
                    "<p:LastBootUpTime><p:Datetime>"
                    "2025-01-02T08:00:00Z"
                    "</p:Datetime></p:LastBootUpTime>"
                    "<p:CSName>Nested-PC</p:CSName>"
                    "</p:Win32_OperatingSystem>"
                    "</n:Items><w:EndOfSequence/>"
                    "</n:EnumerateResponse>"
                )
                return _http_response(_soap_envelope(inner, relates_to))
            if kind == probe.QUERY_DISK:
                return _http_response(
                    _enumerate_response(
                        [
                            _item(
                                {
                                    "DeviceID": "C:",
                                    "DriveType": "3",
                                    "Size": "100",
                                    "FreeSpace": "10",
                                }
                            )
                        ],
                        relates_to=relates_to,
                    )
                )
            return _http_response(b"", status=400, reason="Bad Request")

        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
        self.assertEqual(
            result,
            {
                "cpu_percent": 20.0,
                "memory_percent": 75.0,
                "disk_percent": 90.0,
                "boot_ms": 1735804800000,
                "hostname": "Nested-PC",
            },
        )

    def test_all_metrics_missing_is_invalid(self):
        handler = _standard_handler(
            [],
            [_item({"CSName": "Only-Hostname"})],
            [],
        )
        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("invalid", self._query, server.port)

    def test_missing_or_invalid_hostname_degrades_without_losing_metrics(self):
        cpu_items = [_item({"LoadPercentage": "21"})]
        disk_items = [
            _item(
                {
                    "DeviceID": "C:",
                    "DriveType": "3",
                    "Size": "1000",
                    "FreeSpace": "750",
                }
            )
        ]
        cases = (
            {},
            {"CSName": ""},
            {"CSName": "Bad Name", "DNSHostName": "fallback.example"},
            {"DNSHostName": "fallback.example"},
            {"Name": "Ignored-PC"},
        )
        for extra in cases:
            with self.subTest(extra=extra):
                os_item = {
                    "TotalVisibleMemorySize": "1000",
                    "FreePhysicalMemory": "250",
                    "SystemDrive": "C:",
                }
                os_item.update(extra)
                handler = _standard_handler(
                    cpu_items,
                    [_item(os_item)],
                    disk_items,
                )
                with _TLSServer(self.folder, handler) as server:
                    result = self._query(server.port)
                self.assertEqual(result["cpu_percent"], 21.0)
                self.assertEqual(result["memory_percent"], 75.0)
                self.assertEqual(result["disk_percent"], 25.0)
                self.assertIsNone(result["hostname"])

    def test_os_query_fault_degrades_without_losing_other_metrics(self):
        handler = _standard_handler(
            [_item({"LoadPercentage": "18"})],
            [
                _item(
                    {
                        "TotalVisibleMemorySize": "1000",
                        "FreePhysicalMemory": "500",
                        "SystemDrive": "C:",
                        "CSName": "Unavailable-PC",
                    }
                )
            ],
            [
                _item(
                    {
                        "DeviceID": "C:",
                        "DriveType": "3",
                        "Size": "1000",
                        "FreeSpace": "500",
                    }
                )
            ],
            os_fault="invalid",
        )
        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
        self.assertEqual(result["cpu_percent"], 18.0)
        self.assertIsNone(result["memory_percent"])
        self.assertIsNone(result["disk_percent"])
        self.assertIsNone(result["boot_ms"])
        self.assertIsNone(result["hostname"])

    def test_hostname_validation_and_no_dns_fallback(self):
        longest = "A" * 63
        self.assertEqual(probe.normalize_hostname(" Studio-PC "), "Studio-PC")
        self.assertEqual(probe.normalize_hostname(longest), longest)
        for bad in (
            None,
            7,
            "",
            "   ",
            "bad name",
            "bad\tname",
            "bad\nname",
            "bad\x00name",
            "bad\u200bname",
            "A" * 64,
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(probe.normalize_hostname(bad))
        self.assertEqual(
            probe._hostname(
                [{"CSName": "Primary-PC", "DNSHostName": "dns.example"}]
            ),
            "Primary-PC",
        )
        self.assertIsNone(
            probe._hostname(
                [{"CSName": "bad name", "DNSHostName": "fallback.example"}]
            )
        )
        self.assertIsNone(
            probe._hostname([{"DNSHostName": "fallback.example"}])
        )
        self.assertIsNone(probe._hostname([{"Name": "Primary-PC"}]))
        self.assertEqual(
            probe._hostname(
                [{"CSName": "bad name"}, {"CSName": "Second-PC"}]
            ),
            "Second-PC",
        )

    def test_partial_metric_loss_degrades_to_none(self):
        handler = _standard_handler(
            [_item({"LoadPercentage": "not-a-number"})],
            [
                _item(
                    {
                        "TotalVisibleMemorySize": "1000",
                        "FreePhysicalMemory": "500",
                        "SystemDrive": "C:",
                        "LastBootUpTime": "20260101000000.000000+000",
                        "CSName": "Partial-PC",
                    }
                )
            ],
            [
                _item(
                    {
                        "DeviceID": "C:",
                        "DriveType": "3",
                        "Size": "0",
                        "FreeSpace": "0",
                    }
                )
            ],
        )
        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
        self.assertIsNone(result["cpu_percent"])
        self.assertEqual(result["memory_percent"], 50.0)
        self.assertIsNone(result["disk_percent"])
        self.assertIsInstance(result["boot_ms"], int)
        self.assertEqual(result["hostname"], "Partial-PC")

    def test_soap_fault_on_one_query_degrades(self):
        handler = _standard_handler(
            [],
            [
                _item(
                    {
                        "TotalVisibleMemorySize": "1000",
                        "FreePhysicalMemory": "250",
                        "SystemDrive": "C:",
                        "CSName": "Partial-PC",
                    }
                )
            ],
            [
                _item(
                    {
                        "DeviceID": "C:",
                        "DriveType": "3",
                        "Size": "1000",
                        "FreeSpace": "750",
                    }
                )
            ],
            cpu_fault="invalid",
        )
        with _TLSServer(self.folder, handler) as server:
            result = self._query(server.port)
        self.assertIsNone(result["cpu_percent"])
        self.assertEqual(result["memory_percent"], 75.0)
        self.assertEqual(result["disk_percent"], 25.0)
        self.assertEqual(result["hostname"], "Partial-PC")

    def test_all_access_denied_faults_raise_denied(self):
        def handler(_connection, request, _index):
            body = _message_id(request["body"])
            return _http_response(
                _fault_response(access_denied=True, relates_to=body),
                status=500,
                reason="Internal Server Error",
            )

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("denied", self._query, server.port)
            self.assertEqual(len(server.requests), 3)

    def test_http_401_and_403_raise_denied(self):
        for status, reason in ((401, "Unauthorized"), (403, "Forbidden")):
            with self.subTest(status=status):
                def handler(_connection, _request, _index):
                    return _http_response(
                        b"",
                        status=status,
                        reason=reason,
                    )

                with _TLSServer(self.folder, handler) as server:
                    self._assert_probe_error(
                        "denied",
                        self._query,
                        server.port,
                    )
                    self.assertEqual(len(server.requests), 1)

    def test_empty_http_503_is_unreachable(self):
        def handler(_connection, _request, _index):
            return _http_response(
                b"",
                status=503,
                reason="Service Unavailable",
            )

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error(
                "unreachable",
                self._query,
                server.port,
            )
            self.assertEqual(len(server.requests), 1)

    def test_server_certificate_mismatch_is_identity(self):
        handler = _standard_handler([], [], [])
        with _TLSServer(
            self.folder,
            handler,
            server_cert="server_b",
        ) as server:
            self._assert_probe_error(
                "identity",
                self._query,
                server.port,
                "server_a",
            )

    def test_ip_san_mismatch_is_identity(self):
        handler = _standard_handler([], [], [])
        with _TLSServer(
            self.folder,
            handler,
            server_cert="wrong_ip",
        ) as server:
            self._assert_probe_error(
                "identity",
                self._query,
                server.port,
                "wrong_ip",
            )

    def test_exact_der_match_after_trusted_chain(self):
        handler = _standard_handler([], [], [])
        with _TLSServer(
            self.folder,
            handler,
            server_cert="server_b",
        ) as server:
            self._assert_probe_error(
                "identity",
                self._query,
                server.port,
                "ca",
            )

    def test_invalid_arguments(self):
        good_cert = self.folder / "server_a.pem"
        good_client = self.folder / "client.pem"
        good_key = self.folder / "client.key"
        bad_pem = self.folder / "bad.pem"
        bad_pem.write_text("not a certificate", encoding="ascii")
        two_certs = self.folder / "two.pem"
        two_certs.write_text(
            good_cert.read_text("ascii") + (self.folder / "server_b.pem").read_text("ascii"),
            encoding="ascii",
        )
        cases = (
            ("localhost", 5986, good_cert, good_client, good_key),
            ("::1", 5986, good_cert, good_client, good_key),
            ("127.0.0.01", 5986, good_cert, good_client, good_key),
            ("127.0.0.1", 0, good_cert, good_client, good_key),
            ("127.0.0.1", 65536, good_cert, good_client, good_key),
            ("127.0.0.1", True, good_cert, good_client, good_key),
            (
                "127.0.0.1",
                5986,
                str(good_cert),
                good_client,
                good_key,
            ),
            (
                "127.0.0.1",
                5986,
                self.folder / "missing.pem",
                good_client,
                good_key,
            ),
            (
                "127.0.0.1",
                5986,
                bad_pem,
                good_client,
                good_key,
            ),
            (
                "127.0.0.1",
                5986,
                two_certs,
                good_client,
                good_key,
            ),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                self._assert_probe_error(
                    "invalid",
                    probe.query,
                    *arguments,
                )

    def test_mismatched_client_key_is_identity(self):
        self._assert_probe_error(
            "identity",
            probe.query,
            "127.0.0.1",
            5986,
            self.folder / "server_a.pem",
            self.folder / "client.pem",
            self.folder / "server_a.key",
        )

    def test_tls13_context_enables_post_handshake_client_auth(self):
        context = probe._build_context(
            (self.folder / "server_a.pem").read_text(encoding="ascii"),
            self.folder / "client.pem",
            self.folder / "client.key",
        )
        self.assertTrue(context.post_handshake_auth)

    def test_redirect_is_rejected_without_following(self):
        def handler(_connection, _request, _index):
            return _http_response(
                b"",
                status=302,
                reason="Found",
                headers=(("Location", "https://127.0.0.1:1/wsman"),),
            )

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("invalid", self._query, server.port)
            self.assertEqual(len(server.requests), 1)

    def test_dtd_and_external_entity_are_rejected(self):
        def handler(_connection, request, _index):
            relates_to = _message_id(request["body"])
            body = (
                '<?xml version="1.0"?>'
                '<!DOCTYPE s:Envelope ['
                '<!ENTITY xxe SYSTEM "file:///etc/passwd">'
                ']>'
                '<s:Envelope '
                'xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                f"<s:Header><a:RelatesTo xmlns:a=\"http://schemas.xmlsoap.org/"
                f"ws/2004/08/addressing\">{relates_to}</a:RelatesTo></s:Header>"
                "<s:Body>&xxe;</s:Body>"
                "</s:Envelope>"
            ).encode("utf-8")
            return _http_response(body)

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("invalid", self._query, server.port)
            self.assertEqual(len(server.requests), 1)

    def test_malformed_xml_is_rejected(self):
        def handler(_connection, _request, _index):
            return _http_response(b"<s:Envelope")

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("invalid", self._query, server.port)

    def test_mismatched_relates_to_is_rejected(self):
        def handler(_connection, request, _index):
            response = _enumerate_response(
                [],
                relates_to="uuid:not-the-request-id",
            )
            return _http_response(response)

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("invalid", self._query, server.port)

    def test_oversized_response_is_rejected(self):
        def handler(_connection, _request, _index):
            return (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/soap+xml;charset=UTF-8\r\n"
                b"Content-Length: 4096\r\n\r\n"
            )

        with mock.patch.object(probe, "MAX_RESPONSE_BYTES", 512):
            with _TLSServer(self.folder, handler) as server:
                self._assert_probe_error(
                    "invalid",
                    self._query,
                    server.port,
                )

    def test_malformed_chunked_response_is_rejected(self):
        def handler(_connection, _request, _index):
            return (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/soap+xml;charset=UTF-8\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                b"zz\r\n"
            )

        with _TLSServer(self.folder, handler) as server:
            self._assert_probe_error("invalid", self._query, server.port)

    def test_slow_response_times_out_as_unreachable(self):
        def handler(_connection, _request, _index):
            time.sleep(0.7)
            return _http_response(_enumerate_response([]))

        with mock.patch.object(probe, "TOTAL_TIMEOUT", 0.2):
            with _TLSServer(self.folder, handler) as server:
                started = time.monotonic()
                self._assert_probe_error(
                    "unreachable",
                    self._query,
                    server.port,
                )
                elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)

    def test_connection_refused_is_unreachable(self):
        placeholder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        placeholder.bind(("127.0.0.1", 0))
        port = placeholder.getsockname()[1]
        placeholder.close()
        self._assert_probe_error("unreachable", self._query, port)

    def test_flat_and_package_imports(self):
        self.assertEqual(probe.__name__, "board.edge.windows_probe")
        spec = importlib.util.spec_from_file_location(
            "windows_probe_flat_test",
            Path(probe.__file__),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(callable(module.query))
        self.assertTrue(callable(module.normalize_hostname))
        self.assertTrue(issubclass(module.ProbeError, Exception))

    def test_probe_uses_no_shell_or_external_commands(self):
        tree = ast.parse(inspect.getsource(probe))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".", 1)[0])
        self.assertNotIn("subprocess", imports)
        self.assertNotIn("os", imports)
        self.assertNotIn("shutil", imports)


if __name__ == "__main__":
    unittest.main()

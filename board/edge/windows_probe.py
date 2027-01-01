"""Bounded, read-only Windows WinRM/WMI probe for the PineaCAM board.

Uses only the Python standard library and supports both package imports and
flat board deployment. Three fixed WS-Management enumerations are performed
over mutually authenticated HTTPS; no remote shell or external command runs.
"""

import datetime
import http.client
import ipaddress
import math
from pathlib import Path
import re
import socket
import ssl
import time
import uuid
import xml.etree.ElementTree as ET
from xml.parsers import expat


SOAP12_NS = "http://www.w3.org/2003/05/soap-envelope"
SOAP11_NS = "http://schemas.xmlsoap.org/soap/envelope/"
WSEN_NS = "http://schemas.xmlsoap.org/ws/2004/09/enumeration"
WSMAN_NS = "http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd"
WSMAN_MS_NS = "http://schemas.microsoft.com/wbem/wsman/1/wsman.xsd"
WMI_RESOURCE_URI = "http://schemas.microsoft.com/wbem/wsman/1/wmi/root/cimv2/*"
WQL_DIALECT = "http://schemas.microsoft.com/wbem/wsman/1/WQL"
CERT_AUTH_HEADER = (
    "http://schemas.dmtf.org/wbem/wsman/1/wsman/secprofile/https/mutual"
)

QUERY_CPU = "SELECT LoadPercentage FROM Win32_Processor"
QUERY_OS = (
    "SELECT TotalVisibleMemorySize, FreePhysicalMemory, SystemDrive, "
    "LastBootUpTime, CSName FROM Win32_OperatingSystem"
)
QUERY_DISK = (
    "SELECT DeviceID, DriveType, Size, FreeSpace FROM Win32_LogicalDisk "
    "WHERE DriveType=3"
)

TOTAL_TIMEOUT = 8.0
MAX_RESPONSE_BYTES = 256 * 1024
MAX_PEM_BYTES = 1024 * 1024
MAX_PULLS = 4
MAX_ITEMS = 128
MAX_ENVELOPE_SIZE = 153600
OPERATION_TIMEOUT = "PT4S"

_PEM_CERT_RE = re.compile(
    rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)
_PEM_KEY_RE = re.compile(
    rb"-----BEGIN (?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----"
    rb".*?"
    rb"-----END (?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----",
    re.DOTALL,
)
_CIM_DATETIME_RE = re.compile(
    r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})"
    r"(?:\.(\d{1,6}))?(?:(Z)|([+-])(\d{2,3}))?$"
)
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


class ProbeError(Exception):
    """A safe probe failure with one of four fixed reason codes."""

    CODES = ("denied", "identity", "unreachable", "invalid")

    def __init__(self, code):
        if code not in self.CODES:
            raise ValueError("unsupported probe error")
        self.code = code
        super().__init__(code)


class _QueryFault(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _XmlRejected(Exception):
    pass


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _namespace(tag):
    if not isinstance(tag, str) or not tag.startswith("{"):
        return ""
    return tag[1:].split("}", 1)[0]


def _expanded_name(name):
    return "{" + name if "}" in name else name


def _parse_xml(data):
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ProbeError("invalid")
    if len(data) > MAX_RESPONSE_BYTES:
        raise ProbeError("invalid")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    builder = ET.TreeBuilder()

    def reject(*_args):
        raise _XmlRejected()

    def start(name, attributes):
        converted = {
            _expanded_name(key): value for key, value in attributes.items()
        }
        builder.start(_expanded_name(name), converted)

    def end(name):
        builder.end(_expanded_name(name))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.StartDoctypeDeclHandler = reject
    parser.EntityDeclHandler = reject
    parser.UnparsedEntityDeclHandler = reject
    parser.NotationDeclHandler = reject
    parser.ExternalEntityRefHandler = reject

    try:
        parser.Parse(bytes(data), True)
        root = builder.close()
    except _XmlRejected:
        raise ProbeError("invalid") from None
    except (expat.ExpatError, ValueError, TypeError):
        raise ProbeError("invalid") from None
    if root is None:
        raise ProbeError("invalid")
    return root


def _validate_host(host):
    if not isinstance(host, str) or not host or host != host.strip():
        raise ProbeError("invalid")
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        raise ProbeError("invalid") from None
    if str(address) != host:
        raise ProbeError("invalid")
    return host


def _validate_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ProbeError("invalid")
    return port


def _read_limited(path):
    if not isinstance(path, Path):
        raise ProbeError("invalid")
    try:
        if not path.is_file():
            raise ProbeError("invalid")
        data = path.read_bytes()
    except OSError:
        raise ProbeError("invalid") from None
    if not data or len(data) > MAX_PEM_BYTES:
        raise ProbeError("invalid")
    return data


def _pem_certificates(data):
    blocks = [match.group(0) for match in _PEM_CERT_RE.finditer(data)]
    if not blocks:
        raise ProbeError("invalid")
    certificates = []
    for block in blocks:
        try:
            text = block.decode("ascii")
            der = ssl.PEM_cert_to_DER_cert(text)
        except (UnicodeDecodeError, ssl.SSLError, ValueError):
            raise ProbeError("invalid") from None
        if not der:
            raise ProbeError("invalid")
        certificates.append((text, der))
    return certificates


def _validate_key(data):
    if not _PEM_KEY_RE.search(data):
        raise ProbeError("invalid")
    if b"ENCRYPTED PRIVATE KEY-----" in data:
        raise ProbeError("invalid")


def _build_context(server_pem, client_cert, client_key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # HTTP.sys may request the client certificate after seeing /wsman.
    # A caller-supplied HTTPSConnection context must opt in to TLS 1.3 PHA.
    if ssl.HAS_TLSv1_3 and getattr(context, "post_handshake_auth", None) is not None:
        context.post_handshake_auth = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    try:
        context.load_verify_locations(cadata=server_pem)
    except (ssl.SSLError, ValueError):
        raise ProbeError("invalid") from None
    try:
        context.load_cert_chain(
            certfile=str(client_cert),
            keyfile=str(client_key),
            password=b"",  # Never allow an interactive passphrase prompt.
        )
    except (ssl.SSLError, OSError, ValueError):
        raise ProbeError("identity") from None
    return context


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProbeError("unreachable")
    return remaining


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, *, context, expected_der, timeout):
        self._expected_der = expected_der
        super().__init__(
            host,
            port,
            timeout=timeout,
            context=context,
        )

    def connect(self):
        super().connect()
        peer_der = self.sock.getpeercert(binary_form=True)
        if not isinstance(peer_der, (bytes, bytearray)):
            self.close()
            raise ProbeError("identity")
        if bytes(peer_der) != self._expected_der:
            self.close()
            raise ProbeError("identity")


def _escape_xml_text(value):
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _soap_header(action, host, port, message_id):
    endpoint = f"https://{host}:{port}/wsman"
    return (
        "<s:Header>"
        f'<a:Action s:mustUnderstand="true">{action}</a:Action>'
        f'<a:To s:mustUnderstand="true">{endpoint}</a:To>'
        f'<w:ResourceURI s:mustUnderstand="true">{WMI_RESOURCE_URI}</w:ResourceURI>'
        f'<a:MessageID s:mustUnderstand="true">{message_id}</a:MessageID>'
        f"<w:OperationTimeout>{OPERATION_TIMEOUT}</w:OperationTimeout>"
        f'<w:MaxEnvelopeSize s:mustUnderstand="true">{MAX_ENVELOPE_SIZE}</w:MaxEnvelopeSize>'
        "<a:ReplyTo>"
        '<a:Address s:mustUnderstand="true">'
        "http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous"
        "</a:Address>"
        "</a:ReplyTo>"
        '<x:DataLocale s:mustUnderstand="false" xml:lang="en-US"/>'
        '<w:Locale s:mustUnderstand="false" xml:lang="en-US"/>'
        '<x:SessionId s:mustUnderstand="false">'
        f"uuid:{uuid.uuid4()}</x:SessionId>"
        "</s:Header>"
    )


def _envelope(header, body):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope'
        f' xmlns:s="{SOAP12_NS}"'
        ' xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"'
        f' xmlns:w="{WSMAN_NS}"'
        f' xmlns:x="{WSMAN_MS_NS}"'
        f' xmlns:n="{WSEN_NS}">'
        f"{header}<s:Body>{body}</s:Body></s:Envelope>"
    ).encode("utf-8")


def _enumerate_request(host, port, query):
    message_id = f"uuid:{uuid.uuid4()}"
    header = _soap_header(f"{WSEN_NS}/Enumerate", host, port, message_id)
    body = (
        "<n:Enumerate>"
        "<w:OptimizeEnumeration/>"
        f"<w:MaxElements>{MAX_ITEMS}</w:MaxElements>"
        f'<w:Filter Dialect="{WQL_DIALECT}">{_escape_xml_text(query)}</w:Filter>'
        "</n:Enumerate>"
    )
    return _envelope(header, body), message_id


def _pull_request(host, port, context):
    message_id = f"uuid:{uuid.uuid4()}"
    header = _soap_header(f"{WSEN_NS}/Pull", host, port, message_id)
    body = (
        "<n:Pull>"
        f"<n:EnumerationContext>{_escape_xml_text(context)}</n:EnumerationContext>"
        f"<n:MaxElements>{MAX_ITEMS}</n:MaxElements>"
        "</n:Pull>"
    )
    return _envelope(header, body), message_id


def _read_response_body(connection, response, deadline):
    chunks = []
    total = 0
    while True:
        remaining = _remaining(deadline)
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        amount = min(8192, MAX_RESPONSE_BYTES + 1 - total)
        try:
            chunk = response.read1(amount)
        except (socket.timeout, TimeoutError, ssl.SSLError, OSError):
            raise ProbeError("unreachable") from None
        except (http.client.HTTPException, ValueError):
            raise ProbeError("invalid") from None
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ProbeError("invalid")
        chunks.append(chunk)
    return b"".join(chunks)


def _post_wsman(host, port, context, expected_der, request, message_id, deadline):
    remaining = _remaining(deadline)
    connection = _PinnedHTTPSConnection(
        host,
        port,
        context=context,
        expected_der=expected_der,
        timeout=remaining,
    )
    response = None
    try:
        try:
            connection.connect()
        except ProbeError:
            raise
        except ssl.SSLCertVerificationError:
            raise ProbeError("identity") from None
        except ssl.SSLError as exc:
            reason = str(getattr(exc, "reason", "") or exc).upper()
            if any(
                token in reason
                for token in ("CERT", "UNKNOWN_CA", "BAD_CERT", "ACCESS_DENIED")
            ):
                raise ProbeError("identity") from None
            raise ProbeError("unreachable") from None
        except (socket.timeout, TimeoutError, OSError):
            raise ProbeError("unreachable") from None

        remaining = _remaining(deadline)
        connection.sock.settimeout(remaining)
        try:
            connection.request(
                "POST",
                "/wsman",
                body=request,
                headers={
                    "Content-Type": "application/soap+xml;charset=utf-8",
                    "Authorization": CERT_AUTH_HEADER,
                    "Connection": "close",
                },
            )
            remaining = _remaining(deadline)
            connection.sock.settimeout(remaining)
            response = connection.getresponse()
        except (socket.timeout, TimeoutError, ssl.SSLError, OSError):
            raise ProbeError("unreachable") from None
        except http.client.HTTPException:
            raise ProbeError("invalid") from None

        status = response.status
        if 300 <= status < 400:
            raise ProbeError("invalid")
        if status in (401, 403):
            raise ProbeError("denied")
        if status == 503:
            raise ProbeError("unreachable")
        if status not in (200, 400, 500):
            raise ProbeError("invalid")
        content_type = response.getheader("Content-Type")
        if content_type is not None:
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type != "application/soap+xml":
                raise ProbeError("invalid")
        body = _read_response_body(connection, response, deadline)
        if not body or response.length not in (0, None):
            raise ProbeError("invalid")
        parsed = _parse_soap_response(body, message_id)
        if status != 200:
            raise ProbeError("invalid")
        return parsed
    finally:
        if response is not None:
            try:
                response.close()
            except OSError:
                pass
        try:
            connection.close()
        except OSError:
            pass


def _fault_code(fault):
    values = []
    codes = []
    for element in fault.iter():
        if isinstance(element.text, str) and element.text.strip():
            values.append(element.text.strip())
        if _local_name(element.tag) == "WSManFault":
            code = element.attrib.get("Code") or element.attrib.get("code")
            if code is not None:
                codes.append(code)
    joined = " ".join(values + codes).lower()
    normalized_codes = {code.strip().lower() for code in codes}
    if normalized_codes & {
        "5",
        "0x80070005",
        "80070005",
        "2147942405",
        "0x80041003",
        "80041003",
    }:
        return "denied"
    for token in (
        "accessdenied",
        "access denied",
        "access is denied",
        "unauthorized",
        "not authorized",
        "0x80070005",
        "80070005",
        "2147942405",
        "0x80041003",
        "80041003",
    ):
        if token in joined:
            return "denied"
    return "invalid"


def _property_text(element):
    text = element.text.strip() if isinstance(element.text, str) else ""
    if text:
        return text
    for child in element:
        if _local_name(child.tag) == "Datetime":
            nested = child.text.strip() if isinstance(child.text, str) else ""
            if nested:
                return nested
    return None


def _extract_item_properties(item):
    current = item
    local = _local_name(current.tag)
    if (
        local in (
            "XmlFragment",
            "Win32_Processor",
            "Win32_OperatingSystem",
            "Win32_LogicalDisk",
        )
        and len(current) == 1
        and not (current.text or "").strip()
        and len(current[0]) > 0
    ):
        current = current[0]
    properties = {}
    for child in current:
        if not isinstance(child.tag, str):
            continue
        name = _local_name(child.tag)
        if not name or name == "EndpointReference":
            continue
        text = _property_text(child)
        if name not in properties or (
            properties[name] is None and text is not None
        ):
            properties[name] = text
    return properties


def _extract_items(items_element):
    items = []
    for child in items_element:
        if not isinstance(child.tag, str):
            continue
        if _local_name(child.tag) == "EndpointReference":
            continue
        properties = _extract_item_properties(child)
        if properties:
            items.append(properties)
    return items


def _parse_soap_response(body, expected_message_id):
    root = _parse_xml(body)
    if _local_name(root.tag) != "Envelope":
        raise ProbeError("invalid")
    root_ns = _namespace(root.tag)
    if root_ns not in (SOAP12_NS, SOAP11_NS):
        raise ProbeError("invalid")

    header = None
    soap_body = None
    for child in root:
        if _namespace(child.tag) != root_ns:
            continue
        name = _local_name(child.tag)
        if name == "Header" and header is None:
            header = child
        elif name == "Body" and soap_body is None:
            soap_body = child
        else:
            raise ProbeError("invalid")
    if soap_body is None:
        raise ProbeError("invalid")

    if header is not None:
        for child in header:
            if _local_name(child.tag) == "RelatesTo":
                related = child.text.strip() if child.text else ""
                if related and related != expected_message_id:
                    raise ProbeError("invalid")

    responses = []
    faults = []
    for child in soap_body:
        if not isinstance(child.tag, str):
            continue
        name = _local_name(child.tag)
        if name == "Fault":
            faults.append(child)
        elif name in ("EnumerateResponse", "PullResponse"):
            responses.append(child)
        else:
            raise ProbeError("invalid")

    if faults:
        if len(faults) != 1 or responses:
            raise ProbeError("invalid")
        raise _QueryFault(_fault_code(faults[0]))

    if len(responses) != 1:
        raise ProbeError("invalid")
    response = responses[0]
    if _namespace(response.tag) not in ("", WSEN_NS):
        raise ProbeError("invalid")

    context = None
    end_of_sequence = False
    items = []
    for child in response:
        if not isinstance(child.tag, str):
            continue
        name = _local_name(child.tag)
        if name == "EnumerationContext":
            text = child.text.strip() if child.text else ""
            if text:
                context = text
        elif name == "Items":
            if _namespace(child.tag) not in (
                "",
                WSEN_NS,
                WSMAN_NS,
                WSMAN_MS_NS,
            ):
                raise ProbeError("invalid")
            items.extend(_extract_items(child))
        elif name == "EndOfSequence":
            end_of_sequence = True
    return items, context, end_of_sequence


def _enumerate(host, port, context, expected_der, query, deadline):
    request, message_id = _enumerate_request(host, port, query)
    items, enumeration_context, ended = _post_wsman(
        host,
        port,
        context,
        expected_der,
        request,
        message_id,
        deadline,
    )
    pulls = 0
    while not ended and enumeration_context and pulls < MAX_PULLS:
        if len(items) >= MAX_ITEMS:
            break
        pulls += 1
        request, message_id = _pull_request(
            host,
            port,
            enumeration_context,
        )
        more, enumeration_context, ended = _post_wsman(
            host,
            port,
            context,
            expected_der,
            request,
            message_id,
            deadline,
        )
        items.extend(more)
        if len(items) > MAX_ITEMS:
            items = items[:MAX_ITEMS]
    return items


def _finite_number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _cpu_percent(items):
    values = [
        value
        for value in (
            _finite_number(item.get("LoadPercentage")) for item in items
        )
        if value is not None and 0.0 <= value <= 100.0
    ]
    return float(sum(values) / len(values)) if values else None


def normalize_hostname(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if (
        not 1 <= len(text) <= 63
        or not text.isprintable()
        or any(character.isspace() for character in text)
    ):
        return None
    return text


def _hostname(items):
    for item in items or ():
        if not isinstance(item, dict):
            continue
        name = normalize_hostname(item.get("CSName"))
        if name is not None:
            return name
    return None


def _normalize_drive(value):
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    if len(text) >= 2 and text[0].isalpha() and text[1] == ":":
        return text[:2]
    return None


def _parse_boot_ms(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _CIM_DATETIME_RE.fullmatch(text)
    if match:
        (
            year,
            month,
            day,
            hour,
            minute,
            second,
            fraction,
            zulu,
            sign,
            offset_text,
        ) = match.groups()
        microsecond = int((fraction or "0").ljust(6, "0"))
        offset_minutes = 0
        if sign:
            offset_minutes = int(offset_text)
            if offset_minutes > 1439:
                return None
            if sign == "-":
                offset_minutes = -offset_minutes
        elif zulu:
            offset_minutes = 0
        try:
            local = datetime.datetime(
                int(year),
                int(month),
                int(day),
                int(hour),
                int(minute),
                int(second),
                microsecond,
                tzinfo=datetime.timezone(
                    datetime.timedelta(minutes=offset_minutes)
                ),
            )
        except (ValueError, OverflowError):
            return None
    else:
        try:
            iso_text = (
                text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            )
            local = datetime.datetime.fromisoformat(iso_text)
        except ValueError:
            return None
        if local.tzinfo is None:
            local = local.replace(tzinfo=datetime.timezone.utc)
    utc = local.astimezone(datetime.timezone.utc)
    delta = utc - _EPOCH
    return (
        delta.days * 86400000
        + delta.seconds * 1000
        + delta.microseconds // 1000
    )


def _os_metrics(items):
    memory_percent = None
    system_drive = None
    boot_ms = None
    for item in items:
        if memory_percent is None:
            total = _finite_number(item.get("TotalVisibleMemorySize"))
            free = _finite_number(item.get("FreePhysicalMemory"))
            if (
                total is not None
                and free is not None
                and total > 0.0
                and 0.0 <= free <= total
            ):
                memory_percent = (total - free) / total * 100.0
                memory_percent = max(0.0, min(100.0, memory_percent))
        if system_drive is None:
            system_drive = _normalize_drive(item.get("SystemDrive"))
        if boot_ms is None:
            boot_ms = _parse_boot_ms(item.get("LastBootUpTime"))
    return memory_percent, system_drive, boot_ms


def _disk_percent(items, system_drive):
    if not system_drive:
        return None
    for item in items:
        if _normalize_drive(item.get("DeviceID")) != system_drive:
            continue
        drive_type = item.get("DriveType")
        if drive_type is not None:
            parsed_type = _finite_number(drive_type)
            if parsed_type is None or parsed_type != 3.0:
                continue
        size = _finite_number(item.get("Size"))
        free = _finite_number(item.get("FreeSpace"))
        if (
            size is None
            or free is None
            or size <= 0.0
            or not 0.0 <= free <= size
        ):
            continue
        percent = (size - free) / size * 100.0
        return max(0.0, min(100.0, percent))
    return None


def query(host, port, server_cert, client_cert, client_key):
    """Read the fixed Windows metrics and hostname over authenticated WinRM."""

    host = _validate_host(host)
    port = _validate_port(port)
    server_data = _read_limited(server_cert)
    client_data = _read_limited(client_cert)
    key_data = _read_limited(client_key)

    server_certificates = _pem_certificates(server_data)
    if len(server_certificates) != 1:
        raise ProbeError("invalid")
    server_pem, expected_der = server_certificates[0]
    _pem_certificates(client_data)
    _validate_key(key_data)

    context = _build_context(server_pem, client_cert, client_key)
    deadline = time.monotonic() + TOTAL_TIMEOUT

    results = {}
    faults = []
    for name, fixed_query in (
        ("cpu", QUERY_CPU),
        ("os", QUERY_OS),
        ("disk", QUERY_DISK),
    ):
        try:
            results[name] = _enumerate(
                host,
                port,
                context,
                expected_der,
                fixed_query,
                deadline,
            )
        except _QueryFault as exc:
            results[name] = None
            faults.append(exc.code)

    if len(faults) == 3:
        raise ProbeError("denied" if "denied" in faults else "invalid")

    cpu_percent = (
        _cpu_percent(results["cpu"])
        if results["cpu"] is not None
        else None
    )
    memory_percent, system_drive, boot_ms = (
        _os_metrics(results["os"])
        if results["os"] is not None
        else (None, None, None)
    )
    disk_percent = (
        _disk_percent(results["disk"], system_drive)
        if results["disk"] is not None and system_drive is not None
        else None
    )
    readings = {
        "cpu_percent": cpu_percent,
        "memory_percent": memory_percent,
        "disk_percent": disk_percent,
        "boot_ms": boot_ms,
        "hostname": (
            _hostname(results["os"]) if results["os"] is not None else None
        ),
    }
    if all(
        readings[name] is None
        for name in (
            "cpu_percent",
            "memory_percent",
            "disk_percent",
            "boot_ms",
        )
    ):
        raise ProbeError("invalid")
    return readings

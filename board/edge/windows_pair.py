"""First binding over the owner's pinned SSH session. Only public certs cross it."""
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import sys

if __package__:
    from .windows_devices import WindowsDevices
    from .windows_probe import ProbeError, query
else:
    from windows_devices import WindowsDevices
    from windows_probe import ProbeError, query


_NUMERIC_FIELDS = (
    "cpu_percent",
    "memory_percent",
    "disk_percent",
    "boot_ms",
)


def public_cert(pem):
    if not isinstance(pem, str) or not re.fullmatch(
        r"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]{1,16384}-----END CERTIFICATE-----\s*", pem
    ):
        raise ValueError("one public certificate required")
    canonical = ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(pem))
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=canonical)
    return canonical


def prepare(folder, token):
    folder.mkdir(mode=0o700)
    name = "pinea-" + token
    try:
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(folder / "client.key"), "-out", str(folder / "client.pem"),
            "-days", "365", "-sha256", "-subj", "/CN=" + name,
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
            "-addext", "extendedKeyUsage=clientAuth",
            "-addext", "subjectAltName=otherName:1.3.6.1.4.1.311.20.2.3;UTF8:" + name + "@localhost",
        ], check=True, capture_output=True, timeout=30)
        return {"token": token, "cert": public_cert((folder / "client.pem").read_text("ascii"))}
    except BaseException:
        shutil.rmtree(folder)
        raise


def pair(root, request):
    """Called under the board provisioning lock. Never return a key or raw error."""
    pending = root / "windows-pending"
    pending.mkdir(mode=0o700, parents=True, exist_ok=True)
    action = request["action"]
    if action == "prepare":
        token = secrets.token_hex(8)
        return prepare(pending / token, token)
    token = request["token"]
    if not re.fullmatch("[a-f0-9]{16}", token):
        raise ValueError("invalid token")
    folder = pending / token
    if folder.is_symlink() or not folder.is_dir():
        return {"error": "missing"}
    if action == "cancel":
        shutil.rmtree(folder)
        return {"cancelled": True}
    if action != "bind":
        raise ValueError("unknown action")
    if not isinstance(request["host"], str):
        raise ValueError("IPv4 text required")
    host = ipaddress.IPv4Address(request["host"])
    if not any(host in ipaddress.ip_network(net) for net in
               ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("private IPv4 required")
    server = folder / "server.pem"
    server.write_text(public_cert(request["server"]), encoding="ascii")
    args = (str(host), 5986, server, folder / "client.pem", folder / "client.key")
    # Prove both identities and access before publishing a device in the list.
    try:
        readings = query(*args)
    except ProbeError as exc:
        return {"error": str(exc) if str(exc) in ("denied", "identity", "unreachable") else "invalid"}
    if not isinstance(readings, dict) or not any(
        readings.get(name) is not None for name in _NUMERIC_FIELDS
    ):
        return {"error": "invalid"}
    device_id = WindowsDevices(root / "windows").add(
        request["label"], *args, hostname=readings.get("hostname"))
    shutil.rmtree(folder)
    return {"device_id": device_id}


def main():
    import fcntl
    os.umask(0o077)
    root = Path("/root/.spiderman-edge/security-lan")
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / "windows-pair.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(json.dumps(pair(root, json.loads(sys.stdin.buffer.read(24577)))))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print('{"error":"setup"}')

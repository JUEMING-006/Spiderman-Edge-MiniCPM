"""Short-lived device invitation and Wi-Fi service discovery for Edge Watch."""
import hashlib
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from tempfile import TemporaryDirectory
from pathlib import Path


def identity(folder):
    """Keep one TLS leaf per board outside the replaceable application."""
    path = folder / "lan-identity.pem"
    if path.is_symlink():
        raise PermissionError("unsafe identity")
    if not path.exists():
        with TemporaryDirectory(dir=folder) as tmp:
            key, cert = Path(tmp) / "key", Path(tmp) / "cert"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "ec",
                "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-days", "730", "-subj", "/CN=EdgeWatch",
                "-addext", "basicConstraints=critical,CA:FALSE",
                "-keyout", str(key), "-out", str(cert),
            ], capture_output=True, timeout=8, check=True)
            bundle = Path(tmp) / "bundle"
            bundle.write_bytes(cert.read_bytes() + key.read_bytes())
            os.chmod(bundle, 0o600)
            bundle.replace(path)
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise PermissionError("unsafe identity")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(path)
    leaf = path.read_text("ascii").split("-----END CERTIFICATE-----", 1)[0]
    der = ssl.PEM_cert_to_DER_cert(leaf + "-----END CERTIFICATE-----")
    return tls, hashlib.sha256(der).hexdigest()


class Invitation:
    """One pending request. Approval binds the exact candidate and invitation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.deadline = 0
        self.code = self.request = self.name = ""
        self.approved = False
        self.claimed = False
        self.pin = ""

    def begin(self, code, lifetime):
        with self.lock:
            self.claimed = False
            self.code = code
            self.request = self.name = ""
            self.approved = False
            self.deadline = time.monotonic() + lifetime

    def cancel(self, code=None):
        with self.lock:
            if code is None or code == self.code:
                self.code = self.request = self.name = ""
                self.approved = False
                self.deadline = 0

    def status(self, code=None):
        with self.lock:
            if (not self.code or (code is not None and code != self.code)
                    or time.monotonic() >= self.deadline):
                return None
            return self.name, self.approved

    def approve(self, code, name):
        with self.lock:
            if (not name or self.name != name or self.code != code
                    or time.monotonic() >= self.deadline or self.approved):
                return False
            self.approved = True
            return True

    def poll(self, request, claim):
        with self.lock:
            if (not self.code or self.claimed or time.monotonic() >= self.deadline
                    or (self.request and self.request != request)):
                return None
            if not self.request:
                self.request = request
                digest = hashlib.sha256((self.pin + request).encode("ascii"))
                self.name = "电脑-" + digest.hexdigest()[:10].upper()
            if not self.approved or not claim:
                return ()
            self.claimed = True
            return self.code, self.name


def discovery_socket(host, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if host.startswith("127."):
            sock.bind((host, port))
        else:
            # Linux receives subnet broadcast packets only on a wildcard or
            # broadcast socket. Confine this protocol to the board Wi-Fi NIC.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"wlan0\0")
            sock.bind(("", port))
        sock.setblocking(False)
        return sock
    except BaseException:
        sock.close()
        raise


def discover(sock, invitation, allowed):
    try:
        data, peer = sock.recvfrom(128)
        if not allowed(peer[0]) or not re.fullmatch(rb"edge-find-v2 [a-f0-9]{32}", data):
            return
        state = "open" if invitation.status() is not None else "known"
        sock.sendto(data + b" " + invitation.pin.encode("ascii") + b" " + state.encode(), peer)
    except OSError:
        pass

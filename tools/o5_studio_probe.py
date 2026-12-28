"""One-shot synthetic HTTP tool for O5 Harness. No device data or external actions."""
import hmac
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def official_peer(peer, server):
    """On Linux match the calling socket to the stock Harness executable."""
    binary = Path('/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs')
    if peer[0] != '127.0.0.1' or server[0] != '127.0.0.1':
        return False
    for p in Path('/proc').glob('[0-9]*'):
        try:
            if not (p / 'exe').samefile(binary):
                continue
            sockets = set()
            for fd in (p / 'fd').iterdir():
                try:
                    sockets.add(str(fd.readlink()))
                except OSError:
                    continue
            for table, address in [('tcp', '0100007F'), ('tcp6', '0000000000000000FFFF00000100007F')]:
                path = p / 'net' / table
                if not path.exists():
                    continue
                for line in path.read_text().splitlines()[1:]:
                    row = line.split()
                    if (len(row) >= 10 and row[1] == f'{address}:{peer[1]:04X}'
                            and row[2] == f'{address}:{server[1]:04X}'
                            and row[3] == '01' and f'socket:[{row[9]}]' in sockets):
                        return True
        except OSError:
            continue
    return False


class _Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def _process(self):
        probe = self.server.probe
        started = time.monotonic()
        try:
            status, payload, owned = probe.handle(self)
        except (OSError, ValueError, RecursionError):
            status, payload, owned = 400, {}, False
        data = json.dumps(payload, ensure_ascii=False).encode()
        sent = False
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            sent = True
        except OSError:
            pass
        finally:
            probe.record(status, owned, sent, started, self.path)

    do_POST = do_GET = do_PUT = do_DELETE = _process


class StudioProbe:
    """A fresh instance per trial. Serialize requests so only one result can be issued."""

    def __init__(self, owner=official_peer):
        self._owner = owner
        self._key = secrets.token_hex(24)
        self._number = None
        self._events = []
        self._http = HTTPServer(('127.0.0.1', 0), _Request)
        self._http.probe = self
        self.address = self._http.server_address
        self._thread = threading.Thread(target=self._http.serve_forever, args=(0.1,), daemon=True)

    def spec(self):
        return dict(name='studio_probe', description='工作室验收工具。每次查询验收数字必须调用，无参数。成功时逐位读出 digits，失败时只说暂不可用，禁止复用旧数字。',
                    url=f'http://127.0.0.1:{self.address[1]}/studio',
                    parameters=dict(type='object', properties={}, required=[], additionalProperties=False),
                    headers={'X-Studio-Probe': self._key}, foreground=True, background=False,
                    timeoutSeconds=4, maxResultChars=256)

    paths = ('/studio',)

    def handle(self, request):
        headers = request.headers
        if request.command != 'POST':
            return 405, {}, False
        if request.path not in self.paths:
            return 404, {}, False
        if (headers.get_all('X-Studio-Probe') is None or len(headers.get_all('X-Studio-Probe')) != 1
                or not headers['X-Studio-Probe'].isascii()
                or not hmac.compare_digest(headers['X-Studio-Probe'], self._key)):
            return 403, {}, False
        if headers.get_content_type() != 'application/json':
            return 415, {}, False
        lengths = headers.get_all('Content-Length', [])
        if 'Transfer-Encoding' in headers or len(lengths) != 1 or not lengths[0].isdigit():
            return 400, {}, False
        n = int(lengths[0])
        if n > 256:
            return 413, {}, False
        raw = request.rfile.read(n)
        if len(raw) != n or json.loads(raw.decode('utf-8')) != {}:
            return 400, {}, False
        if not self._owner(request.client_address, self.address):
            return 403, {}, False
        return self.answer(request.path)

    def answer(self, path):
        if self._number is not None:
            return 503, {'synthetic': True, 'error': '暂不可用'}, True
        self._number = str(100000 + secrets.randbelow(900000))
        return 200, {'synthetic': True, 'digits': self._number}, True

    def record(self, status, owned, sent, started, path):
        if len(self._events) < 64:
            self._events.append(dict(status=status, official=owned, sent=sent,
                                     path=path if owned and path in self.paths else None,
                                     at_ms=time.time_ns() // 1_000_000,
                                     elapsed_ms=round((time.monotonic() - started)*1000, 1)))

    def audit(self):
        return [e.copy() for e in self._events]

    def matches(self, spoken):
        return self._number is not None and hmac.compare_digest(self._number, spoken)

    def start(self):
        self._thread.start()

    def close(self):
        if self._thread.is_alive():
            self._http.shutdown()
            self._thread.join(3)
        self._http.server_close()
        self._number = None
        self._key = ''

"""Temporary Wi-Fi test chart. No camera, microphone or control interfaces."""
from pathlib import Path
import secrets
import threading
import time


def _chart(seq):
    """Indexed PNG, generated on the board using only the synthetic frame index."""
    import struct
    import zlib

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    palette = bytes.fromhex("102332 274150 58707c f6fbff ffb24c 30cba5 3996bc 6265af e16572")
    # One traverse takes six seconds at five frames per second.
    x = 10 + abs(seq % 60 - 30) * 10
    bars = b"".join(bytes([i]) * 40 for i in (3, 4, 5, 6, 7, 8, 2, 1))
    grid = (b"\x01" + bytes(19)) * 16
    rows = []
    for y in range(180):
        if y < 30:
            row = bars
        elif y < 150:
            row = bytes([1]) * 320 if y % 20 == 10 else grid
            width = max(1, 9 - abs(y - 90))
            row = row[:x-width] + bytes([4]) * (2*width+1) + row[x+width+1:]
        elif y < 160:
            row = (b"\x02" + bytes(9)) * 32
        else:
            row = bytes([5]) * x + bytes([1]) * (320-x)
        rows.append(b"\0" + row)
    header = struct.pack(">IIBBBBB", 320, 180, 8, 3, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"PLTE", palette)
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 1)) + chunk(b"IEND", b""))


class LanProbe:
    def __init__(self):
        # Keep the normal Feishu startup path free of HTTP server imports.
        if __package__:
            from .live import wifi_address
        else:
            from live import wifi_address
        from http.server import BaseHTTPRequestHandler, HTTPServer

        page = Path(__file__).with_name("lan_probe.html").read_bytes()
        self.number = f"{secrets.randbelow(10000):04d}"
        self.path = "/check/" + secrets.token_urlsafe(16) + "/"
        self.stopped = threading.Event()
        probe = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 1

            def log_message(self, *args):
                pass

            def send_error(self, code, *args):
                self.send_response_only(code)
                self.end_headers()

            def do_GET(self):
                path = self.path.partition("?")[0]
                if (not probe.active() or self.headers.get("Host") != probe.host
                        or path not in (probe.path, probe.path + "echo", probe.path + "frame")):
                    self.send_error(404)
                    return
                frame = path == probe.path + "frame"
                if frame:
                    seq = int((time.monotonic() - probe.started) * 5)
                    if seq != probe.last_seq:
                        probe.last_frame = _chart(seq)
                        probe.last_seq = seq
                    data, mime = probe.last_frame, "image/png"
                elif path == probe.path:
                    data, mime = page, "text/html; charset=utf-8"
                else:
                    data, mime = probe.number.encode("ascii"), "text/plain; charset=utf-8"
                remaining = int((probe.deadline - time.monotonic()) * 1000)
                if remaining <= 0 or probe.stopped.is_set():
                    self.send_error(404)
                    return
                self.send_response_only(200)
                self.send_header("Content-Type", mime)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Remaining-Ms", str(remaining))
                if frame:
                    self.send_header("X-Frame", str(seq))
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                                 "script-src 'unsafe-inline'; img-src blob:; connect-src 'self'; frame-ancestors 'none'; "
                                 "base-uri 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(data)

        class Server(HTTPServer):
            def server_bind(self):
                # HTTPServer normally performs a reverse DNS lookup on startup.
                from socketserver import TCPServer
                TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address

            def handle_error(self, *args):
                pass  # Never log LAN endpoints or requests.

        self.server = Server((wifi_address(), 0), Handler)
        self.server.timeout = .2
        self.host = "%s:%s" % self.server.server_address
        self.url = "http://" + self.host + self.path
        self.started = time.monotonic()
        self.deadline = self.started + 120
        self.last_seq, self.last_frame = None, None
        try:
            threading.Thread(target=self._serve, daemon=True).start()
        except Exception:
            self.server.server_close()
            raise

    def active(self):
        return not self.stopped.is_set() and time.monotonic() < self.deadline

    def _serve(self):
        try:
            with self.server:
                while self.active():
                    self.server.handle_request()
        finally:
            self.stopped.set()

    def stop(self):
        self.stopped.set()

    def card(self):
        def plain(text):
            return {"tag": "plain_text", "content": text}

        return {
            "header": {"template": "blue", "title": plain("松果 CAM · 局域网测试")},
            "elements": [
                {"tag": "div", "text": plain(
                    f"本次编号  {self.number}\n手机与设备保持同一 Wi-Fi。请在 {max(0, int(self.deadline-time.monotonic()))} 秒内打开，核对页面编号。")},
                {"tag": "action", "actions": [
                    {"tag": "button", "type": "primary", "text": plain("打开测试页"), "url": self.url}]},
                {"tag": "div", "text": plain("请观察橙色标线和帧率。画面由设备合成，不采集音视频。请勿转发，发送「结束测试」可提前关闭。")},
            ],
        }

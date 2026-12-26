"""Opt-in, short, plaintext demo for an isolated Wi-Fi and staged objects.

Monitor supplies only the latest JPEG and owns the hardware lease. The
one-use PIN and viewer binding limit accidental sharing, not LAN interception.
"""
from pathlib import Path
import secrets
import threading
import time

if __package__:
    from .camera_quality import LIVE_PROFILES
else:
    from camera_quality import LIVE_PROFILES

VOICE_PORT = 18761


class LanDemo:
    purpose = "video"
    flags = "V"

    def __init__(self, signer=None, alarm=False, volume=45, watching=False):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        if __package__:
            from .live import wifi_address
        else:
            from live import wifi_address

        page = Path(__file__).with_name("lan_demo.html").read_bytes()
        scripts = "'self' 'unsafe-inline'"
        sdk = None
        self.signer = signer
        self.speaker = self.signed = None
        self.quality = "hd"
        self.quality_locked = watching
        self.alarm_enabled = bool(alarm)
        self.alarm_requested = False
        self.last_alarm = 0.0
        self.volume = volume if type(volume) is int and 20 <= volume <= 100 else 45
        self.volume_requested = None
        try:
            sdk = Path(__file__).with_name("h5-sdk.js").read_bytes()
        except FileNotFoundError:
            if signer:
                raise
        if signer:
            import base64
            import hashlib
            import re
            script = Path(__file__).with_name("lan_voice.js").read_bytes()
            page = page.replace(b"<!--voice-->", b"<script>"+script+b"</script>")
            # The pinned Feishu bridge requires Function(). Only admit the
            # exact inline scripts and integrity-checked SDK in voice mode.
            blocks = re.findall(b"<script>(.*?)</script>", page.replace(b"\r\n", b"\n"), re.S)
            scripts = "'self' 'unsafe-eval' " + " ".join(
                "'sha384-" + base64.b64encode(hashlib.sha384(b).digest()).decode() + "'"
                for b in [*blocks, sdk])
        self.grant = self
        self.closed = threading.Event()
        self.lock = threading.RLock()
        self.pin = f"{secrets.randbelow(1000000):06d}"
        self.path = "/show/" + secrets.token_urlsafe(18) + "/"
        self.tries = 0
        self.viewer = self.token = None
        self.used = False
        self.jpeg = None
        self.seq = 0
        self.produced = self.last_pull = 0
        demo = self

        class Server(HTTPServer):
            def server_bind(self):
                from socketserver import TCPServer
                TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address

            def handle_error(self, *args):
                pass

        class Handler(BaseHTTPRequestHandler):
            timeout = 1

            def log_message(self, *args):
                pass

            def send_error(self, code, *args):
                self.send_response_only(code)
                self.end_headers()

            def reply(self, code, data=b"", mime="text/plain", seq=None, frame_quality=None):
                self.send_response_only(code)
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("Content-Type", mime)
                if code != 204:
                    self.send_header("Content-Length", str(len(data)))
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                self.send_header("Content-Security-Policy", "default-src 'none'; img-src blob:; "
                                 f"style-src 'unsafe-inline'; script-src {scripts}; "
                                 "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
                if seq is not None:
                    self.send_header("X-Frame", str(seq))
                if frame_quality:
                    self.send_header("X-Quality", frame_quality)
                self.send_header("X-Quality-Locked", "1" if demo.quality_locked else "0")
                self.send_header("X-Remaining-Ms", str(max(0, int((demo.deadline-time.monotonic())*1000))))
                self.send_header("X-Volume", str(demo.volume))
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_GET(self):
                viewer_ip = self.client_address[0]
                if (sdk and self.headers.get("Host") == demo.host and self.path == demo.path+"h5-sdk.js"
                        and ((demo.available() and demo.viewer is None)
                             or (demo.active() and demo.viewer == viewer_ip))):
                    self.reply(200, sdk, "application/javascript; charset=utf-8")
                    return
                if (self.headers.get("Host") == demo.host and self.path.partition("?")[0] == demo.path
                        and demo.available() and demo.viewer is None):
                    self.reply(200, page, "text/html; charset=utf-8")
                else:
                    self.reply(404)

            def do_POST(self):
                op = self.path[len(demo.path):]
                size = self.headers.get("Content-Length", "0")
                if (self.headers.get("Host") != demo.host or self.headers.get("Origin") != demo.origin
                        or len(size)>4 or not size.isascii() or not size.isdecimal()
                        or (not 0 < int(size) <= 8236 if op == "pcm"
                            else not 0 < int(size) <= 3
                            if op in ("volume", "quality") else size != "0")
                        or "Transfer-Encoding" in self.headers
                        or not self.path.startswith(demo.path)):
                    self.reply(403)
                    return
                body = self.rfile.read(int(size)) if op in ("pcm", "volume", "quality") else b""
                if len(body) != int(size):
                    return self.reply(400)
                result = demo.request(op, self.client_address[0], self.headers.get("X-Viewer", ""),
                                      self.headers.get("X-After", ""), self.headers.get("X-Turn", ""), body)
                self.reply(*result)

        self.server = Server((wifi_address(), VOICE_PORT if signer else 0), Handler)
        self.server.timeout = .15
        self.host = "%s:%s" % self.server.server_address
        self.origin = "http://" + self.host
        self.url = self.origin + self.path
        self.view_url = self.url + "#" + self.pin
        self.deadline = time.monotonic() + 120
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def available(self):
        now = time.monotonic()
        return (not self.closed.is_set() and now < self.deadline
                and (self.viewer is None or now - self.last_pull < 4))

    def active(self):
        return self.used and self.available()

    def _serve(self):
        try:
            with self.server:
                if self.signer:
                    threading.Thread(target=self._authorize, daemon=True).start()
                while self.available():
                    self.server.handle_request()
        finally:
            self.stop()

    def _authorize(self):
        try:
            self.signed = self.signer.sign(self.url)
        except Exception:
            self.signed = False

    def stop(self):
        with self.lock:
            self.closed.set()
            self.jpeg = self.pin = self.token = None
            self.alarm_requested = False
            self.volume_requested = None
            if self.speaker:
                self.speaker.stop()
                self.speaker = None
        if self.thread.ident is None:
            self.server.server_close()

    def request(self, op, peer, key, after, turn="", body=b""):
        with self.lock:
            if not self.available() or not key or not key.isascii():
                return (403,)
            if op == "claim" and self.viewer is None:
                if not secrets.compare_digest(key, self.pin):
                    self.tries += 1
                    if self.tries >= 3:
                        self.stop()
                    return (403,)
                self.viewer, self.pin = peer, None
                self.token = secrets.token_urlsafe(32)
                self.last_pull = time.monotonic()
                return 200, self.token.encode("ascii")
            if peer != self.viewer or not secrets.compare_digest(key, self.token):
                return (403,)
            if op == "stop":
                self.stop()
                return (204,)
            if op == "alarm" and self.alarm_enabled and self.used and self.active():
                now = time.monotonic()
                if now - self.last_alarm < 2.0:
                    return (429,)
                self.last_alarm = now
                self.alarm_requested = True
                return (204,)
            if op == "volume" and self.alarm_enabled and self.used and self.active():
                if not body or len(body) > 3 or not body.isdigit():
                    return (422,)
                value = int(body)
                if not 20 <= value <= 100:
                    return (422,)
                self.volume = value
                self.volume_requested = value
                setter = getattr(getattr(self.speaker, "audio", None), "set_volume", None)
                if callable(setter):
                    try:
                        setter(value)
                    except Exception:
                        pass
                return 200, str(value).encode("ascii")
            if op == "quality":
                if not self.used or not self.active():
                    return (403,)
                try:
                    value = body.decode("ascii")
                except UnicodeDecodeError:
                    return (422,)
                if value not in LIVE_PROFILES:
                    return (422,)
                if self.quality_locked:
                    return (409,)
                if self.quality != value:
                    # Never serve a frame encoded for the previous profile
                    # while the board is reopening the camera.
                    self.jpeg = None
                    self.quality = value
                return 200, value.encode("ascii")
            if self.signer and self.used and op == "config":
                if self.signed is None:
                    return (202,)
                return (200, self.signed, "application/json") if self.signed else (503,)
            if self.signer and self.signed and self.active() and op in ("talk", "mute", "pcm"):
                if (not turn.isdecimal() or len(turn)>5 or not after.isdecimal() or len(after)>6
                        or self.jpeg is None or (op != "mute" and time.monotonic()-self.last_pull > 1)):
                    return (403,)
                if self.speaker is None and op == "talk":
                    if __package__:
                        from .lan_voice import Speaker
                        from .live import Audio
                    else:
                        from lan_voice import Speaker
                        from live import Audio
                    self.speaker = Speaker(Audio(volume=self.volume), self.active)
                try:
                    ok = self.speaker and self.speaker.command(op, int(turn), int(after), body)
                except ValueError:
                    return (422,)
                return (204,) if ok else (409,)
            if op != "frame":
                return (404,)
            self.last_pull = time.monotonic()
            self.used = True
            if self.jpeg is None or str(self.seq) == after or self.last_pull - self.produced > 1:
                return (204,)
            return 200, self.jpeg, "image/jpeg", self.seq, self.quality

    @property
    def speaking(self):
        speaker = self.speaker
        return bool(speaker is not None and getattr(speaker, "active", False))

    def take_alarm(self):
        with self.lock:
            if not self.alarm_requested:
                return False
            self.alarm_requested = False
            return True

    def take_volume(self):
        with self.lock:
            value, self.volume_requested = self.volume_requested, None
            return value

    def stop_speaker(self):
        with self.lock:
            speaker, self.speaker = self.speaker, None
        if speaker is not None:
            speaker.stop()

    def set_watching(self, watching):
        with self.lock:
            self.quality_locked = bool(watching)
            if watching and self.quality != "hd":
                self.jpeg = None
                self.quality = "hd"

    def publish(self, jpeg, quality="hd"):
        with self.lock:
            if (quality == self.quality and self.active() and jpeg
                    and len(jpeg) <= 2 * 1024 * 1024):
                self.seq += 1
                self.produced = time.monotonic()
                self.jpeg = jpeg

    def card(self):
        def plain(text):
            return {"tag": "plain_text", "content": text}
        return {
            "header": {"template": "blue", "title": plain("松果 CAM · 看现场")},
            "elements": [
                {"tag": "div", "text": plain("点「进入现场」直接查看，无需输入验证码。入口自申请起 120 秒有效。")},
                {"tag": "action", "actions": [
                    {"tag": "button", "type": "primary", "text": plain("进入现场"), "url": self.view_url}]},
                {"tag": "div", "text": plain("仅供受控私网查看实时画面。传输未加密，请勿转发。发送「结束查看」可随时关闭。")},
            ],
        }

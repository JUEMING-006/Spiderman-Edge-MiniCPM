"""Opt-in, short, plaintext demo for an isolated Wi-Fi and staged objects.

Monitor supplies only the latest JPEG and owns the hardware lease. The
one-use PIN and viewer binding limit accidental sharing, not LAN interception.
"""
from pathlib import Path
import json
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

    def __init__(self, signer=None, alarm=False, volume=45, speak=None, listen=False,
                 watching=False):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        if __package__:
            from .live import wifi_address
        else:
            from live import wifi_address

        page = Path(__file__).with_name("lan_demo.html").read_bytes()
        recording = Path(__file__).with_name("lan_recording.js").read_bytes()
        page = page.replace(b"<!--recording-->", b"<script>"+recording+b"</script>")
        scripts = "'self' 'unsafe-inline'"
        sdk = None
        self.signer = signer
        self.speaker = self.listener = self.signed = None
        self.audio_direction = None
        self.audio_turn = 0
        self.speak_enabled = bool(signer) and (bool(signer) if speak is None else bool(speak))
        self.listen_enabled = bool(signer) and bool(listen)
        self.alarm_enabled = bool(alarm)
        self.alarm_requested = False
        self.last_alarm = 0.0
        self.volume = volume if type(volume) is int and 20 <= volume <= 100 else 45
        self.volume_requested = None
        self.quality = "hd"
        self.quality_locked = watching
        self.recording = {
            "v": "record-v1",
            "available": False,
            "active": False,
            "state": "idle",
            "code": "idle",
            "warning": "",
            "durationMs": 0,
            "remainingMs": 0,
        }
        self.recording_request = None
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
        self._stop_lock = threading.Lock()
        self.audio_lock = threading.Lock()
        self._stopping_audio = []
        self._server_closed = False
        self.pin = f"{secrets.randbelow(1000000):06d}"
        self.path = "/show/" + secrets.token_urlsafe(18) + "/"
        self.tries = 0
        self.viewer = self.token = None
        self.used = False
        self._claim_paused = False
        self.jpeg = None
        self.seq = 0
        self.produced = self.last_pull = 0
        demo = self

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
            request_queue_size = 32

            def server_bind(self):
                from socketserver import TCPServer
                TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address

            def handle_error(self, *args):
                pass

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 2

            def log_message(self, *args):
                pass

            def send_error(self, code, *args):
                self.send_response_only(code)
                self.send_header("Content-Length", "0")
                self.end_headers()
                self.close_connection = True

            def reply(self, code, data=b"", mime="text/plain", seq=None, audio=None,
                      frame_quality=None):
                self.send_response_only(code)
                if code >= 400:
                    # A rejected request may still have an unread body. Closing
                    # prevents those bytes from becoming the next HTTP/1.1 request.
                    self.close_connection = True
                    self.send_header("Connection", "close")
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
                if audio is not None:
                    self.send_header("X-Audio", str(audio))
                self.send_header("X-Audio-Transport", "h5-audio-v2")
                self.send_header("X-Audio-Mode",
                                 "half-duplex" if demo.speak_enabled or demo.listen_enabled else "off")
                self.send_header("X-Full-Duplex", "0")
                self.send_header("X-Speak", "1" if demo.speak_enabled else "0")
                self.send_header("X-Listen", "1" if demo.listen_enabled else "0")
                if demo.viewer is None:
                    self.send_header(
                        "X-Remaining-Ms",
                        str(max(0, int((demo.deadline-time.monotonic())*1000))),
                    )
                else:
                    self.send_header("X-View-Mode", "heartbeat")
                self.send_header("X-Volume", str(demo.volume))
                if frame_quality:
                    self.send_header("X-Quality", frame_quality)
                self.send_header("X-Quality-Locked", "1" if demo.quality_locked else "0")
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
                            if op in ("volume", "record/start", "quality")
                            else size != "0")
                        or "Transfer-Encoding" in self.headers
                        or not self.path.startswith(demo.path)):
                    self.reply(403)
                    # A client can send headers and body in separate writes.
                    # Closing with unread bytes can reset TCP before the peer
                    # reads the 403. Never reuse the connection or wait on an
                    # unbounded/ambiguous body. This runs on the HTTP worker.
                    if (len(size) <= 4 and size.isascii() and size.isdecimal()
                            and 0 < int(size) <= 8236
                            and len(self.headers.get_all("Content-Length", [])) == 1
                            and "Transfer-Encoding" not in self.headers):
                        try:
                            self.connection.settimeout(0.05)
                            self.rfile.read1(int(size))
                        except OSError:
                            pass
                    return
                body = (self.rfile.read(int(size))
                        if op in ("pcm", "volume", "record/start", "quality") else b"")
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
        if self.closed.is_set():
            return False
        # 120 seconds bounds only an unclaimed invitation. Once the bound
        # viewer is receiving frames there is no wall-clock cutoff: closing the
        # page, losing the heartbeat or revoking permission ends the session.
        if self.viewer is None:
            return now < self.deadline
        return now - self.last_pull < 4

    def active(self):
        return self.used and self.available()

    def unclaimed(self, *, pause=False):
        """Serialize the local voice reservation with the first web claim."""
        with self.lock:
            if self.viewer is not None or self.used or self.closed.is_set():
                return False
            if pause:
                self._claim_paused = True
            return True

    def resume_claim(self):
        with self.lock:
            self._claim_paused = False  # Keep the original PIN and deadline.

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

    def request_stop(self):
        """Make the session unavailable without waiting for hardware teardown."""
        with self.lock:
            self.closed.set()
            self.jpeg = self.pin = self.token = None
            self.alarm_requested = False
            self.volume_requested = None
            self.recording_request = None
            speaker, self.speaker = self.speaker, None
            listener, self.listener = self.listener, None
            self.audio_direction = None
            if speaker is not None:
                self._stopping_audio.append(speaker)
            if listener is not None:
                self._stopping_audio.append(listener)
        return True

    def finish_stop(self):
        """Stop retained audio workers and close an unstarted server socket."""
        with self._stop_lock:
            with self.lock:
                pending = tuple(self._stopping_audio)
                self._stopping_audio.clear()
            failed = []
            for worker in pending:
                try:
                    if worker.stop() is False:
                        failed.append(worker)
                except Exception:
                    failed.append(worker)
            if failed:
                with self.lock:
                    self._stopping_audio[:0] = failed
            ok = not failed
            if self.thread.ident is None and not self._server_closed:
                try:
                    self.server.server_close()
                    self._server_closed = True
                except Exception:
                    ok = False
            return ok

    def stop(self):
        """Compatibility entry point: request shutdown and finish synchronously."""
        requested = self.request_stop()
        return bool(requested and self.finish_stop())

    def _request_audio(self, op, peer, key, after, turn, body):
        """Serialize direction changes without holding the page lock in stop()."""
        with self.audio_lock:
            old_speaker = old_listener = None
            requested = 0
            with self.lock:
                if not self.available() or not key or not key.isascii():
                    return (403,)
                if (self.viewer is None or peer != self.viewer
                        or not secrets.compare_digest(key, self.token)):
                    return (403,)
                if op != "stop":
                    if not (self.signer and self.signed and self.active()):
                        return (404,)
                    if (not turn.isdecimal() or len(turn) > 5
                            or not after.isdecimal() or len(after) > 6
                            or self.jpeg is None
                            or (op != "mute"
                                and time.monotonic() - self.last_pull > 1)
                            or (op in ("talk", "listen")
                                and (self.recording.get("active")
                                     or self.recording_request is not None))):
                        return (403,)
                    if op == "talk" and not self.speak_enabled:
                        return (403,)
                    if op == "listen" and not self.listen_enabled:
                        return (403,)
                    requested = int(turn)
                    if op in ("talk", "listen"):
                        if requested <= self.audio_turn:
                            return (409,)
                        old_speaker, self.speaker = self.speaker, None
                        old_listener, self.listener = self.listener, None
                        self.audio_direction = None
                    else:
                        if requested < self.audio_turn:
                            return (409,)
                        self.audio_turn = requested
                        old_speaker, self.speaker = self.speaker, None
                        old_listener, self.listener = self.listener, None
                        self.audio_direction = None
            if op == "stop":
                self.stop()
                return (204,)
            # A blocked driver may take up to one second to join. Video
            # publication and frame requests must remain usable meanwhile.
            if old_speaker:
                old_speaker.stop()
            if old_listener:
                old_listener.stop()
            if op == "mute":
                return (204,)
            with self.lock:
                if not (self.signer and self.signed and self.active()
                        and self.jpeg is not None):
                    return (403,)
                if (self.recording.get("active")
                        or self.recording_request is not None):
                    return (409,)
                if requested <= self.audio_turn:
                    return (409,)
                self.audio_turn = requested
                try:
                    if __package__:
                        from .lan_voice import Listener, Speaker
                        from .live import Audio
                    else:
                        from lan_voice import Listener, Speaker
                        from live import Audio
                    if op == "talk":
                        self.speaker = Speaker(Audio(volume=self.volume), self.active)
                        ok = self.speaker.command("talk", requested, 0, b"")
                        self.audio_direction = "phone" if ok else None
                    else:
                        self.listener = Listener(Audio(volume=self.volume), self.active)
                        ok = self.listener.start(requested)
                        self.audio_direction = "site" if ok else None
                except Exception:
                    return (409,)
                return (204,) if ok else (409,)

    def request(self, op, peer, key, after, turn="", body=b""):
        if op in ("stop", "talk", "listen", "mute"):
            return self._request_audio(op, peer, key, after, turn, body)
        with self.lock:
            if not self.available() or not key or not key.isascii():
                return (403,)
            if op == "claim" and self.viewer is None:
                if self._claim_paused:
                    return (409,)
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
            if (op == "alarm" and self.alarm_enabled and self.used and self.active()
                    and not self.recording.get("active")
                    and self.recording_request is None):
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
                if self.quality_locked or self.recording.get("active") or self.recording_request:
                    return (409,)
                if self.quality != value:
                    self.jpeg = None
                    self.quality = value
                return 200, value.encode("ascii")
            if op == "record/status":
                self.last_pull = time.monotonic()
                return (200, json.dumps(self.recording, ensure_ascii=True,
                                        separators=(",", ":")).encode("ascii"),
                        "application/json")
            if self.used and op == "record/start":
                self.last_pull = time.monotonic()
                if (self.recording_request is not None
                        or self.recording.get("active")
                        or not self.recording.get("available")
                        or self.audio_direction is not None):
                    return (409,)
                try:
                    duration = int(body.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    return (422,)
                if duration not in (15, 30, 60):
                    return (422,)
                self.recording_request = {"action": "start", "duration_ms": duration * 1000}
                return (202,)
            if self.used and op in ("record/stop", "record/cancel"):
                self.last_pull = time.monotonic()
                if self.recording_request is not None or not self.recording.get("active"):
                    return (409,)
                self.recording_request = {
                    "action": "stop" if op == "record/stop" else "cancel"
                }
                return (202,)
            if self.signer and self.used and op == "config":
                if self.signed is None:
                    return (202,)
                return (200, self.signed, "application/json") if self.signed else (503,)
            if self.signer and self.signed and self.active() and op in ("pcm", "ear"):
                if (not turn.isdecimal() or len(turn)>5 or not after.isdecimal() or len(after)>6
                        or self.jpeg is None or time.monotonic()-self.last_pull > 1
                        or self.recording.get("active")
                        or self.recording_request is not None):
                    return (403,)
                if op == "pcm":
                    if (self.audio_direction != "phone" or int(turn) != self.audio_turn
                            or self.speaker is None):
                        return (409,)
                    try:
                        ok = self.speaker.command("pcm", int(turn), int(after), body)
                    except ValueError:
                        return (422,)
                    return (204,) if ok else (409,)
                if (self.audio_direction != "site" or int(turn) != self.audio_turn
                        or self.listener is None):
                    return (409,)
                # Never hold the shared demo lock while waiting for audio.
                # The page polls every few tens of milliseconds instead.
                result = self.listener.read(int(after), timeout=0)
                if result is None:
                    return (409,) if self.listener.failed else (204,)
                seq, chunk = result
                return 200, chunk, "application/octet-stream", None, seq
            if op != "frame":
                return (404,)
            self.last_pull = time.monotonic()
            self.used = True
            if self.jpeg is None or str(self.seq) == after or self.last_pull - self.produced > 1:
                return (204,)
            # Keep the label and frame together even if the next switch races
            # the HTTP handler writing this response.
            return 200, self.jpeg, "image/jpeg", self.seq, None, self.quality

    @property
    def speaking(self):
        speaker = self.speaker
        return bool(speaker is not None and getattr(speaker, "active", False))

    @property
    def listening(self):
        listener = self.listener
        return bool(listener is not None and getattr(listener, "active", False))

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

    def set_watching(self, watching):
        with self.lock:
            self.quality_locked = watching
            if watching and self.quality != "hd":
                self.jpeg = None
                self.quality = "hd"

    def set_recording(self, status):
        """Publish a bounded, sanitized recording state to the claimed page."""
        if not isinstance(status, dict):
            return
        value = {
            "v": "record-v1",
            "available": status.get("available") is True,
            "active": status.get("active") is True,
            "state": status.get("state") if isinstance(status.get("state"), str) else "idle",
            "code": status.get("code") if isinstance(status.get("code"), str) else "idle",
            "warning": status.get("warning") if isinstance(status.get("warning"), str) else "",
            "durationMs": (status.get("durationMs")
                           if type(status.get("durationMs")) is int
                           and 0 <= status.get("durationMs") <= 60000 else 0),
            "remainingMs": (status.get("remainingMs")
                            if type(status.get("remainingMs")) is int
                            and 0 <= status.get("remainingMs") <= 60000 else 0),
            "message": (status.get("message")[:160]
                        if isinstance(status.get("message"), str) else ""),
        }
        with self.lock:
            self.recording = value

    def take_recording_request(self):
        with self.lock:
            request, self.recording_request = self.recording_request, None
            return request

    def stop_speaker(self):
        with self.lock:
            speaker, self.speaker = self.speaker, None
        if speaker is not None:
            speaker.stop()

    def stop_audio(self):
        """Release both live-audio directions before exclusive recording."""
        with self.lock:
            speaker, self.speaker = self.speaker, None
            listener, self.listener = self.listener, None
            self.audio_direction = None
        if speaker is not None:
            speaker.stop()
        if listener is not None:
            listener.stop()

    def publish(self, jpeg, quality="hd"):
        with self.lock:
            # A capture already in flight when the viewer switches is stale.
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
                {"tag": "div", "text": plain(
                    "点「进入现场」直接查看，无需输入验证码。入口自申请起 120 秒内有效；进入后持续查看，离开页面或断网约 4 秒结束。")},
                {"tag": "action", "actions": [
                    {"tag": "button", "type": "primary", "text": plain("进入现场"), "url": self.view_url}]},
                {"tag": "div", "text": plain("仅供受控私网查看实时画面。传输未加密，请勿转发。发送「结束查看」可随时关闭。")},
            ],
        }

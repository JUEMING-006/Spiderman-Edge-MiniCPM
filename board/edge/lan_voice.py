"""Feishu H5 audio authorization and a bounded half-duplex PCM transport."""
from collections import deque
from hashlib import sha1
import json
import secrets
import struct
import threading
import time

MAX_TALK_SECONDS = 62
AUDIO_TRANSPORT = "h5-audio-v2"
AUDIO_MODES = ("off", "half-duplex", "full-duplex")


def ticket(config):
    import requests
    base = "https://open.feishu.cn/open-apis/"
    def post(path, **kw):
        with requests.post(base+path, timeout=(3, 5), allow_redirects=False, **kw) as result:
            if result.status_code != 200:
                raise ValueError("authorization failed")
            data = result.json()
            if data["code"] != 0:
                raise ValueError("authorization failed")
            return data
    access = post("auth/v3/tenant_access_token/internal",
                  json={"app_id": config["app_id"], "app_secret": config["secret"]})
    result = post("jssdk/ticket/get", json={},
                  headers={"Authorization": "Bearer " + access["tenant_access_token"]})
    return result["data"]["ticket"]


class H5Signer:
    def __init__(self, config, fetch=ticket):
        self.config, self.fetch = config, fetch
        self.value, self.until = None, 0
        self.lock = threading.Lock()

    def sign(self, url):
        with self.lock:
            if time.monotonic() >= self.until:
                self.value = self.fetch(self.config)
                if not self.value:
                    raise ValueError("ticket missing")
                self.until = time.monotonic() + 1800
            now, nonce = time.time_ns() // 1000000, secrets.token_urlsafe(16)
            raw = f"jsapi_ticket={self.value}&noncestr={nonce}&timestamp={now}&url={url}"
            return json.dumps(dict(appId=self.config["app_id"], timestamp=now, nonceStr=nonce,
                                   signature=sha1(raw.encode()).hexdigest())).encode()


def pcm(data):
    # Android H5 RecorderManager emits WAV chunks. A stream can start with
    # a RIFF header or samples directly. Never send the header to the DAC.
    if data.startswith(b"RIFF"):
        if len(data) < 12 or data[8:12] != b"WAVE":
            raise ValueError("unsupported audio")
        offset, fmt = 12, None
        while offset + 8 <= len(data):
            chunk, size = data[offset:offset + 4], struct.unpack_from("<I", data, offset + 4)[0]
            start = offset + 8
            if chunk == b"fmt ":
                if size < 16 or start + 16 > len(data):
                    raise ValueError("unsupported audio")
                fmt = struct.unpack_from("<HHIIHH", data, start)
            elif chunk == b"data":
                if fmt is None or start > len(data):
                    raise ValueError("unsupported audio")
                end = len(data) if size in (0, 0xFFFFFFFF) else min(len(data), start + size)
                data = data[start:end]
                break
            offset = start + size + (size & 1)
        else:
            raise ValueError("unsupported audio")
        if fmt != (1, 1, 16000, 32000, 2, 16):
            raise ValueError("unsupported audio")
    if not data or len(data) % 2 or len(data) > 8192:
        raise ValueError("invalid frame")
    return data


class Speaker:
    START_GRACE = 20.0
    FRAME_GAP = 1.5
    MAX_BUFFERED_BYTES = 96000  # about three seconds of 16 kHz mono S16

    def __init__(self, audio, allowed):
        self.audio, self.allowed = audio, allowed
        self.condition = threading.Condition()
        self.frames = deque(maxlen=64)
        self.buffered = 0
        self.turn = self.sequence = 0
        self.active = self.closed = self.failed = False
        self.started = self.latest = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _clear_frames(self):
        self.frames.clear()
        self.buffered = 0

    def command(self, op, turn, seq, data):
        with self.condition:
            if self.closed or self.failed or not self.allowed() or turn < 1:
                return False
            now = time.monotonic()
            if op == "mute" and turn >= self.turn:
                self.turn = turn
                self.active = False
                self._clear_frames()
            elif op == "talk" and turn > self.turn:
                self.turn, self.sequence = turn, 0
                self.started = self.latest = now
                self._clear_frames()
                self.active = True
            elif (op == "pcm" and self.active and turn == self.turn and self.sequence < seq
                  and now-self.latest < (self.FRAME_GAP if self.sequence else self.START_GRACE)
                  and now-self.started < MAX_TALK_SECONDS):
                chunk = pcm(data)
                self.latest, self.sequence = now, seq
                if len(self.frames) == self.frames.maxlen:
                    _, dropped = self.frames.popleft()
                    self.buffered -= len(dropped)
                self.frames.append((now, chunk))
                self.buffered += len(chunk)
                while self.buffered > self.MAX_BUFFERED_BYTES and self.frames:
                    _, dropped = self.frames.popleft()
                    self.buffered -= len(dropped)
            else:
                return False
            self.condition.notify_all()
            return True

    def _run(self):
        playing = None
        try:
            while True:
                with self.condition:
                    now = time.monotonic()
                    if self.closed or not self.allowed():
                        break
                    if (now-self.latest > (self.FRAME_GAP if self.sequence else self.START_GRACE)
                            or now-self.started >= MAX_TALK_SECONDS):
                        self.active = False
                        self._clear_frames()
                    if playing and (not self.active or self.turn != playing):
                        self.audio.stop()
                        playing = None
                    if not self.frames:
                        self.condition.wait(.05)
                        continue
                    stamp, chunk = self.frames.popleft()
                    self.buffered -= len(chunk)
                    if not self.active or now-stamp >= 1.5:
                        continue
                    new_turn = playing != self.turn
                    playing = self.turn
                if new_turn:
                    prebuffer = getattr(self.audio, "prebuffer", None)
                    if callable(prebuffer):
                        prebuffer()
                self.audio.write(chunk)
        except Exception:
            with self.condition:
                self.failed = True
        finally:
            self.closed = True
            with self.condition:
                self._clear_frames()
            self.audio.stop()

    def stop(self):
        with self.condition:
            self.closed = True
            self.active = False
            self._clear_frames()
            self.condition.notify_all()
        self.thread.join(timeout=1)


class Listener:
    """One bounded board-to-phone stream.

    The listener owns the board microphone only while a site direction is
    active. The board aggregates 60 ms recorder blocks into 240 ms frames so
    a normal Wi-Fi round trip cannot overtake every single block. A small
    ordered queue absorbs short network jitter; a slow viewer drops the
    oldest frames and stays close to live instead of building a backlog.
    Full-duplex is deliberately not implemented here: it requires independent
    playback and capture resources plus board-side echo cancellation.
    """

    FRAME_MS = 240
    FRAME_BYTES = 16000 * 2 * FRAME_MS // 1000
    MAX_QUEUED = 4
    MAX_AGE = 0.8

    def __init__(self, audio, allowed):
        self.audio, self.allowed = audio, allowed
        self.condition = threading.Condition()
        self.turn = 0
        self.sequence = 0
        self.frames = deque(maxlen=self.MAX_QUEUED)
        self.active = self.closed = self.failed = False
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self, turn):
        with self.condition:
            if self.closed or not self.allowed() or turn < 1:
                return False
            self.turn = turn
            self.active = True
            self.thread.start()
            return True

    def _run(self):
        buffer = bytearray()
        try:
            while True:
                with self.condition:
                    if self.closed or not self.active or not self.allowed():
                        break
                chunk = self.audio.read()
                if (not isinstance(chunk, bytes) or not chunk or len(chunk) > 8192
                        or len(chunk) % 2):
                    raise ValueError("invalid microphone frame")
                buffer.extend(chunk)
                while len(buffer) >= self.FRAME_BYTES:
                    frame = bytes(buffer[:self.FRAME_BYTES])
                    del buffer[:self.FRAME_BYTES]
                    with self.condition:
                        if self.closed or not self.active or not self.allowed():
                            break
                        self.sequence += 1
                        self.frames.append((self.sequence, frame, time.monotonic()))
                        self.condition.notify_all()
        except Exception:
            with self.condition:
                self.failed = True
        finally:
            with self.condition:
                self.closed = True
                self.active = False
                self.condition.notify_all()
            self.audio.stop()

    def read(self, after, timeout=0.03):
        deadline = time.monotonic() + timeout
        with self.condition:
            while not self.closed and self.allowed():
                now = time.monotonic()
                while self.frames and (self.frames[0][0] <= after
                                       or now - self.frames[0][2] >= self.MAX_AGE):
                    self.frames.popleft()
                if self.frames:
                    return self.frames.popleft()[:2]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(min(remaining, 0.02))
            return None

    def stop(self):
        with self.condition:
            self.active = False
            self.closed = True
            self.frames.clear()
            self.condition.notify_all()
        self.audio.stop()
        if self.thread.ident is not None:
            self.thread.join(timeout=1)

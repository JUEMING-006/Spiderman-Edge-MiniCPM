"""Feishu H5 recording authorization and a bounded, speaker-only PCM sink."""
from collections import deque
from hashlib import sha1
import json
import secrets
import struct
import threading
import time

MAX_TALK_SECONDS = 62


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
        if (len(data) < 44 or data[8:16] != b"WAVEfmt " or data[36:40] != b"data"
                or struct.unpack_from("<IHHIIHH", data, 16) != (16, 1, 1, 16000, 32000, 2, 16)):
            raise ValueError("unsupported audio")
        data = data[44:]
    if not data or len(data) % 2 or len(data) > 8192:
        raise ValueError("invalid frame")
    return data


class Speaker:
    def __init__(self, audio, allowed):
        self.audio, self.allowed = audio, allowed
        self.condition = threading.Condition()
        self.frames = deque(maxlen=64)
        self.turn = self.sequence = 0
        self.active = self.closed = self.failed = False
        self.started = self.latest = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def command(self, op, turn, seq, data):
        with self.condition:
            if self.closed or self.failed or not self.allowed() or turn < 1:
                return False
            now = time.monotonic()
            if op == "mute" and turn >= self.turn:
                self.turn = turn
                self.active = False
                self.frames.clear()
            elif op == "talk" and turn > self.turn:
                self.turn, self.sequence = turn, 0
                self.started = self.latest = now
                self.frames.clear()
                self.active = True
            elif (op == "pcm" and self.active and turn == self.turn and self.sequence < seq
                  and now-self.latest < 1.5 and now-self.started < MAX_TALK_SECONDS):
                chunk = pcm(data)
                self.latest, self.sequence = now, seq
                self.frames.append((now, chunk))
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
                    if (now-self.latest > (0.5 if self.sequence else 1.5)
                            or now-self.started >= MAX_TALK_SECONDS):
                        self.active = False
                        self.frames.clear()
                    if playing and (not self.active or self.turn != playing):
                        self.audio.stop()
                        playing = None
                    if not self.frames:
                        self.condition.wait(.05)
                        continue
                    stamp, chunk = self.frames.popleft()
                    if not self.active or now-stamp >= .3:
                        continue
                    playing = self.turn
                self.audio.write(chunk)
        except Exception:
            self.failed = True
        finally:
            self.closed = True
            self.frames.clear()
            self.audio.stop()

    def stop(self):
        with self.condition:
            self.closed = True
            self.active = False
            self.frames.clear()
            self.condition.notify_all()
        self.thread.join(timeout=1)

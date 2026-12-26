"""One short-lived Android viewer on the board's private Wi-Fi interface.

Purpose and capability flags are chosen by the board, never by the phone.
Video sessions keep the legacy EDGE1 ticket for 0.3.1 clients; pure voice
sessions use EDGE2 so an old client cannot downgrade them into video.
"""
import asyncio
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
import socket
import ssl
import struct
import subprocess
from tempfile import TemporaryDirectory
import threading
import time

from spiderman.app.intercom import Grant, Intercom


# First frame after a verified client connects.  After the first frame the
# normal two-second picture-freshness rule applies.
FIRST_FRAME_LIMIT = 12.0
# Android requests the next frame after rendering or sends an audio heartbeat.
# Fresh camera frames alone cannot tell us that the phone is still connected.
HEARTBEAT_TIMEOUT = 5.0
PURPOSES = ("video", "speak", "talk")


def wifi_address():
    import fcntl
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", b"wlan0"))
    address = IPv4Address(raw[20:24])
    if not any(address in IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("private Wi-Fi required")
    return str(address)


def identity():
    # The bound chat carries the one-time token and exact leaf certificate pin.
    with TemporaryDirectory() as folder:
        key, cert = Path(folder) / "key", Path(folder) / "cert"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-days", "1", "-subj", "/CN=EdgeWatch",
                        "-keyout", str(key), "-out", str(cert)],
                       capture_output=True, timeout=5, check=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        pin = sha256(ssl.PEM_cert_to_DER_cert(cert.read_text("ascii"))).hexdigest()
        return context, pin


class Audio:
    """Shared board audio. The caller owns the busy marker, not this class."""
    DEFAULT_VOLUME = 45
    # Live listening has no software denoise, so keep a higher input gain.
    # The recording backend uses its own lower gain plus FFmpeg filters.
    MIC_INPUT_VOLUME = 85

    def __init__(self, volume_path=None, volume=None):
        self.player = self.recorder = None
        self.previous = None
        self.mic_previous = None
        self.mic_changed = False
        self.lock = threading.RLock()
        self.volume_path = Path(volume_path) if volume_path is not None else None
        self.volume = self._initial_volume(volume)

    def _initial_volume(self, override=None):
        value = override
        if value is None and self.volume_path is not None:
            try:
                value = int(self.volume_path.read_text("ascii").strip())
            except (OSError, ValueError):
                value = None
        if type(value) is not int or not 20 <= value <= 100:
            value = self.DEFAULT_VOLUME
        return value

    def volume_level(self):
        return self.volume

    def set_volume(self, value):
        if type(value) is not int or not 20 <= value <= 100:
            raise ValueError("invalid volume")
        with self.lock:
            self.volume = value
            if self.player is not None:
                try:
                    self.player.volume(value)
                except Exception:
                    pass
        if self.volume_path is not None:
            try:
                self.volume_path.write_text(str(value), encoding="ascii")
            except OSError:
                pass
        return value

    def write(self, pcm):
        with self.lock:
            self._ensure_player()
            self._write_buffered(self.player, pcm)

    def prebuffer(self, silence=bytes(4096)):
        """Fill the official non-blocking Player before live speech starts.

        The MaixPy StreamPlayer example writes 4096 bytes of silence first so
        the 300 ms hardware ring has a cushion when the first network frame
        arrives. Without it the first 64 ms chunk starts playing immediately
        and every later HTTP jitter becomes an audible underrun.
        """
        with self.lock:
            self._ensure_player()
            self._write_buffered(self.player, bytes(silence))

    def _ensure_player(self):
        if self.player is not None:
            return
        from maix import app, audio
        old = int(app.get_sys_config_kv("audio", "output_volume", "-1"))
        if not 0 <= old <= 100:
            raise ValueError("invalid volume")
        self.player = audio.Player(sample_rate=16000, format=audio.Format.FMT_S16_LE,
                                   channel=1, block=False)
        self.previous = old
        if not 0 < self.player.volume(self.volume) <= self.volume:
            raise ValueError("speaker unavailable")

    @staticmethod
    def _write_buffered(player, pcm):
        try:
            frame_size = max(1, int(player.frame_size()))
            period_frames = int(player.period_size())
            capacity_frames = int(player.period_count()) * period_frames
            remaining = player.get_remaining_frames
        except Exception:
            if int(player.play(pcm)) != 0:
                raise OSError("playback failed")
            return
        if period_frames <= 0 or capacity_frames <= 0:
            if int(player.play(pcm)) != 0:
                raise OSError("playback failed")
            return
        capacity_bytes = capacity_frames * frame_size
        step = max(frame_size, min(period_frames * frame_size, capacity_bytes, len(pcm) or 1))
        for offset in range(0, len(pcm), step):
            part = pcm[offset:offset + step]
            frames = max(1, (len(part) + frame_size - 1) // frame_size)
            deadline = time.monotonic() + 10.0
            while int(remaining()) < frames:
                if time.monotonic() >= deadline:
                    raise OSError("playback buffer timeout")
                time.sleep(0.005)
            if int(player.play(part)) != 0:
                raise OSError("playback failed")

    def drain(self, keep=None, timeout=5.0):
        """Wait until the hardware buffer has played all queued frames."""
        with self.lock:
            player = self.player
        if player is None:
            return True
        try:
            total = int(player.period_count()) * int(player.period_size())
            remaining = player.get_remaining_frames
        except Exception:
            return True
        if total <= 0:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if keep is not None:
                try:
                    if not keep():
                        return False
                except Exception:
                    return False
            try:
                if int(remaining()) >= total:
                    return True
            except Exception:
                return False
            time.sleep(0.01)
        return False

    def read(self):
        with self.lock:
            if self.recorder is None:
                from maix import audio
                self.recorder = audio.Recorder(sample_rate=16000, format=audio.Format.FMT_S16_LE, channel=1)
                volume = getattr(self.recorder, "volume", None)
                if callable(volume):
                    try:
                        previous = volume()
                        if type(previous) is not int or not 0 <= previous <= 100:
                            raise ValueError("invalid microphone volume")
                        self.mic_previous = previous
                        volume(self.MIC_INPUT_VOLUME)
                        self.mic_changed = True
                    except Exception:
                        self.mic_previous = None
                        self.mic_changed = False
            return bytes(self.recorder.record(60))

    def stop(self):
        with self.lock:
            recorder, self.recorder = self.recorder, None
            if recorder is not None and self.mic_changed and self.mic_previous is not None:
                try:
                    recorder.volume(self.mic_previous)
                except Exception:
                    pass
            self.mic_previous = None
            self.mic_changed = False
            player, self.player = self.player, None
            if player is not None:
                try:
                    player.reset(False)
                finally:
                    player.volume(self.previous)


async def packet(reader):
    size = int.from_bytes(await reader.readexactly(4), "big")
    if not 1 <= size <= 3205:
        raise ValueError("bad packet")
    return await reader.readexactly(size)


async def send(writer, data):
    writer.write(len(data).to_bytes(4, "big") + data)
    await asyncio.wait_for(writer.drain(), .5)


class Live:
    def __init__(self, notify, audio=None, *, speaker=False, purpose="video", flags=None):
        if purpose not in PURPOSES:
            raise ValueError("unknown session purpose")
        if flags is None:
            flags = "VPS" if purpose == "video" and speaker else "V"
        if purpose == "video" and (not flags.startswith("V") or any(c not in "VPS" for c in flags)
                                   or len(set(flags)) != len(flags)):
            raise ValueError("video session requires a V flag")
        if purpose == "speak" and flags != "P":
            raise ValueError("speaker-only session")
        if purpose == "talk" and flags != "PS":
            raise ValueError("two-way talk session")
        self.notify = notify
        self.speaker = speaker
        self.purpose = purpose
        self.flags = flags
        self.video_allowed = purpose == "video" and "V" in flags
        self.phone_allowed = "P" in flags and purpose in ("video", "speak", "talk")
        self.site_allowed = "S" in flags and purpose in ("video", "talk")
        self.grant = Grant()
        self.audio = audio or Audio()
        self.talk = Intercom(self.grant, self.audio)
        self.closed = threading.Event()
        self.latest = None
        self.pressed = False
        self.started = time.monotonic()
        self.claimed_at = None
        self.last_rx = None
        self.first_frame_at = None
        self.frames_sent = 0
        self.ended_at = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def stop(self):
        if self.ended_at is None:
            self.ended_at = time.monotonic()
        self.closed.set()
        self.grant.revoke()
        self.latest = None
        self.pressed = False

    def publish(self, jpeg):
        if self.video_allowed and not self.closed.is_set():
            self.latest = time.monotonic(), jpeg

    def update_flags(self, flags):
        """Board-side permission revocation for a running video session."""
        if self.purpose != "video":
            raise ValueError("only video sessions can change direction flags")
        if not flags.startswith("V") or any(c not in "VPS" for c in flags) or len(set(flags)) != len(flags):
            raise ValueError("invalid video flags")
        self.flags = flags
        self.phone_allowed = "P" in flags
        self.site_allowed = "S" in flags

    def valid(self):
        now = self.grant.clock()
        if self.closed.is_set() or now >= self.grant.deadline:
            return False
        if not self.video_allowed:
            # Pure voice is kept alive by heartbeats, not by fake video frames.
            return True
        if not self.grant.used:
            return True
        if self.first_frame_at is None:
            claimed = self.claimed_at if self.claimed_at is not None else self.started
            if now - claimed >= FIRST_FRAME_LIMIT:
                return False
        elif now - max(self.first_frame_at, self.last_rx or 0) >= HEARTBEAT_TIMEOUT:
            return False
        frame = self.latest
        return now - frame[0] < 2 if frame is not None else self.first_frame_at is None

    def ticket(self, address, port, pin):
        deadline = time.time_ns() // 1_000_000 + 120_000
        return (f"EDGE2|{address}|{port}|{pin}|{self.grant.token}|"
                f"{self.purpose}|{self.flags}|{deadline}")

    def hello(self, data):
        if data.startswith(b"EDGE1 "):
            # Legacy hello is only for video sessions; never for pure audio.
            if self.purpose != "video":
                raise ValueError("legacy hello cannot open audio")
            return data[6:].decode("ascii")
        if data.startswith(b"EDGE2 "):
            try:
                purpose, token = data[6:].decode("ascii").split(" ")
            except (UnicodeDecodeError, ValueError):
                raise ValueError("bad EDGE2 hello") from None
            if purpose != self.purpose:
                raise PermissionError("session purpose mismatch")
            return token
        raise ValueError("unknown hello")

    def run(self):
        try:
            asyncio.run(self.serve(wifi_address()))
        except Exception:
            self.notify("现场连接未启动，请检查局域网和证书组件。")
        finally:
            self.stop()

    async def serve(self, address):
        context, pin = identity()
        server = await asyncio.start_server(self.accept, address, 0, ssl=context,
                                            ssl_handshake_timeout=3, limit=4096, backlog=3)
        async with server:
            port = server.sockets[0].getsockname()[1]
            if self.valid():
                self.notify(self.ticket(address, port, pin))
            while self.valid():
                await asyncio.sleep(.05)
            self.stop()

    async def accept(self, reader, writer):
        claimed = False
        try:
            hello = await asyncio.wait_for(packet(reader), 3)
            if not self.valid():
                return
            token = self.hello(hello)
            self.grant.claim(token)
            claimed = True
            now = self.grant.clock()
            self.claimed_at = self.last_rx = now
            await self.stream(reader, writer)
        except (OSError, ValueError, PermissionError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            if claimed:
                self.stop()
                try:
                    self.audio.stop()
                finally:
                    writer.close()
            else:
                writer.close()

    async def stream(self, reader, writer):
        reading = asyncio.create_task(packet(reader))
        last, held, waiting = None, self.pressed, False
        if self.last_rx is None:
            self.last_rx = self.grant.clock()
        try:
            while self.valid() and self.grant.active():
                before = self.talk.direction
                self.talk.tick()
                if before and not self.talk.direction:
                    self.audio.stop()
                    await send(writer, b"I")
                if ((self.talk.direction == "phone" and not self.phone_allowed)
                        or (self.talk.direction == "site" and not self.site_allowed)):
                    self.talk.stop()
                    self.audio.stop()
                    await send(writer, b"I")
                if reading.done():
                    data = reading.result()
                    reading = asyncio.create_task(packet(reader))
                    now = self.grant.clock()
                    self.last_rx = now
                    if data == b"E":
                        break
                    if data == b"N":
                        if self.video_allowed:
                            waiting = True
                        else:
                            # Pure audio heartbeat: no frame is requested or sent.
                            await send(writer, b"K")
                    elif data == b"T":
                        turn = self.talk.start("phone") if self.phone_allowed else None
                        await send(writer, b"A" + turn.to_bytes(4, "big") if turn else b"B")
                    elif data == b"X":
                        if self.talk.direction == "phone":
                            self.talk.stop()
                            await send(writer, b"I")
                    elif data[:1] == b"P" and len(data) > 5:
                        if self.phone_allowed:
                            self.talk.feed(int.from_bytes(data[1:5], "big"), "phone", data[5:])
                    else:
                        break
                if self.site_allowed and self.pressed and not held and self.talk.start("site"):
                    await send(writer, b"H")
                held = self.pressed if self.site_allowed else False
                if self.site_allowed and self.talk.direction == "site":
                    if held:
                        pcm = self.audio.read()
                        if self.pressed and self.talk.feed(self.talk.turn, "site", pcm):
                            await send(writer, b"S" + pcm)
                    else:
                        self.talk.stop()
                        self.audio.stop()
                        await send(writer, b"I")
                if self.video_allowed:
                    frame = self.latest
                    if waiting and frame and frame[0] != last and self.valid():
                        await send(writer, b"V" + frame[1])
                        if self.first_frame_at is None:
                            self.first_frame_at = self.grant.clock()
                        self.frames_sent += 1
                        last, waiting = frame[0], False
                if not self.video_allowed and self.last_rx is not None:
                    if self.grant.clock() - self.last_rx > HEARTBEAT_TIMEOUT:
                        break
                await asyncio.wait({reading}, timeout=.01)
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)

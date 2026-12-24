"""Bound, at-most-once voice messages. Only the service's serial worker runs receive."""
from hashlib import sha256
from io import BytesIO
import sys
import wave

from .controller import now_ms
from ..notifications.feishu_input import private_audio

RATE = 16000
LIMIT = 10 * RATE * 2


class VoiceFormatError(ValueError):
    """Only fixed local reason codes and integer timing information."""


def _opus(data):
    import av

    # Only an in-memory Ogg/Opus stream. Never allow playlist/URL probing.
    end = data.rfind(b"OggS")
    if end < 0 or end+27 > len(data):
        raise VoiceFormatError("short_header")
    size = data[end+26]
    if end+27+size+sum(data[end+27:end+27+size]) != len(data):
        raise VoiceFormatError("short_page")
    if not data[end+5] & 4:
        raise VoiceFormatError("no_eos")
    pcm = bytearray()
    with av.open(BytesIO(data), format="ogg") as container:
        if len(container.streams) != 1 or container.streams[0].codec_context.name not in ("opus", "libopus"):
            raise VoiceFormatError("not_opus")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        for frame in container.decode(audio=0):
            if frame.is_corrupt:
                raise VoiceFormatError("corrupt_frame")
            for chunk in resampler.resample(frame):
                pcm.extend(bytes(chunk.planes[0])[:chunk.samples*2])
            if len(pcm) > LIMIT:
                raise VoiceFormatError("too_long")
        for chunk in resampler.resample(None):
            pcm.extend(bytes(chunk.planes[0])[:chunk.samples*2])
    return bytes(pcm)


def decode_voice(data, duration):
    if type(duration) is not int or not 0 < duration <= 10000:
        raise ValueError("invalid duration")
    if not isinstance(data, bytes) or not 0 < len(data) <= 1048576:
        raise ValueError("invalid voice resource")
    if data.startswith(b"RIFF"):
        with wave.open(BytesIO(data)) as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, RATE):
                raise ValueError("expected mono PCM16 at 16 kHz")
            pcm = wav.readframes(RATE*10+1)
            if len(pcm) != wav.getnframes()*2:
                raise ValueError("truncated voice")
    elif data.startswith(b"OggS"):
        pcm = _opus(data)
    else:
        raise ValueError("unsupported voice container")
    # Feishu can report whole seconds for a recording with a fractional tail.
    # Keep sample precision for the upper bound and never pad or trim audio.
    delta = len(pcm) - duration * 32
    whole_second = data.startswith(b"OggS") and duration % 1000 == 0 and 0 <= delta < RATE * 2
    if not 0 < len(pcm) <= LIMIT or (abs(delta) > 250 * 32 and not whole_second):
        raise VoiceFormatError(f"duration actual_ms={len(pcm)//32}")
    return pcm


class VoiceInbox:
    def __init__(self, db, binding, output, player, *, clock=now_ms, stopping=lambda: False):
        self.db, self.output, self.player = db, output, player
        self.clock, self.stopping = clock, stopping
        self.binding = dict(binding, max_age_ms=min(30000, binding["max_age_ms"]))
        self.started = clock()
        self.db.execute("""CREATE TABLE IF NOT EXISTS voice_claims(
            key TEXT PRIMARY KEY, created INTEGER NOT NULL, status TEXT NOT NULL)""")

    def parse(self, payload):
        item = private_audio(payload, now_ms=self.clock(), **self.binding)
        if (self.stopping() or self.output.reconnecting or item[1] < self.started
                or item[1] <= self.output.reconnected_at):
            raise ValueError("voice outside current connection")
        return item

    def receive(self, payload):
        epoch = self.output.disconnects
        mid, created, file_key, duration = self.parse(payload)
        expires = created + self.binding["max_age_ms"]
        key = sha256((self.binding["scope"].chat_id + "/" + mid).encode()).hexdigest()
        with self.db:
            if not self.db.execute("INSERT OR IGNORE INTO voice_claims VALUES (?,?,'unknown')",
                                   (key, created)).rowcount:
                return
        def valid():
            return (not self.stopping() and not self.output.reconnecting
                    and epoch == self.output.disconnects and created <= self.clock() < expires)
        phase = "download"
        try:
            data = self.output.download_audio(mid, file_key)
            # Log only fixed categories. No message IDs, audio bytes or exception text.
            phase = "decode"
            if isinstance(data, bytes):
                phase = ("ogg" if data.startswith(b"OggS") else "wav" if data.startswith(b"RIFF")
                         else "empty" if not data else "unsupported_container")
            pcm = decode_voice(data, duration)
        except Exception as exc:
            detail = ""
            if phase in ("ogg", "wav") and isinstance(exc, VoiceFormatError):
                detail = f" {exc} declared_ms={duration}"
            print(f"Feishu voice rejected at {phase}{detail}", file=sys.stderr, flush=True)
            status = "rejected"
        else:
            status = "expired"
            if valid():
                try:
                    status = self.player(pcm, created, expires)
                    if status not in ("submitted", "stopped", "expired", "simulated"):
                        status = "unknown"
                except Exception:
                    status = "unknown"
        with self.db:
            self.db.execute("UPDATE voice_claims SET status=? WHERE key=?", (status, key))
        return status

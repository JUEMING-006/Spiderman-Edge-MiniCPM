"""Decode bounded Feishu voice messages for the board speaker.

Only PCM S16LE mono 16 kHz leaves this module. Audio is never saved to disk.
"""
from io import BytesIO
import wave

RATE = 16000
LIMIT = 10 * RATE * 2


class VoiceFormatError(ValueError):
    """Fixed local reason only; no provider bytes or exception text."""


def _opus(data):
    import av

    end = data.rfind(b"OggS")
    if end < 0 or end + 27 > len(data):
        raise VoiceFormatError("short_header")
    size = data[end + 26]
    if end + 27 + size + sum(data[end + 27:end + 27 + size]) != len(data):
        raise VoiceFormatError("short_page")
    if not data[end + 5] & 4:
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
                pcm.extend(bytes(chunk.planes[0])[:chunk.samples * 2])
            if len(pcm) > LIMIT:
                raise VoiceFormatError("too_long")
        for chunk in resampler.resample(None):
            pcm.extend(bytes(chunk.planes[0])[:chunk.samples * 2])
    return bytes(pcm)


def decode_voice(data, duration):
    """Accept a bounded Ogg/Opus or mono 16 kHz WAV voice message."""
    if type(duration) is not int or not 0 < duration <= 10000:
        raise ValueError("invalid duration")
    if not isinstance(data, bytes) or not 0 < len(data) <= 1048576:
        raise ValueError("invalid voice resource")
    if data.startswith(b"RIFF"):
        try:
            with wave.open(BytesIO(data)) as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, RATE):
                    raise ValueError("expected mono PCM16 at 16 kHz")
                pcm = wav.readframes(RATE * 10 + 1)
                if len(pcm) != wav.getnframes() * 2:
                    raise ValueError("truncated voice")
        except (EOFError, wave.Error):
            raise ValueError("invalid voice resource") from None
    elif data.startswith(b"OggS"):
        pcm = _opus(data)
    else:
        raise ValueError("unsupported voice container")
    delta = len(pcm) - duration * 32
    whole_second = data.startswith(b"OggS") and duration % 1000 == 0 and 0 <= delta < RATE * 2
    if not 0 < len(pcm) <= LIMIT or (abs(delta) > 250 * 32 and not whole_second):
        raise VoiceFormatError("duration mismatch")
    return pcm

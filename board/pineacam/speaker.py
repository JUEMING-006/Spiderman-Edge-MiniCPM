"""One voice-v1 pipe, raw mono S16LE at 16000 Hz. No recording or file cache."""
import os
import re
import signal
import sys
import time

if __package__:
    from . import main as single
else:
    import main as single


VOLUME = 45
BLOCK = 4096


def receive(stream, source, clock, play):
    line = stream.readline(256)
    match = re.fullmatch(rb"voice-v1 ([A-Za-z0-9][A-Za-z0-9_-]{0,79}) ([a-f0-9]{32}) "
                         rb"([0-9]{1,19}) ([0-9]{1,19}) ([0-9]{1,6})\n", line)
    if not match or match[1].decode() != source:
        raise ValueError("invalid voice request")
    task = match[2].decode()
    created, expires, size = map(int, match.groups()[2:])
    if size % 2 or not 0 < size <= 320000 or not 0 < expires-created <= 30000:
        raise ValueError("invalid voice limits")
    pcm = stream.read(size+1)
    if len(pcm) != size:
        raise ValueError("invalid audio length")
    fresh = lambda: created <= clock() < expires
    status = play(pcm, fresh) if fresh() else "expired"
    return f"voice-v1 {source} {task} {status}"


def write_audio(player, pcm, fresh, stop, sleep=time.sleep, *, restore):
    try:
        # With fractional output_volume_scale, MaixCAM2 can round the no-arg
        # getter's -1 to 0 and mute playback. Use only the setter's return.
        actual = player.volume(VOLUME)
        if not 0 < actual <= VOLUME:
            raise OSError("volume limit unavailable")
        if not fresh():
            return "expired"
        # Prime the asynchronous player and drain the final partial period.
        data = bytes(BLOCK) + pcm + bytes(BLOCK)
        deadline = time.monotonic()
        for offset in range(0, len(data), BLOCK):
            if stop():
                return "stopped"
            if offset == BLOCK and not fresh():
                return "expired"
            chunk = data[offset:offset+BLOCK]
            if int(player.play(chunk)) != 0:
                raise OSError("playback failed")
            deadline += len(chunk)/32000
            remaining = max(0, deadline-time.monotonic())
            while remaining > 0:
                step = min(.02, remaining)
                sleep(step)
                remaining -= step
                if stop():
                    return "stopped"
        for _ in range(10):
            if stop():
                return "stopped"
            sleep(.02)
        return "submitted"
    finally:
        try:
            player.reset(False)
        finally:
            player.volume(restore)


def play(pcm, fresh):
    with single.busy(single.BUSY):
        from maix import app, audio, touchscreen
        previous = int(app.get_sys_config_kv("audio", "output_volume", "-1"))
        if not 0 <= previous <= 100:
            raise OSError("volume limit unavailable")
        touch = touchscreen.TouchScreen()
        player = audio.Player(sample_rate=16000, format=audio.Format.FMT_S16_LE, channel=1)
        try:
            return write_audio(player, pcm, fresh, lambda: app.need_exit() or touch.read()[2],
                               restore=previous)
        finally:
            del player
            del touch


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, single.stop)
    signal.signal(signal.SIGTERM, single.stop)
    with os.fdopen(os.dup(1), "w", encoding="ascii") as output:
        os.dup2(2, 1)
        reply = receive(sys.stdin.buffer, single.SOURCE.read_text("ascii").strip(),
                        lambda: time.time_ns() // 1000000, play)
        print(reply, file=output)

"""Private, disposable SenseVoiceAx worker. No HTTP listener or audio files."""
from array import array
from pathlib import Path
import json
from queue import Queue, Empty
import subprocess
import sys
import threading


class Endpoint:
    """Observe 100 ms, 16 kHz S16 blocks. Stay open across ordinary pauses."""
    def __init__(self):
        self.voiced = self.pause = 0
        self.floor = 80

    def done(self, block):
        samples = array("h", block)
        if not samples:
            return False
        level = sum(map(abs, samples)) / len(samples)
        if level > max(150, self.floor * 2.8):
            self.voiced += 1
            self.pause = 0
        else:
            self.floor = .85 * self.floor + .15 * level
            self.pause += 1
        return self.voiced >= 3 and self.pause >= 8


MAX_BYTES = 8 * 32000


def _worker(root):
    # Only the shipped module in the local model directory is imported.
    import os
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)  # native library chatter must never enter the response pipe
    sys.path.insert(0, str(root))
    import numpy as np
    from SenseVoiceAx import SenseVoiceAx
    model = SenseVoiceAx(str(root / "sensevoice.axmodel"), max_len=256,
                         beam_size=3, language="auto", hot_words=None,
                         use_itn=True, streaming=False)
    out.write(b"ready\n")
    source = sys.stdin.buffer
    while True:
        size = int.from_bytes(source.read(4), "big")
        if not 0 < size <= MAX_BYTES or size % 2:
            return
        raw = source.read(size)
        if len(raw) != size:
            return
        wave = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32767.
        parts = model.infer_waveform(wave, "auto")
        text = "".join(p for p in parts if isinstance(p, str))[:200]
        out.write(json.dumps(text).encode("ascii") + b"\n")
        del raw, wave, text, parts


class Sensevoice:
    """Only stdin/stdout pipes to our child, with a bounded wait and cleanup."""
    def __init__(self, *, model, stream=False):
        self.root = Path(model).resolve().parent
        if stream or not (self.root / "sensevoice.axmodel").is_file():
            raise ValueError("missing local ASR model")
        self.process = None
        self._lines = Queue()
        self._ready = False

    def start(self):
        if self.process is not None:
            raise RuntimeError("model already running")
        lines = self._lines = Queue()
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-u", str(Path(__file__).resolve())],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=self.root)
        self.process = proc

        def receive():
            try:
                while True:
                    line = proc.stdout.readline(4096)
                    if not line or not line.endswith(b"\n"):
                        break
                    lines.put(line.strip())
            except (OSError, ValueError):
                pass
            finally:
                lines.put(None)

        threading.Thread(target=receive, name="speech-result", daemon=True).start()

    def is_ready(self, block=False):
        if self._ready:
            return self.process is not None and self.process.poll() is None
        try:
            line = self._lines.get(timeout=30 if block else 0)
        except Empty:
            return False
        if line != b"ready":
            raise RuntimeError("speech worker failed")
        self._ready = True
        return True

    def refer(self, *, audio_data):
        if (not isinstance(audio_data, bytes) or not 0 < len(audio_data) <= MAX_BYTES
                or len(audio_data) % 2 or not self.is_ready()):
            raise ValueError("invalid utterance")
        self.process.stdin.write(len(audio_data).to_bytes(4, "big") + audio_data)
        self.process.stdin.flush()
        line = self._lines.get(timeout=8)
        if not line:
            raise RuntimeError("speech worker unavailable")
        return json.loads(line)

    def stop(self):
        proc = self.process
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=.8)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        proc.stdout.close()
        self._ready = False
        self.process = None


if __name__ == "__main__":
    _worker(Path.cwd())

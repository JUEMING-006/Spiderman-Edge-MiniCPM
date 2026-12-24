"""Regenerate the four alert prompts and manual warning offline using Windows' local zh-CN voice.

From the repository root run: python -m tools.generate_alert_audio
Only used at build time. No audio device, recording, or external service.
"""
from array import array
import base64
from pathlib import Path
import subprocess
import tempfile
import wave

from board.edge.announcer import ASSET_FILES, DEFAULT_ASSETS_DIR, PHRASES

MANUAL_PHRASE = "手动警告，请现场人员立即核实。"
MANUAL_FILE = "manual_warning.pcm"


SYNTHESIZE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice.SelectVoice('Microsoft Huihui Desktop')
    $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(
        16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    $voice.SetOutputToWaveFile((Join-Path $PWD 'voice.wav'), $format)
    $voice.Speak([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine())))
} finally {
    $voice.Dispose()
}
"""


def render(phrase):
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", SYNTHESIZE],
                       cwd=folder, input=base64.b64encode(phrase.encode()) + b"\n", check=True)
        with wave.open(str(Path(folder) / "voice.wav"), "rb") as source:
            if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (16000, 1, 2):
                raise ValueError("unexpected speech format")
            samples = array("h", source.readframes(source.getnframes()))
    peak = max(map(abs, samples))
    if peak < 256:
        raise ValueError("empty voice")
    # Keep a short margin on both sides of the words, including the last consonant.
    first = next(i for i, x in enumerate(samples) if abs(x) > 96)
    last = next(i for i, x in enumerate(reversed(samples)) if abs(x) > 96)
    words = samples[max(0, first - 960):len(samples) - max(0, last - 1600)]
    if not 16000 <= len(words) <= 64000:
        raise ValueError("unexpected duration")
    gain = min(2.0, 28000 / peak)
    return array("h", (round(x * gain) for x in words)).tobytes()


if __name__ == "__main__":
    clips = {kind: render(phrase) for kind, phrase in PHRASES.items()}
    DEFAULT_ASSETS_DIR.mkdir(exist_ok=True)
    for kind, pcm in clips.items():
        (DEFAULT_ASSETS_DIR / ASSET_FILES[kind]).write_bytes(pcm)
        print(kind, f"{len(pcm) / 32000:.2f}s")
    manual = render(MANUAL_PHRASE)
    (DEFAULT_ASSETS_DIR.parent / MANUAL_FILE).write_bytes(manual)
    print("manual", f"{len(manual) / 32000:.2f}s")

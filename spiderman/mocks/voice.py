"""No network, file storage, microphone or speaker."""
from io import BytesIO
import json
from math import pi, sin
from pathlib import Path
import sqlite3
from struct import pack
import wave

from ..app.voice import VoiceInbox
from ..notifications.feishu import Scope


def tone(ms=500):
    buf = BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"".join(pack("<h", int(1600*sin(i*pi/20))) for i in range(ms*16)))
    return buf.getvalue()


class AudioFixture:
    disconnects = reconnected_at = 0
    reconnecting = False

    def download_audio(self, mid, key):
        return tone()


def fixture():
    payload = json.loads(Path("examples/feishu/private-audio.json").read_text("utf8"))
    binding = dict(app_id="cli_fixture", tenant_key="fixture-tenant", max_age_ms=30000,
                   scope=Scope("ou_fixture", "oc_fixture", "p2p", "workspace", "example"))
    return payload, binding


def main():
    event, binding = fixture()
    sizes = []

    def simulated(pcm, created, expires):
        sizes.append(len(pcm))
        return "simulated"

    db = sqlite3.connect(":memory:")
    try:
        inbox = VoiceInbox(db, binding, AudioFixture(), simulated, clock=lambda: 1000)
        status = inbox.receive(event)
        duplicate = inbox.receive(event)
        print(json.dumps(dict(status=status, bytes=sizes, duplicate_ignored=duplicate is None)))
    finally:
        db.close()


if __name__ == "__main__":
    main()

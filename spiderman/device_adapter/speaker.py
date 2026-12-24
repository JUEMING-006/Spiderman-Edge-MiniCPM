"""One bounded voice-v1 request over a verified SSH connection."""
import subprocess
import sys
from uuid import uuid4

from .pineacam import _check_id


class Speaker:
    def __init__(self, command, env, source):
        # Use the verified SSH command from camera_ssh.connection(), including
        # USB host key settings. The deployment ID cannot act as a hostname.
        _check_id(source)
        self.command, self.env, self.source = command, env, source

    def __call__(self, pcm, created, expires):
        if not isinstance(pcm, bytes) or not 0 < len(pcm) <= 320000 or len(pcm) % 2:
            raise ValueError("invalid PCM")
        task = uuid4().hex
        header = f"voice-v1 {self.source} {task} {created} {expires} {len(pcm)}\n"
        try:
            run = subprocess.run(
                [*self.command, "python3", "-B", "spiderman-pineacam/speaker.py"],
                env=self.env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                input=header.encode("ascii") + pcm, timeout=20, check=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.TimeoutExpired:
            print("Speaker timeout", file=sys.stderr, flush=True)
            raise OSError("speaker timeout") from None
        except subprocess.CalledProcessError as exc:
            # SSH and MaixPy diagnostics can contain local paths and device IDs.
            categories = ((b"Permission denied", "login"), (b"FileExistsError", "busy"),
                          (b"volume limit unavailable", "volume"), (b"playback failed", "play"),
                          (b"audio.Player(", "player_init"), (b"touchscreen.TouchScreen(", "touch_init"),
                          (b"invalid voice request", "request"), (b"invalid audio length", "length"))
            reason = next((name for marker, name in categories if marker in (exc.stderr or b"")), "transport")
            print("Speaker", reason, file=sys.stderr, flush=True)
            raise OSError("speaker unavailable") from None
        for status in ("submitted", "stopped", "expired"):
            if run.stdout == f"voice-v1 {self.source} {task} {status}\n".encode("ascii"):
                return status
        raise ValueError("invalid speaker receipt")

"""Install only the project's label vectors. Never replace firmware models."""
import fcntl
import os
from pathlib import Path
import struct
import sys


LABELS = b"fire on screen or fire in room\nsmoke\nperson\nlamp\n"


def install():
    os.umask(0o077)
    home = Path("/root/.spiderman-edge")
    if home.is_symlink() or not (home / "settings.json").is_file():
        raise ValueError("install the app first")
    with (home / "running.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = sys.stdin.buffer.read(8193)
        features = struct.unpack("<2048f", data)
        for n in range(0, 2048, 512):
            if not .98 < sum(x*x for x in features[n:n+512]) < 1.02:
                raise ValueError("invalid vector")
        for name, raw in (("world-v1.bin", data[:8192]), ("world-v1.txt", LABELS)):
            path = home / name
            temp = home / ("." + name + ".tmp")
            with temp.open("wb") as f:
                f.write(raw)
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        print("edge-install-ok")


if __name__ == "__main__":
    install()

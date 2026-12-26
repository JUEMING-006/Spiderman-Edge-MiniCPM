"""Per-photo consent with a private MAP credential (tmpfs by default, optional persistent)."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
import time

MODEL = "MiniCPM-V-4.7-1B"
FALLBACK_MODEL = "MiniCPM-V-4.7-35B-A3B"
TEXT_MODEL = "MiniCPM5-1B"
PRIMARY_TIMEOUT_S = 8
FALLBACK_TIMEOUT_S = 6
TEXT_TIMEOUT_S = 6


def session_file():
    # Never fall back to an SD card or the normal settings directory.
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        mounts[left.split()[4]] = right.split()[0]
    for base in ("/run", "/dev/shm"):
        if mounts.get(base) != "tmpfs":
            continue
        folder = Path(base) / "spiderman-edge-map"
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o077 == 0:
            return folder / "session"
    raise OSError("no private tmpfs")


def _save(path, data):
    f = NamedTemporaryFile(dir=path.parent, mode="w", delete=False)
    try:
        with f:
            json.dump(data, f)
        os.replace(f.name, path)
        os.chmod(path, 0o600)
    finally:
        Path(f.name).unlink(missing_ok=True)


def prepare_map(home, stream, persist=None):
    if persist is None:
        persist = bool(globals().get("MAP_PERSIST"))
    cfg = json.loads((home / "settings.json").read_text())
    binding = [cfg[k] for k in ("source_id", "app_id", "tenant_key", "chat_id", "open_id")]
    fingerprint = sha256(json.dumps(binding).encode()).hexdigest()
    if globals().get("REUSE_MAP_SESSION"):
        _, old = MapSession(fingerprint)._load()
        key = old["key"]
    else:
        key = stream.readline(1026).decode("ascii").strip()
    if not key or len(key) > 1024 or not key.isprintable() or " " in key:
        raise ValueError("invalid key")
    path = home / "map_key.json" if persist else session_file()
    record = dict(binding=fingerprint, key=key, mode="per-photo")
    def provision():
        _save(path, record)
        MapSession(record["binding"], path=path if persist else None).check()
    return provision


class MapSession:
    def __init__(self, binding, path=None):
        self.binding = binding
        self.path = Path(path) if path is not None else None

    def _load(self):
        path = self.path if self.path is not None else session_file()
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o077:
            raise PermissionError
        data = json.loads(path.read_text())
        if data["binding"] != self.binding:
            raise PermissionError
        if data.get("mode") == "per-photo" and set(data) == {"binding","key","mode"}:
            return path, data
        # Never silently widen the scope of older, two-request sessions.
        if time.monotonic() >= data["expires"]:
            path.unlink()
            raise PermissionError
        if data["remaining"] not in (1, 2):
            raise PermissionError
        return path, data

    def check(self):
        return self._load()[1].get("remaining")

    def complete_json(self, system, user):
        from spiderman.agent.minicpm import MiniCPM
        path, data = self._load()
        model = MiniCPM.from_map(model_id=MODEL, key=data["key"], timeout_s=8)
        return model.complete_json(system, user)

    def complete_text_json(self, system, user):
        """One text-only intent completion using the official MAP text model.

        This method deliberately has no retry. An ambiguous network failure
        may already have been billed. The caller sends only a bounded,
        transcript-derived intent prompt and never supplies audio or images.
        """
        from spiderman.agent.minicpm import MiniCPM
        _, data = self._load()
        model = MiniCPM.from_map(
            model_id=TEXT_MODEL,
            key=data["key"],
            timeout_s=TEXT_TIMEOUT_S,
        )
        return model.complete_json(system, user)

    def inspect(self, jpeg, valid):
        from spiderman.agent.minicpm import MiniCPM
        path, data = self._load()
        model = MiniCPM.from_map(model_id=MODEL, key=data["key"], timeout_s=10)
        if not valid():
            raise TimeoutError
        # Reserve before the only network attempt. Never retry an ambiguous bill.
        if "remaining" in data:
            data["remaining"] -= 1
            if data["remaining"]:
                _save(path, data)
            else:
                path.unlink()
        if not valid():
            raise TimeoutError
        return model.inspect_watch(jpeg, allow_clear=True)

    def inspect_anomaly(self, jpeg, valid):
        """One primary anomaly attempt; per-photo keys may use one larger fallback."""
        from spiderman.agent.minicpm import MiniCPM, VisualReplyError
        path, data = self._load()
        model = MiniCPM.from_map(model_id=MODEL, key=data["key"],
                                 timeout_s=PRIMARY_TIMEOUT_S)
        if not valid():
            raise TimeoutError
        # Keep older two-request sessions bounded; per-photo sessions have no counter.
        # Reserve before the only network attempt. Never retry an ambiguous bill.
        if "remaining" in data:
            data["remaining"] -= 1
            if data["remaining"]:
                _save(path, data)
            else:
                path.unlink()
            if not valid():
                raise TimeoutError
        first_error = None
        try:
            result = model.inspect_anomaly(jpeg)
        except VisualReplyError as exc:
            result = None
            first_error = exc
        if not valid():
            raise TimeoutError
        if result is not None and result.candidate != "无法判断" and not result.uncertainty:
            return result
        if data.get("mode") != "per-photo":
            if result is not None:
                return result
            raise first_error
        if not valid():
            raise TimeoutError
        try:
            backup = MiniCPM.from_map(model_id=FALLBACK_MODEL, key=data["key"],
                                      timeout_s=FALLBACK_TIMEOUT_S)
            if not valid():
                raise TimeoutError
            second = backup.inspect_anomaly(jpeg)
        except Exception:
            if not valid():
                raise TimeoutError
            if result is not None:
                return result
            raise first_error
        if not valid():
            raise TimeoutError
        if result is None or (second.candidate != "无法判断" and not second.uncertainty):
            return second
        return result

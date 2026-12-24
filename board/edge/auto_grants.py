"""Persistent local automatic-watch grants for one bound device.

Only the local screen can widen these grants. The phone may pause or resume
grants that already exist. First install leaves automatic capture, outgoing
delivery and local image retention closed until the operator explicitly saves
them on the local screen; local voice warning remains available by default.
An explicit local save is stored atomically and survives restarts, privacy
mode, disarm and reconnects. Valid older saved grants are preserved.
"""
from dataclasses import asdict, fields
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from spiderman.notifications.feishu_input import decode_payload

if __package__:
    from .auto_policy import AutoPolicy
else:
    from auto_policy import AutoPolicy


VERSION = "edge-auto-2"
LEGACY_VERSION = "edge-auto-1"
_NEW_FIELDS = ("record", "retain_images")


def default_policy():
    """Unconfirmed first run: no automatic capture/outgoing/archive; local voice only."""
    return AutoPolicy(capture=False, feishu=False, map=False, recapture=False,
                      recapture_map=False, safe_recapture=False, voice=True)


def _binding(config):
    values = [config[k] for k in ("source_id", "app_id", "tenant_key", "chat_id", "open_id")]
    return sha256(json.dumps(values).encode()).hexdigest()


class AutoGrants:
    """Atomic private file independent of settings.json and the app package."""

    def __init__(self, home, config, *, default_factory=default_policy):
        self.path = Path(home) / "auto.json"
        self.binding = _binding(config)
        self.error = ""
        self._default_factory = default_factory
        try:
            self.policy = self.load()
        except (OSError, ValueError, TypeError, KeyError):
            self.policy = AutoPolicy()
            self.error = "自动值守设置无效，请在本机重新保存"

    def load(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return self._default_factory()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 2048
                or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
            raise ValueError("invalid automatic grant file")
        data = decode_payload(self.path.read_bytes())
        names = [field.name for field in fields(AutoPolicy)]
        version = data.get("version")
        if version == VERSION:
            allowed_names = names
        elif version == LEGACY_VERSION:
            # Preserve explicitly saved old grants; never infer the new
            # local-record/image-retention permissions from an old file.
            allowed_names = [name for name in names if name not in _NEW_FIELDS]
        else:
            raise ValueError("invalid automatic grant version")
        if (data.get("binding") != self.binding
                or set(data) != {"version", "binding", *allowed_names}):
            raise ValueError("invalid automatic grant contents")
        return AutoPolicy(**{name: data[name] for name in allowed_names})

    def save(self, policy):
        if not isinstance(policy, AutoPolicy):
            raise ValueError("invalid auto policy")
        data = asdict(policy)
        data.update(version=VERSION, binding=self.binding)
        tmp = None
        try:
            with NamedTemporaryFile("w", encoding="utf8", dir=self.path.parent, delete=False) as f:
                tmp = Path(f.name)
                json.dump(data, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError:
            self.error = "自动值守设置保存失败，请检查设备存储"
            self.policy = policy
            return False
        finally:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        self.policy = policy
        self.error = ""
        return True

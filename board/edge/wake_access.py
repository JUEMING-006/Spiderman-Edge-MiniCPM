"""Local-only grant for the resident Maix-Speech wake-word listener.

The wake listener keeps the microphone open, so it has a separate private
policy instead of widening the existing camera/remote-access file. Older
installations therefore remain disabled after an application update.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from spiderman.notifications.feishu_input import decode_payload


class WakeAccess:
    """Persist whether this installation may listen locally for “小巡”."""

    VERSION = "edge-wake-2"

    def __init__(self, home, binding):
        self.path = Path(home) / "wake.json"
        self.binding = binding
        self.error = ""
        try:
            self.enabled = self.load()
        except (OSError, ValueError, TypeError, KeyError):
            self.enabled = False
            self.error = "唤醒授权无效，请在本机重新设置"

    def load(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return False
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 512
                or os.name == "posix"
                and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
            raise ValueError("unsafe wake policy")
        data = decode_payload(self.path.read_bytes())
        if (set(data) != {"version", "binding", "enabled"}
                or data.get("version") not in ("edge-wake-1", self.VERSION)
                or data.get("binding") != self.binding
                or type(data.get("enabled")) is not bool):
            raise ValueError("invalid wake policy")
        # The old listener grant did not include speaking local event summaries.
        return data["version"] == self.VERSION and data["enabled"]

    def save(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("invalid wake grant")
        data = {"version": self.VERSION, "binding": self.binding,
                "enabled": enabled}
        temporary = None
        try:
            with NamedTemporaryFile(
                    "w", encoding="utf8", dir=self.path.parent,
                    delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if os.name == "posix":
                folder = os.open(
                    self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        except OSError:
            self.error = "保存失败，重启前请检查唤醒授权"
            self.enabled = False
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.enabled = enabled
        self.error = ""
        return True

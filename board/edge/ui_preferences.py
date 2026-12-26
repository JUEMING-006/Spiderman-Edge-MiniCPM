"""Private, non-security preferences for the local board interface."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from spiderman.notifications.feishu_input import decode_payload


class UiPreferences:
    """Persist presentation choices without touching media authorization."""

    VERSION = "edge-ui-1"

    def __init__(self, home):
        self.path = Path(home) / "ui.json"
        self.error = ""
        try:
            self.animation = self.load()
        except (OSError, ValueError, TypeError, KeyError):
            # A damaged preference fails toward the cheaper static interface.
            self.animation = False
            self.error = "界面配置无效，已使用静态显示"

    def load(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return False
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 256
                or os.name == "posix"
                and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
            raise ValueError("unsafe interface preference")
        data = decode_payload(self.path.read_bytes())
        if (set(data) != {"version", "animation"}
                or data.get("version") != self.VERSION
                or type(data.get("animation")) is not bool):
            raise ValueError("invalid interface preference")
        return data["animation"]

    def save(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("invalid animation preference")
        temporary = None
        try:
            with NamedTemporaryFile(
                    "w", encoding="utf8", dir=self.path.parent,
                    delete=False) as handle:
                temporary = Path(handle.name)
                json.dump({"version": self.VERSION, "animation": enabled}, handle,
                          separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if os.name == "posix":
                folder = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        except OSError:
            self.error = "界面配置保存失败"
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.animation = enabled
        self.error = ""
        return True

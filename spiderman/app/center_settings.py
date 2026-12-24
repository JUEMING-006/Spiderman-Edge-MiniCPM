"""Validated preferences and notification decisions for the web rehearsal."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..notifications.feishu_input import decode_payload
from .watch import WatchError


LOCAL_PREFERENCES = Path(".spiderman/center/settings.json")


@dataclass(frozen=True)
class Preferences:
    name: str = "工作室"
    cooldown: int = 60
    light: bool = True
    photos: bool = True

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict) or data.keys() != asdict(cls()).keys():
            raise WatchError("设置项不完整，请刷新后重试")
        name = data["name"]
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 16:
            raise WatchError("设备名称应为 1 至 16 个可见字符")
        if (type(data["cooldown"]) is not int or data["cooldown"] not in (0,30,60,300)
                or any(type(data[k]) is not bool for k in ("light","photos"))):
            raise WatchError("设置值无效，请检查后重试")
        return cls(name.strip(), data["cooldown"], data["light"], data["photos"])

    @classmethod
    def load(cls, path):
        if path is None or not path.exists():
            return cls()
        return cls.parse(decode_payload(path.read_bytes()))

    def save(self, path):
        save_settings(path, asdict(self))


def save_settings(path, values):
    if path is None:
        return
    tmp = None
    try:
        path.parent.mkdir(exist_ok=True, parents=True)
        with NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(values, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        raise WatchError("无法保存设置，原配置保持不变") from None
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def priority(kind):
    if kind in ("fire", "smoke"):
        return "紧急"
    if kind in ("cover", "person"):
        return "重点"
    return "常规"


class Alerts:
    def __init__(self):
        self.last = {}

    def decide(self, source, kind, at, prefs, *, urgent=False):
        if kind in ("up", "down") and not prefs.light:
            return "仅记录"
        key = (source,kind)
        previous = self.last.get(key)
        if (not urgent and priority(kind) != "紧急" and previous is not None
                and 0 <= at-previous < 1000*prefs.cooldown):
            return "冷却中"
        self.last[key] = at
        return "已提醒"

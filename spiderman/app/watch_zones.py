"""Frame-relative zones and explainable decisions for a single watch source."""
from dataclasses import dataclass

from ..notifications.feishu_input import decode_payload
from .center_settings import priority
from .watch import WatchError


@dataclass(frozen=True)
class Zone:
    name: str
    kind: str
    left: int
    top: int
    right: int
    bottom: int

    def pixels(self, size):
        width, height = size
        return (self.left * width // 100, self.top * height // 100,
                (self.right * width + 99) // 100, (self.bottom * height + 99) // 100)

    def overlaps(self, box):
        x, y, right, bottom = box
        return x < self.right and right > self.left and y < self.bottom and bottom > self.top

    def contains(self, box):
        x, y, right, bottom = box
        return self.left <= x and self.top <= y and self.right >= right and self.bottom >= bottom


def parse_zones(items):
    if not isinstance(items, list) or len(items) > 6:
        raise WatchError("最多可设 6 个区域")
    zones = []
    for item in items:
        if not isinstance(item, dict) or item.keys() != Zone.__annotations__.keys():
            raise WatchError("区域信息不完整")
        name = item["name"]
        if (not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 12
                or any(z.name == name.strip() for z in zones)):
            raise WatchError("区域名称需为 1 至 12 个可见字符，且不能重复")
        if item["kind"] not in ("focus", "ignore", "privacy"):
            raise WatchError("区域类型无效")
        coords = [item[k] for k in ("left", "top", "right", "bottom")]
        if (any(type(c) is not int or not 0 <= c <= 100 for c in coords)
                or coords[2] - coords[0] < 3 or coords[3] - coords[1] < 3):
            raise WatchError("请在画面内框选，宽高至少各占 3%")
        zones.append(Zone(name.strip(), item["kind"], *coords))
    return tuple(zones)


def load_zones(path):
    if path is None or not path.exists():
        return ()
    try:
        return parse_zones(decode_payload(path.read_bytes())["zones"])
    except (ValueError, KeyError, OSError):
        raise WatchError("无法加载区域设置，已停止预览") from None


def mask(image, zones):
    for zone in zones:
        if zone.kind == "privacy":
            image.paste((12, 16, 20), zone.pixels(image.size))
    return image


@dataclass(frozen=True)
class Assessment:
    level: str
    reasons: tuple[str, ...]
    advice: str
    muted: bool = False


ADVICE = {
    "person": "核对人员是否在允许时段进入，再决定是否跟进。",
    "cover": "检查镜头前是否有遮挡，移开后申请复查。",
    "up": "核对窗边反光、屏幕或照明变化。",
    "down": "检查照明和镜头是否被遮挡。",
    "fire": "请优先核实现场安全，勿等待模型复核。",
    "smoke": "请优先核实现场安全，勿等待模型复核。",
}


def assess(kind, boxes, zones, *, recent_person=False):
    """Boxes are localized candidates in percentages. Global changes have no boxes."""
    level = priority(kind)
    reasons = []
    focused = [z.name for z in zones if z.kind == "focus" and any(z.overlaps(b) for b in boxes)]
    if focused:
        reasons.append("命中重点区 " + "、".join(focused))
        level = "紧急" if level != "常规" else "重点"
    if kind in ("fire", "smoke"):
        reasons.append("疑似烟火始终提醒")
    elif kind == "cover" and recent_person:
        level = "紧急"
        reasons.append("60 秒内先出现人员，随后镜头被挡")
    elif kind in ("up", "down"):
        if boxes and not focused and all(
                any(z.kind == "ignore" and z.contains(b) for z in zones) for b in boxes):
            return Assessment(level, ("局部光变完全落在忽略区",), ADVICE[kind], muted=True)
        reasons.append("局部光照变化" if boxes else "全画面光照变化")
    elif kind == "person":
        reasons.append(f"检测到 {len(boxes)} 个人形候选")
    elif kind == "cover":
        reasons.append("镜头视野受阻")
    return Assessment(level, tuple(reasons), ADVICE[kind])

"""Shared private chat identity and command types without desktop dependencies."""
from dataclasses import dataclass


COMMANDS = frozenset({"拍照", "检查", "状态", "接手", "处理完成", "复查"})


def _identifier(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class Scope:
    actor: str
    chat_id: str
    chat_type: str
    scene_id: str
    case_id: str

    def __post_init__(self):
        ids = (self.actor, self.chat_id, self.scene_id, self.case_id)
        if self.chat_type not in ("p2p", "group") or not all(map(_identifier, ids)):
            raise ValueError("invalid Feishu scope")


@dataclass(frozen=True)
class Event:
    event_id: str
    scope: Scope
    command: str
    created_at_ms: int

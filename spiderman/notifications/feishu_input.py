"""Normalize an already verified Feishu v2 private text event.

No authentication or delivery takes place here. The trusted receiver must
authenticate the event, reject duplicate outer JSON keys before turning it
into a dict, and supply its own app, tenant, exact Scope and clock. Use one
tenant per deduplication store. FeishuReplay checks the command grant.
"""
import json
import re

from .feishu_scope import COMMANDS, Event, Scope


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def decode_payload(raw: str | bytes) -> dict:
    """Decode JSON without losing duplicate keys or echoing private input."""
    try:
        data = json.loads(raw, object_pairs_hook=_unique)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid Feishu JSON") from None
    if not isinstance(data, dict):
        raise ValueError("expected a Feishu object")
    return data


def _object(parent, key):
    child = parent.get(key)
    if not isinstance(child, dict):
        raise ValueError("missing Feishu object")
    return child


def _identifier(value):
    return isinstance(value, str) and value.isprintable() and bool(re.fullmatch(r"\S+", value))


def _timestamp(value):
    # Raw message timestamps can be decimal strings. The SDK exposes integers.
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or value < 0:
        raise ValueError("invalid Feishu timestamp")
    return value


def _private_message(payload: dict, kind: str, *, app_id: str, tenant_key: str, scope: Scope,
                 now_ms: int, max_age_ms: int) -> tuple[str, int, dict]:
    """Validate a private message envelope from the authenticated SDK."""
    if (not isinstance(scope, Scope) or not all(map(_identifier, (app_id, tenant_key)))
            or type(now_ms) is not int or now_ms < 0
            or type(max_age_ms) is not int or max_age_ms <= 0):
        raise ValueError("invalid Feishu receiver configuration")
    if not isinstance(payload, dict) or payload.get("schema") != "2.0":
        raise ValueError("expected a v2 Feishu event")
    header = _object(payload, "header")
    if header.get("event_type") != "im.message.receive_v1" or not _identifier(header.get("event_id")):
        raise ValueError("expected a Feishu message event")
    event = _object(payload, "event")
    sender = _object(event, "sender")
    message = _object(event, "message")
    if (header.get("app_id") != app_id or header.get("tenant_key") != tenant_key
            or sender.get("tenant_key") != tenant_key or sender.get("sender_type") != "user"
            or _object(sender, "sender_id").get("open_id") != scope.actor
            or scope.chat_type != "p2p" or message.get("chat_type") != "p2p"
            or message.get("chat_id") != scope.chat_id):
        raise PermissionError("message outside the authorized private chat")

    message_id = message.get("message_id")
    if (not _identifier(message_id) or message.get("message_type") != kind
            or not isinstance(message.get("content"), str) or message.get("mentions")):
        raise ValueError("unexpected private message type")
    created = _timestamp(message.get("create_time"))
    if not (created <= _timestamp(header.get("create_time")) <= now_ms < created + max_age_ms):
        raise ValueError("future, inconsistent or expired message")

    return message_id, created, decode_payload(message["content"])


def private_audio(payload, **binding):
    mid, created, content = _private_message(payload, "audio", **binding)
    if (set(content) != {"file_key", "duration"}
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", mid)
            or not isinstance(content["file_key"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", content["file_key"])
            or type(content["duration"]) is not int or not 0 < content["duration"] <= 10000):
        raise ValueError("invalid voice message")
    return mid, created, content["file_key"], content["duration"]


def private_text(payload: dict, **binding) -> tuple[str, int, str]:
    message_id, created, content = _private_message(payload, "text", **binding)
    if content.keys() != {"text"} or not isinstance(content["text"], str):
        raise ValueError("invalid Feishu text content")
    return message_id, created, content["text"]


def parse_message(payload: dict, *, app_id: str, tenant_key: str, scope: Scope,
                  now_ms: int, max_age_ms: int) -> Event:
    """Parse one command for a caller-selected case, without dispatching it."""
    message_id, created, text = private_text(payload, app_id=app_id, tenant_key=tenant_key,
                                             scope=scope, now_ms=now_ms, max_age_ms=max_age_ms)
    command, space, case_id = text.partition(" ")
    if command not in COMMANDS:
        raise ValueError("unknown Feishu command")
    if space and (not _identifier(case_id) or case_id != scope.case_id):
        raise PermissionError("command outside the authorized case")
    # A redelivery can carry a new event header for the same original message.
    return Event(message_id, scope, command, created)

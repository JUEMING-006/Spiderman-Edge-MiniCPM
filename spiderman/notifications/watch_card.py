"""Feishu watch cards and authenticated SDK callbacks. No database or network."""
import re
from urllib.parse import urlsplit

from .feishu_input import _identifier, _object, _timestamp

ACTIONS = ("确认处理", "申请复查")


def watch_card(title, summary, code, *, viewer=None):
    def plain(text):
        return {"tag": "plain_text", "content": text}

    card = {
        "header": {"template": "orange", "title": plain(title)},
        "elements": [
            {"tag": "div", "text": plain(summary)},
            {"tag": "action", "actions": [
                {"tag": "button", "text": plain(command),
                 "value": {"version": "watch-v1", "command": command, "code": code}}
                for command in ACTIONS]},
            {"tag": "div", "text": plain("按钮不可用时，请依次私聊发送\n" +
                                             "\n".join(f"{cmd} {code}" for cmd in ACTIONS))},
        ],
    }
    if viewer is not None:
        origin, grant = viewer
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.path not in ("", "/") or url.query or url.fragment
                or grant.closed or grant.used or grant.clock() >= grant.deadline):
            raise ValueError("invalid viewer origin or link")
        card["elements"][1]["actions"].append({
            "tag": "button", "text": plain("查看现场"), "url": f"https://{url.netloc}/#{grant.token}"})
    return card


def private_action(payload, **binding):
    return _button(payload, "watch-v1", ACTIONS, **binding)


EDGE_BUTTONS = ("开启值守", "关闭值守", "状态", "异常", "拍照", "查看现场", "结束查看")
LEGACY_ACCESS_BUTTONS = ("暂停回图", "恢复回图", "暂停连线", "恢复连线", "暂停喊话", "恢复喊话")
ACCESS_BUTTONS = LEGACY_ACCESS_BUTTONS + (
    "暂停现场回话", "恢复现场回话", "暂停待机", "恢复待机",
    "暂停网页", "恢复网页", "开启现场音频", "关闭现场音频",
    "暂停现场音频", "恢复现场音频")
AUTO_BUTTONS = ("暂停自动外发", "恢复自动外发", "停止播报", "恢复播报")
EDGE_V3_BUTTONS = EDGE_BUTTONS + (
    "语音喊话", "双向对讲", "结束通话", "全部停止", "权限设置",
    "智能巡检", "重新巡检", "取消巡检", "现场演示", "网页喊话",
    "更多", "收起", "看现场", "查看留证", "设备安全") + ACCESS_BUTTONS + AUTO_BUTTONS
INSPECTION_CONFIRM = ("确认拍摄并分析", "确认复拍并分析")


def private_control(payload, *, version="edge-v1", **binding):
    if version not in ("edge-v1", "edge-v2", "edge-v3", "inspection-v1"):
        raise ValueError("unknown menu version")
    actions = EDGE_BUTTONS
    if version == "edge-v2":
        actions += ("权限设置",) + LEGACY_ACCESS_BUTTONS
    elif version == "edge-v3":
        actions = EDGE_V3_BUTTONS
    elif version == "inspection-v1":
        actions = INSPECTION_CONFIRM + ("取消巡检", "状态", "重新巡检")
    return _button(payload, version, actions, **binding)


def _button(payload, version, actions, *, app_id, tenant_key, scope, now_ms, max_age_ms):
    header = _object(payload, "header")
    event = _object(payload, "event")
    operator = _object(event, "operator")
    context = _object(event, "context")
    action = _object(event, "action")
    value = _object(action, "value")
    mid = context.get("open_message_id")
    created = _timestamp(header.get("create_time"))
    # Card callbacks can carry Unix microseconds. Keep millisecond events
    # and replay clocks unchanged, and never substitute the receipt time.
    if 10**15 <= created < 10**16:
        created //= 1000
    if (payload.get("schema") != "2.0" or header.get("event_type") != "card.action.trigger"
            or not _identifier(header.get("event_id")) or not _identifier(mid)
            or not created <= now_ms < created + max_age_ms):
        raise ValueError("invalid or expired callback")
    if (header.get("app_id") != app_id or header.get("tenant_key") != tenant_key
            or operator.get("tenant_key") != tenant_key or operator.get("open_id") != scope.actor
            or scope.chat_type != "p2p" or context.get("open_chat_id") != scope.chat_id):
        raise PermissionError("callback outside bound chat")
    if (action.get("tag") != "button" or set(value) != {"version", "code", "command"}
            or value["version"] != version or value["command"] not in actions
            or not _identifier(value["code"])):
        raise ValueError("invalid action")
    return mid, created, value["command"], value["code"]


# Automatic-inspection event actions use a separate card version. They never
# share button values, status cards, or callback validation with watch-v1 or
# the edge-v1/v2/v3 menus.
EVENT_VERSION = "event-v1"
EVENT_ACTIONS = ("我来处理", "申请复查", "停止播报", "查看状态", "已核实", "误报")
_EVENT_ID = re.compile(r"EV-[0-9a-f]{8}\Z")


def _event_id(value):
    return isinstance(value, str) and _EVENT_ID.fullmatch(value) is not None


def event_card(summary, code, event_id, actions=EVENT_ACTIONS):
    """Build a bound event-v1 card. Only fixed action names are accepted."""
    def plain(text):
        return {"tag": "plain_text", "content": text}

    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("missing event summary")
    if not _identifier(code) or not _event_id(event_id):
        raise ValueError("invalid event card binding")
    if isinstance(actions, str):
        raise ValueError("invalid event actions")
    try:
        actions = tuple(actions)
    except TypeError:
        raise ValueError("invalid event actions") from None
    if (not actions or len(set(actions)) != len(actions)
            or any(command not in EVENT_ACTIONS for command in actions)):
        raise ValueError("invalid event actions")
    buttons = [
        {"tag": "button", "text": plain(command),
         "value": {"version": EVENT_VERSION, "code": code,
                   "command": command, "event": event_id}}
        for command in actions
    ]
    return {
        "config": {"update_multi": True, "enable_forward": False},
        "header": {
            "template": "orange",
            "title": plain("疑似火焰 · 待核实"),
        },
        "elements": [
            {"tag": "div", "text": plain(summary)},
            *({"tag": "action", "actions": buttons[i:i + 3]}
              for i in range(0, len(buttons), 3)),
            {"tag": "div", "text": plain("仅操作本次事件。模型观察和处理登记均不自动解除预警。")},
        ],
    }


def private_event_control(payload, *, now_ms, app_id, tenant_key, scope, max_age_ms,
                          event, message_id, code):
    """Validate one event-v1 callback bound to its card, message, code and event."""
    if (type(now_ms) is not int or now_ms < 0
            or type(max_age_ms) is not int or max_age_ms <= 0
            or not _identifier(message_id) or not _identifier(code)
            or not _event_id(event)):
        raise ValueError("invalid event callback binding")
    header = _object(payload, "header")
    body = _object(payload, "event")
    operator = _object(body, "operator")
    context = _object(body, "context")
    action = _object(body, "action")
    value = _object(action, "value")
    mid = context.get("open_message_id")
    created = _timestamp(header.get("create_time"))
    if 10**15 <= created < 10**16:
        created //= 1000
    if (payload.get("schema") != "2.0" or header.get("event_type") != "card.action.trigger"
            or not _identifier(header.get("event_id")) or not _identifier(mid)
            or not created <= now_ms < created + max_age_ms):
        raise ValueError("invalid or expired event callback")
    if (header.get("app_id") != app_id or header.get("tenant_key") != tenant_key
            or operator.get("tenant_key") != tenant_key or operator.get("open_id") != scope.actor
            or scope.chat_type != "p2p" or context.get("open_chat_id") != scope.chat_id):
        raise PermissionError("event callback outside bound chat")
    if (action.get("tag") != "button"
            or set(value) != {"version", "code", "command", "event"}
            or value["version"] != EVENT_VERSION
            or value["command"] not in EVENT_ACTIONS
            or not _identifier(value["code"]) or not _event_id(value["event"])):
        raise ValueError("invalid event action")
    if mid != message_id or value["code"] != code or value["event"] != event:
        raise ValueError("event action does not match this card")
    return mid, created, value["command"], value["code"], value["event"]


# Local incident history uses its own card version and fixed navigation actions.
# The visible summary stays short; record IDs live only in button values.
HISTORY_VERSION = "history-v1"
HISTORY_ACTIONS = ("查看", "上一条", "下一条", "返回列表", "返回状态")
_HISTORY_RECORD = re.compile(r"INC-[0-9a-f]{8}\Z")


def _history_record(value):
    return isinstance(value, str) and _HISTORY_RECORD.fullmatch(value) is not None


def history_card(summary, code, buttons, *, title="本地留证"):
    """Build a bound history-v1 card with clickable record navigation."""
    def plain(text):
        return {"tag": "plain_text", "content": text}

    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("missing history summary")
    if not _identifier(code):
        raise ValueError("invalid history card code")
    if isinstance(buttons, (str, bytes)):
        raise ValueError("invalid history buttons")
    try:
        buttons = tuple(buttons)
    except TypeError:
        raise ValueError("invalid history buttons") from None
    if not buttons:
        raise ValueError("missing history buttons")
    rendered = []
    seen = set()
    for item in buttons:
        if not isinstance(item, (tuple, list)) or len(item) != 3:
            raise ValueError("invalid history button")
        label, command, record = item
        if (not isinstance(label, str) or not label.strip()
                or command not in HISTORY_ACTIONS):
            raise ValueError("invalid history button")
        if command in ("查看", "上一条", "下一条"):
            if not _history_record(record):
                raise ValueError("invalid history record")
        elif record != "":
            raise ValueError("history navigation must not carry a record")
        key = (command, record)
        if key in seen:
            raise ValueError("duplicate history button")
        seen.add(key)
        rendered.append({
            "tag": "button", "text": plain(label),
            "value": {"version": HISTORY_VERSION, "code": code,
                      "command": command, "record": record},
        })
    return {
        "config": {"update_multi": True, "enable_forward": False},
        "header": {"template": "blue", "title": plain(title)},
        "elements": [
            {"tag": "div", "text": plain(summary)},
            *({"tag": "action", "actions": rendered[i:i + 3]}
              for i in range(0, len(rendered), 3)),
            {"tag": "div", "text": plain("仅查看本地留证，不取景、不发图、不调用模型。")},
        ],
    }


def private_history_control(payload, *, now_ms, app_id, tenant_key, scope, max_age_ms,
                            message_id, code, records):
    """Validate one history-v1 callback bound to its card, code and record set."""
    if (type(now_ms) is not int or now_ms < 0
            or type(max_age_ms) is not int or max_age_ms <= 0
            or not _identifier(message_id) or not _identifier(code)):
        raise ValueError("invalid history callback binding")
    allowed = tuple(item for item in records if _history_record(item))
    header = _object(payload, "header")
    body = _object(payload, "event")
    operator = _object(body, "operator")
    context = _object(body, "context")
    action = _object(body, "action")
    value = _object(action, "value")
    mid = context.get("open_message_id")
    created = _timestamp(header.get("create_time"))
    if 10**15 <= created < 10**16:
        created //= 1000
    if (payload.get("schema") != "2.0" or header.get("event_type") != "card.action.trigger"
            or not _identifier(header.get("event_id")) or not _identifier(mid)
            or not created <= now_ms < created + max_age_ms):
        raise ValueError("invalid or expired history callback")
    if (header.get("app_id") != app_id or header.get("tenant_key") != tenant_key
            or operator.get("tenant_key") != tenant_key or operator.get("open_id") != scope.actor
            or scope.chat_type != "p2p" or context.get("open_chat_id") != scope.chat_id):
        raise PermissionError("history callback outside bound chat")
    if (action.get("tag") != "button"
            or set(value) != {"version", "code", "command", "record"}
            or value["version"] != HISTORY_VERSION
            or value["command"] not in HISTORY_ACTIONS
            or not _identifier(value["code"])):
        raise ValueError("invalid history action")
    record = value["record"]
    if value["command"] in ("查看", "上一条", "下一条"):
        if not _history_record(record) or record not in allowed:
            raise ValueError("history record does not match this card")
    elif record != "":
        raise ValueError("history navigation must not carry a record")
    if mid != message_id or value["code"] != code:
        raise ValueError("history action does not match this card")
    return mid, created, value["command"], value["code"], record

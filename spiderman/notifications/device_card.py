"""Private Feishu device-security cards and callback validation.

The module is deliberately pure. It does not touch a network, database,
camera, microphone or model. The trusted receiver must authenticate the
Feishu event and supply its own app, tenant, exact Scope, clock and card
binding. Device tokens and management secrets are never accepted by this
module.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import re
import textwrap

from .feishu_input import _identifier, _object, _timestamp


DEVICE_VERSION = "device-v1"
DEVICE_ACTIONS = (
    "智能分析", "查看分析", "返回详情", "开启提醒", "关闭提醒",
    "添加电脑",
    "刷新状态",
    "选择设备",
    "立即检查",
    "移除电脑",
    "确认移除",
    "取消移除",
    "上一页",
    "下一页",
    "返回列表", "返回菜单", "允许接入",
)
DEVICE_PAGE_SIZE = 5
MAX_DEVICE_ROWS = 200
MAX_LABEL_CHARS = 32
MAX_NOTE_CHARS = 240

_GLOBAL_ACTIONS = frozenset({
    "添加电脑", "刷新状态", "上一页", "下一页", "返回列表", "返回菜单", "允许接入",
})
_DEVICE_ACTIONS = frozenset({
    "智能分析", "查看分析", "返回详情", "开启提醒", "关闭提醒",
    "选择设备", "立即检查", "移除电脑", "确认移除", "取消移除",
})
_DEVICE_ID = re.compile(r"(?:pc|win)-[0-9a-f]{8}\Z")
_CARD_CODE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_BEIJING = timezone(timedelta(hours=8))

_STATUS_TEXT = {
    "online": "在线",
    "offline": "离线",
    "unknown": "状态未知",
    "direct": "直查",
}
_FINDING_TEXT = {
    "never": "尚未检查",
    "pending": "正在检查，等待电脑回传",
    "clean": "规则检查未见异常",
    "unknown": "部分项目未能采集，待核实",
    "timeout": "检查超时，结果未知",
}
_DIRECT_ERROR_TEXT = {
    "denied": "权限不足或未获授权",
    "identity": "身份或证书校验失败",
    "unreachable": "无法连接电脑，结果未知",
    "invalid": "返回数据无效，结果未知",
}
_BUTTON_TEXT = {
    "选择设备": "详情", "返回详情": "详情", "立即检查": "检查",
    "智能分析": "分析", "查看分析": "结果", "刷新状态": "刷新",
    "开启提醒": "订阅", "关闭提醒": "退订", "返回列表": "列表",
    "移除电脑": "移除", "确认移除": "确认", "取消移除": "取消",
    "添加电脑": "添加", "允许接入": "允许", "返回菜单": "菜单",
    "上一页": "上页", "下一页": "下页",
}
_PAIRING_NOTE = "只允许自己正在操作的电脑。"


@dataclass(frozen=True)
class DeviceRow:
    """One controller-sanitized device summary for card rendering."""

    device_id: str
    label: str
    status: str = "unknown"
    last_heartbeat_ms: int = 0
    last_check_ms: int = 0
    finding: str = "never"
    finding_count: int = 0
    note: str = ""
    readings: tuple[str, ...] = ()
    level: str = ""
    details: str = ""
    advice: str = ""
    explanation: str = ""
    alerts: bool = False
    fresh: bool = False
    direct: bool = False
    error: str = ""
    expired: bool = False


@dataclass(frozen=True)
class DeviceView:
    """One page of the device card, including its inert expired state."""

    kind: str
    rows: tuple = ()
    selected: DeviceRow | None = None
    page: int = 0
    candidate: str = ""
    pairing_expires_ms: int = 0
    approved: bool = False
    updated_ms: int = 0

    @property
    def pages(self):
        return max(1, (len(self.rows) + DEVICE_PAGE_SIZE - 1) // DEVICE_PAGE_SIZE)

    @classmethod
    def list_view(cls, rows=(), *, page=0, updated_ms=0):
        if rows is None or isinstance(rows, (str, bytes)):
            raise ValueError("invalid device rows")
        try:
            rows = tuple(rows)
        except TypeError:
            raise ValueError("invalid device rows") from None
        return cls("list", rows=rows, page=page, updated_ms=updated_ms)

    @classmethod
    def detail_view(cls, device, *, updated_ms=0):
        return cls("detail", selected=device, updated_ms=updated_ms)

    @classmethod
    def pairing_view(cls, expires_at_ms, *, candidate="", approved=False, updated_ms=0):
        return cls(
            "pairing",
            candidate=candidate,
            pairing_expires_ms=expires_at_ms,
            approved=approved,
            updated_ms=updated_ms,
        )

    @classmethod
    def confirm_view(cls, device, *, updated_ms=0):
        return cls("confirm_remove", selected=device, updated_ms=updated_ms)


@dataclass(frozen=True)
class DeviceCallback:
    """One fully bound device-card action from the authenticated SDK."""

    message_id: str
    event_id: str
    created_ms: int
    command: str
    device_id: str
    code: str
    revision: int


def _plain(text):
    return {"tag": "plain_text", "content": text}


def _note(text):
    return {"tag": "note", "elements": [_plain(text)]}


def _heading(title):
    # Only internal headings, counts and formatted times. Labels, evidence
    # and model output always use plain text, including in short fields.
    return {"tag": "div", "text": {"tag": "lark_md", "content": f"**{title}**"}}


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _clean_text(value, error, limit):
    if not isinstance(value, str):
        raise ValueError(error)
    clean = "".join(char if char.isprintable() else " " for char in value)
    clean = " ".join(clean.split())
    if len(clean) > limit:
        return clean[:limit - 1] + "…"
    return clean


def device_label(value):
    return _clean_text(value, "invalid device label", MAX_LABEL_CHARS) or "未命名电脑"


def _safe_note(value):
    return _clean_text(value, "invalid device note", MAX_NOTE_CHARS)


def _wrap_plain(text, width=52):
    lines = textwrap.wrap(
        text,
        width=width,
        break_long_words=True,
        break_on_hyphens=False,
    )
    return "\n".join(lines) if lines else ""


def _format_time(value, pattern="%m-%d %H:%M:%S"):
    if not _nonnegative_int(value):
        raise ValueError("invalid timestamp")
    if value == 0:
        return "未记录"
    try:
        return datetime.fromtimestamp(value / 1000, tz=_BEIJING).strftime(
            pattern)
    except (OverflowError, OSError, ValueError):
        raise ValueError("invalid timestamp") from None


def _format_short_time(value):
    return _format_time(value, "%m-%d %H:%M")


def _validate_row(row):
    if not isinstance(row, DeviceRow):
        raise ValueError("invalid device row")
    if not isinstance(row.device_id, str) or not _DEVICE_ID.fullmatch(row.device_id):
        raise ValueError("invalid device id")
    if type(row.direct) is not bool:
        raise ValueError("invalid device source")
    if row.direct != row.device_id.startswith("win-"):
        raise ValueError("invalid direct device")
    device_label(row.label)
    _safe_note(row.note)
    if (not isinstance(row.readings, tuple) or len(row.readings) not in (0, 1, 5)
            or not all(isinstance(value, str) and len(value) <= 600 for value in (
                *row.readings, row.level, row.details, row.advice, row.explanation))):
        raise ValueError("invalid device detail")
    if type(row.alerts) is not bool or type(row.fresh) is not bool:
        raise ValueError("invalid device switches")
    if row.status not in _STATUS_TEXT:
        raise ValueError("invalid device status")
    if type(row.expired) is not bool:
        raise ValueError("invalid device expiry")
    if row.error not in ("", *_DIRECT_ERROR_TEXT):
        raise ValueError("invalid device error")
    if row.direct:
        if (row.status != "direct" or row.last_heartbeat_ms != 0
                or row.alerts or row.explanation):
            raise ValueError("invalid direct device fields")
        if row.finding == "events":
            raise ValueError("invalid direct device finding")
    elif row.status == "direct" or row.error or row.expired:
        raise ValueError("unexpected direct device fields")
    if row.finding not in _FINDING_TEXT and row.finding != "events":
        raise ValueError("invalid device finding")
    if not _nonnegative_int(row.last_heartbeat_ms):
        raise ValueError("invalid heartbeat timestamp")
    if not _nonnegative_int(row.last_check_ms):
        raise ValueError("invalid check timestamp")
    if (not _nonnegative_int(row.finding_count)
            or row.finding_count > 9999):
        raise ValueError("invalid finding count")


def _normalize_rows(rows):
    if rows is None or isinstance(rows, (str, bytes)):
        raise ValueError("invalid device rows")
    try:
        rows = tuple(rows)
    except TypeError:
        raise ValueError("invalid device rows") from None
    if len(rows) > MAX_DEVICE_ROWS:
        raise ValueError("too many device rows")
    seen = set()
    for row in rows:
        _validate_row(row)
        if row.device_id in seen:
            raise ValueError("duplicate device id")
        seen.add(row.device_id)
    return tuple(sorted(
        rows,
        key=lambda row: (device_label(row.label).casefold(), row.device_id),
    ))


def _normalize_view(view):
    if not isinstance(view, DeviceView):
        raise ValueError("invalid device view")
    if view.kind not in ("list", "detail", "analysis", "pairing", "confirm_remove", "expired"):
        raise ValueError("unknown device view")
    if not _nonnegative_int(view.updated_ms):
        raise ValueError("invalid update timestamp")
    rows = _normalize_rows(view.rows)

    if view.kind in ("list", "expired"):
        if view.kind == "expired" and rows:
            raise ValueError("expired page cannot display devices")
        if (view.selected is not None or view.candidate
                or view.pairing_expires_ms != 0 or view.approved):
            raise ValueError("list view has unexpected fields")
        if not _nonnegative_int(view.page):
            raise ValueError("invalid device page")
        view = replace(view, rows=rows)
        if view.page >= view.pages:
            raise ValueError("device page out of range")
        return view

    if rows or type(view.page) is not int or view.page != 0:
        raise ValueError("non-list view has unexpected rows or page")

    if view.kind in ("detail", "analysis", "confirm_remove"):
        if (view.selected is None or view.candidate
                or view.pairing_expires_ms != 0 or view.approved):
            raise ValueError("device view has unexpected fields")
        _validate_row(view.selected)
        if view.kind == "analysis" and not view.selected.explanation:
            raise ValueError("analysis page requires a result")
        return view

    if (view.selected is not None
            or not isinstance(view.candidate, str)
            or (view.candidate and not re.fullmatch(r"电脑-[A-F0-9]{10}", view.candidate))
            or type(view.approved) is not bool or (view.approved and not view.candidate)
            or not _nonnegative_int(view.pairing_expires_ms)
            or view.pairing_expires_ms == 0):
        raise ValueError("invalid pairing view")
    _format_time(view.pairing_expires_ms)
    return view


def _finding_text(row):
    if row.finding == "events":
        return (f"{row.finding_count} 项待核实" if row.finding_count
                else "发现待核实项")
    return _FINDING_TEXT[row.finding]


def _needs_attention(row):
    if row.direct:
        return bool(
            row.error
            or row.expired
            or row.finding == "unknown"
            or (row.last_check_ms and not row.fresh)
        )
    return bool(
        row.status in ("offline", "unknown")
        or row.finding in ("events", "unknown", "timeout")
        or row.finding_count
    )


def _metric_block(caption, cells=()):
    block = {
        "tag": "div",
        "text": _plain(_wrap_plain(caption)),
    }
    if cells:
        block["fields"] = [
            {"is_short": True, "text": _plain(cell)}
            for cell in cells
        ]
    return block


def _direct_list_summary(row):
    if len(row.readings) != 5:
        return ""
    return _wrap_plain(" · ".join(row.readings[1:4]))


def _row_text(row):
    label = device_label(row.label)
    if row.direct:
        lines = [
            label,
            _direct_state(row),
        ]
        summary = _direct_list_summary(row)
        if summary:
            lines.append(summary)
        return "\n".join(lines)
    status = _STATUS_TEXT[row.status]
    finding = _finding_text(row)
    if row.last_check_ms and not row.fresh and row.finding in ("events", "clean", "unknown"):
        finding = "上次检查：" + finding
    if row.alerts:
        status += " · 提醒已开"
    return f"{label} · {status}\n{finding}"


def _direct_state(row, *, detail=False):
    stamp = _format_short_time(row.last_check_ms) if row.last_check_ms else ""
    if row.error:
        parts = ["检查失败：" + _DIRECT_ERROR_TEXT[row.error]]
        if stamp:
            parts.append("上次成功 " + stamp)
        if row.expired:
            parts.append("已过期")
        return "\n".join(parts)
    if row.last_check_ms:
        if row.expired:
            return f"上次检查已过期\n检查于 {stamp}"
        if row.finding == "unknown":
            return f"部分指标未获取，待核实\n检查于 {stamp}"
        if detail:
            return f"最近检查成功\n检查于 {stamp}"
        return f"最近检查 {stamp}"
    if row.finding == "unknown":
        return "指标未知，待核实"
    return "尚未检查"


def _list_summary(rows, attention):
    if not rows:
        return "还没有电脑\n完成授权后，这里会显示电脑状态。"
    summary = f"{len(rows)} 台电脑"
    if attention:
        summary += f" · {attention} 台需关注"
    return summary


def _row_actions(row):
    if row.direct:
        return [
            ("选择设备", row.device_id),
            ("立即检查", row.device_id),
            ("移除电脑", row.device_id),
        ]
    actions = [("选择设备", row.device_id)]
    if row.status == "online" and row.finding != "pending":
        actions.append(("立即检查", row.device_id))
    actions.append(("移除电脑", row.device_id))
    return actions


def _ordered_actions(view):
    """Return the exact actions rendered for this normalized view."""

    if view.kind == "expired":
        return ()
    if view.kind == "analysis":
        return (("返回详情", view.selected.device_id), ("返回列表", ""))
    if view.kind == "list":
        start = view.page * DEVICE_PAGE_SIZE
        visible = view.rows[start:start + DEVICE_PAGE_SIZE]
        actions = []
        for row in visible:
            actions.extend(_row_actions(row))
        actions.extend((("添加电脑", ""), ("刷新状态", ""), ("返回菜单", "")))
        if view.pages > 1:
            if view.page > 0:
                actions.append(("上一页", ""))
            if view.page + 1 < view.pages:
                actions.append(("下一页", ""))
        return tuple(actions)

    if view.kind == "detail":
        row = view.selected
        if row.direct:
            return (
                ("立即检查", row.device_id),
                ("刷新状态", ""),
                ("返回列表", ""),
                ("移除电脑", row.device_id),
            )
        if row.readings:
            actions = []
            if row.status == "online" and row.finding != "pending":
                actions.append(("立即检查", row.device_id))
                if row.fresh and not row.explanation and row.finding != "timeout":
                    actions.append(("智能分析", row.device_id))
            if row.explanation:
                actions.append(("查看分析", row.device_id))
            actions.append(("关闭提醒" if row.alerts else "开启提醒", row.device_id))
            return tuple(actions) + (("刷新状态", ""), ("返回列表", ""), ("移除电脑", row.device_id))
        return tuple(_row_actions(row)[1:]) + (("刷新状态", ""), ("返回列表", ""))

    if view.kind == "pairing":
        if view.candidate and not view.approved:
            return (("允许接入", ""), ("返回列表", ""))
        return (("返回列表", ""),)

    return (
        ("确认移除", view.selected.device_id),
        ("取消移除", view.selected.device_id),
    )


def _button(command, device_id, code, revision):
    button_type = {
        "立即检查": "primary",
        "确认移除": "danger",
    }.get(command)
    return {
        "tag": "button",
        **({"type": button_type} if button_type else {}),
        "text": _plain(_BUTTON_TEXT[command]),
        "value": {
            "version": DEVICE_VERSION,
            "code": code,
            "revision": revision,
            "command": command,
            "device": device_id,
        },
    }


def _action_groups(actions, code, revision, *, columns=3):
    buttons = [_button(command, device_id, code, revision)
               for command, device_id in actions]
    groups = []
    for index in range(0, len(buttons), columns):
        group = buttons[index:index + columns]
        block = {"tag": "action", "actions": group}
        if len(group) > 1:
            block["layout"] = "bisected" if len(group) == 2 else "trisection"
        groups.append(block)
    return groups


def _report_elements(row):
    historical = not row.fresh or row.finding in ("pending", "timeout")
    stamp = _format_short_time(row.last_check_ms)
    level = row.level if row.level in ("高优先级", "需关注", "未见规则异常", "信息不足") else "信息不足"
    if row.finding_count:
        level += f" · {row.finding_count} 项待核实"
    if historical:
        level = "上次检查：" + level
    blocks = [{"tag": "div", "text": _plain(level)}]
    if row.finding in ("pending", "timeout"):
        blocks.insert(0, {"tag": "div", "text": _plain(_finding_text(row))})
    elif row.note.startswith("电脑当前离线"):
        blocks.insert(0, {"tag": "div", "text": _plain("电脑离线或正忙，未发送检查")})
    if row.details:
        blocks.append({"tag": "div", "text": _plain(row.details)})
    if row.advice:
        blocks.append(_note(row.advice))
    if row.last_check_ms:
        blocks.append(_note(f"检查于 {stamp}"))
    blocks.append({"tag": "hr"})
    if len(row.readings) == 5:
        caption, *cells = row.readings
        if not row.fresh:
            caption = "上次检查：" + caption
        blocks.append(_metric_block(caption, cells))
    else:
        blocks.append(_metric_block(row.readings[0]))
    return blocks


def _detail_elements(row, actions, code, revision):
    if row.direct:
        return _direct_elements(row, actions, code, revision)
    blocks = []
    if row.readings:
        blocks.extend(_report_elements(row))
    else:
        blocks.append({"tag": "div", "text": _plain(_finding_text(row))})
        if row.note:
            blocks.append(_note(_safe_note(row.note)))
    primary = [a for a in actions if a[0] in ("立即检查", "智能分析", "查看分析")]
    other = [a for a in actions if a not in primary]
    if ("智能分析", row.device_id) in primary:
        blocks.append(_note("「分析」上传脱敏统计至 MAP，可能计费"))
    elif ("查看分析", row.device_id) in primary:
        blocks.append(_note("「结果」重看本次分析，不重复计费"))
    blocks.extend(_action_groups(primary, code, revision, columns=2))
    if row.readings:
        blocks.append(_note(("提醒已开" if row.alerts else "提醒已关") +
                            " · 订阅仅在本次连接有效\n仅报新异常，每台 5 分钟最多 1 条"))
    blocks.extend(_action_groups(other, code, revision, columns=2))
    if row.last_heartbeat_ms:
        blocks.append(_note(
            f"最近在线 {_format_short_time(row.last_heartbeat_ms)}"))
    return blocks


def _direct_elements(row, actions, code, revision):
    blocks = [
        _heading("检查状态"),
        {"tag": "div", "text": _plain(_direct_state(row, detail=True))},
    ]
    if row.error:
        blocks.append(_note("连接失败可点「检查」重试"))
    elif not row.last_check_ms:
        blocks.append(_note("点「检查」获取电脑读数"))
    blocks.append({"tag": "hr"})
    if len(row.readings) == 5:
        caption = (
            "上次读数"
            if not row.fresh or row.error or row.expired
            else row.readings[0] or "电脑读数"
        )
        blocks.append(_metric_block(caption, row.readings[1:]))
    elif row.last_check_ms:
        blocks.append(_note("暂无缓存指标，点「检查」获取。"))
    if row.note:
        note = _safe_note(row.note)
        if not (row.expired and "过期" in note):
            blocks.append(_note(_wrap_plain(note)))
    primary = [a for a in actions if a[0] == "立即检查"]
    other = [a for a in actions if a not in primary]
    blocks.extend(_action_groups(primary, code, revision, columns=2))
    blocks.extend(_action_groups(other, code, revision, columns=3))
    return blocks


def device_allowed_actions(view):
    """Return the exact (command, device_id) set bound to a card view."""

    return frozenset(_ordered_actions(_normalize_view(view)))


def _analysis_elements(row):
    blocks = [_note(f"{device_label(row.label)} · {_format_time(row.last_check_ms)}")]
    # Only these locally assigned headings can be styled. Model values stay plain.
    summary, *parts = row.explanation.splitlines() or ["分析未完成"]
    blocks.append({"tag": "div", "text": _plain(summary)})
    headings = ("可能原因", "建议核对", "仍需确认")
    for part in parts:
        prefix, sep, value = part.partition(" · ")
        if sep and prefix in headings:
            blocks.append({"tag": "div", "text": _plain(prefix)})
            part = value
        blocks.append({"tag": "div", "text": _plain(part)})
    blocks.extend(({"tag": "hr"}, _note("仅供参考 · 3 分钟后自动收起")))
    return blocks


def device_card(view, *, code, revision):
    """Build one bound device-security card without any Feishu I/O."""

    if (not isinstance(code, str) or not _CARD_CODE.fullmatch(code)
            or not _nonnegative_int(revision)):
        raise ValueError("invalid device card binding")
    normalized = _normalize_view(view)
    actions = _ordered_actions(normalized)
    if normalized.kind == "expired":
        return {
            "config": {"update_multi": True, "enable_forward": False},
            "elements": [{"tag": "div", "text": _plain("已收起，发「状态」重开")}],
        }
    if not actions:
        raise ValueError("device card has no actions")

    elements = []
    if normalized.kind == "list":
        title = "工作室电脑安全"
        start = normalized.page * DEVICE_PAGE_SIZE
        visible = normalized.rows[start:start + DEVICE_PAGE_SIZE]
        attention = sum(_needs_attention(row) for row in normalized.rows)
        template = "orange" if attention else "blue"
        elements.append({
            "tag": "div",
            "text": _plain(_list_summary(normalized.rows, attention)),
        })
        if normalized.pages > 1:
            elements.append(_note(
                f"第 {normalized.page + 1}/{normalized.pages} 页"
            ))
        for row in visible:
            elements.append({"tag": "hr"})
            elements.append({
                "tag": "div",
                "text": _plain(_row_text(row)),
            })
            elements.extend(_action_groups(_row_actions(row), code, revision))
        global_actions = [a for a in actions if not a[1]]
        if visible:
            elements.append({"tag": "hr"})
        elements.extend(_action_groups(global_actions, code, revision))

    elif normalized.kind == "analysis":
        title, template = "MiniCPM 分析", "blue"
        elements.extend(_analysis_elements(normalized.selected))
        elements.extend(_action_groups(actions, code, revision, columns=2))

    elif normalized.kind == "detail":
        row = normalized.selected
        title = device_label(row.label)
        template = {"需关注": "orange", "高优先级": "red"}.get(row.level, "blue")
        if row.direct:
            template = "orange" if _needs_attention(row) else "blue"

        elements.extend(_detail_elements(row, actions, code, revision))

    elif normalized.kind == "pairing":
        title = "添加电脑"
        template = "blue"
        if normalized.approved:
            instructions = "新电脑已允许\n等待电脑完成连接…"
        elif normalized.candidate:
            instructions = ("新电脑请求接入\n"
                            "核对电脑窗口的名称，确认一致后点「允许」。")
        else:
            instructions = ("等待电脑连接\n"
                            "请在电脑上完成接入授权。\n"
                            "找到电脑后，这张卡片会自动更新。")
        elements.append({"tag": "div", "text": _plain(
            instructions +
            f"\n有效期至 {_format_short_time(normalized.pairing_expires_ms)}")})
        if normalized.candidate:
            elements.append({
                "tag": "div",
                "text": _plain(normalized.candidate),
            })
        elements.extend(_action_groups(actions, code, revision))
        elements.append({"tag": "div", "text": _plain(_PAIRING_NOTE)})

    else:
        title = "确认移除电脑"
        template = "red"
        selected = normalized.selected
        name = device_label(selected.label)
        if selected.direct:
            elements.extend((
                {"tag": "div", "text": _plain(
                    f"确认移除 {name}？\n"
                    "移除后需要重新授权才能再查。")},
                _note("电脑端授权需另行撤销。\n"
                      "60 秒后自动收起，超时不会移除电脑。"),
                *_action_groups(actions, code, revision),
            ))
        else:
            elements.extend((
                {"tag": "div", "text": _plain(
                    f"确认移除 {name}？\n"
                    "移除后设备令牌立即失效，需要重新配对。")},
                _note("60 秒后自动收起，超时不会移除电脑。"),
                *_action_groups(actions, code, revision),
            ))

    return {
        "config": {"update_multi": True, "enable_forward": False},
        "header": {"template": template, "title": _plain(title)},
        "elements": elements,
    }


def _normalize_allowed_actions(allowed_actions):
    if isinstance(allowed_actions, (str, bytes)):
        raise ValueError("invalid device actions")
    try:
        items = tuple(allowed_actions)
    except TypeError:
        raise ValueError("invalid device actions") from None
    if not items:
        raise ValueError("missing device actions")
    normalized = set()
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError("invalid device action")
        command, device_id = item
        if not isinstance(command, str) or command not in DEVICE_ACTIONS:
            raise ValueError("invalid device command")
        if not isinstance(device_id, str):
            raise ValueError("invalid device id")
        if command in _GLOBAL_ACTIONS:
            if device_id != "":
                raise ValueError("global device action carries a device")
        elif not _DEVICE_ID.fullmatch(device_id):
            raise ValueError("device action is missing a device id")
        normalized.add((command, device_id))
    return frozenset(normalized)


def private_device_control(
    payload,
    *,
    now_ms,
    app_id,
    tenant_key,
    scope,
    max_age_ms,
    message_id,
    code,
    revision,
    allowed_actions,
):
    """Validate one device-v1 callback bound to message, code and revision."""

    actor = getattr(scope, "actor", None)
    chat_id = getattr(scope, "chat_id", None)
    chat_type = getattr(scope, "chat_type", None)
    if (type(now_ms) is not int or now_ms < 0
            or type(max_age_ms) is not int or max_age_ms <= 0
            or not _identifier(app_id) or not _identifier(tenant_key)
            or not _identifier(message_id)
            or not isinstance(code, str) or not _CARD_CODE.fullmatch(code)
            or not _nonnegative_int(revision)
            or not _identifier(actor) or not _identifier(chat_id)
            or chat_type not in ("p2p", "group")):
        raise ValueError("invalid device callback binding")
    allowed = _normalize_allowed_actions(allowed_actions)
    if not isinstance(payload, dict):
        raise ValueError("invalid device callback")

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
    if (payload.get("schema") != "2.0"
            or header.get("event_type") != "card.action.trigger"
            or not _identifier(header.get("event_id"))
            or not _identifier(mid)
            or not created <= now_ms < created + max_age_ms):
        raise ValueError("invalid or expired device callback")
    if (header.get("app_id") != app_id
            or header.get("tenant_key") != tenant_key
            or operator.get("tenant_key") != tenant_key
            or operator.get("open_id") != actor
            or chat_type != "p2p"
            or context.get("open_chat_id") != chat_id):
        raise PermissionError("device callback outside bound chat")

    if (action.get("tag") != "button"
            or set(value) != {"version", "code", "revision",
                              "command", "device"}):
        raise ValueError("invalid device action")
    command = value["command"]
    device_id = value["device"]
    if (value["version"] != DEVICE_VERSION
            or not isinstance(value["code"], str)
            or not _CARD_CODE.fullmatch(value["code"])
            or not _nonnegative_int(value["revision"])
            or not isinstance(command, str) or command not in DEVICE_ACTIONS
            or not isinstance(device_id, str)):
        raise ValueError("invalid device action")
    if command in _GLOBAL_ACTIONS:
        if device_id != "":
            raise ValueError("global device action carries a device")
    elif not _DEVICE_ID.fullmatch(device_id):
        raise ValueError("device action is missing a device id")
    if (command, device_id) not in allowed:
        raise ValueError("device action outside current card")
    if (mid != message_id or value["code"] != code
            or value["revision"] != revision):
        raise ValueError("device action does not match this card")

    return DeviceCallback(
        message_id=mid,
        event_id=header["event_id"],
        created_ms=created,
        command=command,
        device_id=device_id,
        code=code,
        revision=revision,
    )

"""Bounded private local incident archive (incident-v1).

Consumes already verified camera samples without opening a second camera.
Disk work runs on one bounded background writer; alarm delivery never waits
for archive writes. Images are stored only with explicit local retention
consent and only for frames that pass the people/visibility gates.
"""
from collections import deque
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from queue import Full, Queue

VERSION = "incident-v1"
MAX_AGE_MS = 24 * 60 * 60 * 1000
MAX_EVENTS = 100
MAX_BYTES = 50 * 1024 * 1024
PRE_WINDOW_MS = 2000
PRE_INTERVAL_MS = 500
PRE_MAX_FRAMES = 4
PRE_MAX_BYTES = 2 * 1024 * 1024
MIN_VALID_MS = 1577836800000   # 2020-01-01 UTC
MAX_VALID_MS = 4102444800000   # 2100-01-01 UTC
JPEG_MAX_BYTES = 2 * 1024 * 1024

DELIVERY_CHANNELS = (
    "record", "feishu_text", "feishu_card", "feishu_photo", "map_analysis",
    "safe_recapture", "recapture", "recapture_map", "voice",
)
_FEISHU_CHANNELS = ("feishu_text", "feishu_card", "feishu_photo", "recapture")
_MAP_CHANNELS = ("map_analysis", "safe_recapture", "recapture_map")
HUMAN_ACTIONS = ("我来处理", "申请复查", "停止播报", "已核实", "误报")
_RECORD_ID = re.compile(r"INC-[0-9a-f]{8}\Z")
_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_SAFE_REF = re.compile(r"[A-Za-z0-9_.:-]{1,16}\Z")
_DELIVERY_STATUS = {
    "record": ("queued", "written", "failed"),
    "feishu": ("not_attempted", "blocked", "attempted", "accepted", "failed", "unknown"),
    "map": ("not_attempted", "blocked", "attempted", "returned", "failed", "unknown"),
    "voice": ("not_attempted", "blocked", "attempted", "played", "not_played", "failed", "unknown"),
}
_TERMINAL_DELIVERY = frozenset({
    "written", "failed", "accepted", "returned", "unknown", "played", "not_played",
})
MISSING_LABELS = {
    "images_not_authorized": "未授权本地留图",
    "people_or_visibility_gate": "人员或可见性未通过",
    "recovery_people_or_visibility": "恢复画面人员或可见性未通过",
    "queue_full": "写入队列已满",
    "jpeg_unavailable": "图像不可用",
}
DELIVERY_LABELS = {
    "record": "本地记录",
    "feishu_text": "飞书文字",
    "feishu_card": "飞书卡片",
    "feishu_photo": "飞书图片",
    "map_analysis": "MAP 分析",
    "safe_recapture": "安全补采分析",
    "recapture": "复拍图片",
    "recapture_map": "复拍 MAP",
    "voice": "本地语音",
}
DELIVERY_STATUS_LABELS = {
    "queued": "待写入",
    "written": "已写入",
    "failed": "失败",
    "not_attempted": "未发起",
    "blocked": "已拦截",
    "attempted": "已尝试",
    "accepted": "平台已受理",
    "returned": "模型已返回",
    "unknown": "结果未知",
    "played": "已播报（未核实出声）",
    "not_played": "未播报",
}
DETAIL_LABELS = {
    "images_not_authorized": "未授权本地留图",
    "people_or_visibility_gate": "人员或可见性未通过",
    "recovery_people_or_visibility": "恢复画面人员或可见性未通过",
    "privacy": "隐私模式",
    "not_armed": "未设防",
    "offline": "离线",
    "expired_or_revoked": "已过期或撤权",
    "frame_stale": "画面过期",
    "frame_time_future": "时间回拨",
    "invalid_frame_time": "时间无效",
    "photo_permission_missing": "缺少回图授权",
    "capture_not_granted": "未授权事件抓拍",
    "feishu_not_granted_or_paused": "未授权或已暂停飞书图",
    "map_not_granted_or_paused": "未授权或已暂停 MAP",
    "map_key_missing": "缺少有效 MAP 密钥",
    "recapture_not_granted_or_paused": "未授权或已暂停复拍",
    "recapture_map_not_granted_or_paused": "未授权或已暂停复拍 MAP",
    "voice_not_granted_or_paused": "未授权或已暂停播报",
    "people_present": "画面有人员",
    "people_not_clear": "人员未清零",
    "person_candidate": "出现人形候选",
    "people_detection_unavailable": "人员检测不可用",
    "people_unknown": "人员状态未知",
    "stable_people_not_zero": "稳定人数未归零",
    "occluded": "画面遮挡",
    "source_mismatch": "来源不符",
    "other_task_active": "其他任务占用",
    "not_permitted": "未获本轮许可",
    "not_claimed": "未领取",
    "not_started": "未启动",
    "no_event_photo": "无事件图片",
    "photo_already_taken": "同路已领取",
    "photo_in_flight": "同路在途",
    "wrong_photo_channel": "通道不匹配",
    "event_closed": "事件已关闭",
    "event_revoked": "事件已撤销",
    "not_recovered": "尚未消退",
    "recapture_wait": "未到复拍等待时间",
    "recapture_unavailable": "复拍不可用",
    "denied": "已拦截",
    "timeout": "超时",
    "expired": "结果过期",
    "invalid_response": "结果无效",
    "permission": "权限错误",
    "observed": "已返回",
    "platform_accepted": "平台已受理",
    "platform_failed": "平台失败",
    "platform_unknown": "平台结果未知",
    "queue_full": "队列已满",
    "card_preferred": "已由事件卡片替代",
    "card_fallback": "卡片失败改用文字",
    "played_unverified": "已提交播放，未核实出声",
    "muted_busy_or_failed": "静音、忙或播放失败",
    "outgoing_paused": "自动外发已暂停",
    "authorization_changed": "授权已变化",
    "closed": "值守已关闭",
    "recovery_failed": "恢复失败",
    "camera_open_failed": "重开相机失败",
    "frame_read_failed": "取帧失败",
    "frame_invalid": "新帧无效",
    "watch_start_failed": "重新校准失败",
    "release_failed": "释放相机失败",
    "analysis_timeout": "分析超时",
    "no_delivery": "无投递通道",
    "not_attempted": "未发起",
    "pending": "已尝试",
    "skipped": "已拦截",
}


def _valid_time(value):
    return type(value) is int and MIN_VALID_MS <= value <= MAX_VALID_MS


def _stamp(value):
    if not _valid_time(value):
        return "时间不明"
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.gmtime(value / 1000 + 8 * 3600)) + " 北京时间"


def _short_stamp(value):
    if not _valid_time(value):
        return "时间不明"
    return time.strftime("%m-%d %H:%M", time.gmtime(value / 1000 + 8 * 3600))


def _delivery_group(channel):
    if channel == "record":
        return "record"
    if channel == "voice":
        return "voice"
    if channel in _FEISHU_CHANNELS:
        return "feishu"
    return "map"


def _allowed_status(channel, status):
    group = _delivery_group(channel)
    return status in _DELIVERY_STATUS.get(group, ())


def _safe_detail(value):
    if isinstance(value, str) and _SAFE_CODE.fullmatch(value):
        return value
    return ""


def _safe_ref(value):
    if isinstance(value, str) and _SAFE_REF.fullmatch(value):
        return value
    return ""


def _detail_label(code):
    if not isinstance(code, str) or not code:
        return ""
    if code in DETAIL_LABELS:
        return DETAIL_LABELS[code]
    return code if _SAFE_CODE.fullmatch(code) else "已记录"


def _missing_label(code):
    if not isinstance(code, str) or not code:
        return ""
    return MISSING_LABELS.get(code) or _detail_label(code)


def _display_state(record):
    display = record.get("display_state")
    if isinstance(display, str) and display:
        return display
    return IncidentArchive._display(record.get("kind", "fire"), record.get("state", "ended"))


def _human_conclusion(record):
    conclusion = ""
    for entry in record.get("human_actions") or ():
        if isinstance(entry, dict) and entry.get("action") in ("已核实", "误报"):
            conclusion = entry["action"]
    return conclusion


_STATUS_TEXT = {
    "not_attempted": "未发起",
    "blocked": "已拦截",
    "attempted": "已尝试",
    "accepted": "平台已受理",
    "failed": "失败",
    "unknown": "结果未知",
    "returned": "模型已返回",
    "played": "已播报（未核实出声）",
    "not_played": "未播报",
    "queued": "待写入",
    "written": "已写入",
}
_FEISHU_LABELS = (
    ("feishu_card", "飞书卡片"),
    ("feishu_photo", "飞书图片"),
    ("recapture", "复拍图片"),
    ("feishu_text", "飞书文字"),
)
_MAP_LABELS = (
    ("map_analysis", "MAP 分析"),
    ("safe_recapture", "安全补采"),
    ("recapture_map", "复拍 MAP"),
)


def _delivery_reason(details, channel):
    entry = details.get(channel) if isinstance(details, dict) else None
    if not isinstance(entry, dict):
        return ""
    detail = entry.get("detail") or ""
    if (not isinstance(detail, str) or not detail
            or detail in ("unknown", "failed", "pending", "not_attempted",
                          "blocked", "attempted", "accepted", "returned")):
        return ""
    return _detail_label(detail)


def _status_text(status, reason=""):
    text = _STATUS_TEXT.get(status, "结果未知")
    if status in ("blocked", "failed") and reason:
        text += "（" + reason + "）"
    return text


def _feishu_summary(record):
    deliveries = record.get("deliveries") if isinstance(record.get("deliveries"), dict) else {}
    details = record.get("delivery_details") if isinstance(
        record.get("delivery_details"), dict) else {}
    legacy_recapture = deliveries.get("recapture") == "returned"
    states = []
    lines = []
    for channel, label in _FEISHU_LABELS:
        status = deliveries.get(channel, "not_attempted")
        if channel == "recapture" and legacy_recapture:
            lines.append(f"{label}：结果未核实（旧记录）")
            states.append("unknown")
            continue
        if status == "not_attempted":
            continue
        lines.append(f"{label}：" + _status_text(status, _delivery_reason(details, channel)))
        states.append(status)
    if not states:
        return "通知：未发起", []
    accepted = "accepted" in states
    bad = any(status in ("failed", "unknown") for status in states)
    if accepted and bad:
        summary = "部分失败"
    elif legacy_recapture and not accepted:
        summary = "结果未核实"
    elif accepted:
        summary = "平台已受理"
    elif "unknown" in states:
        summary = "结果未知"
    elif "failed" in states:
        summary = "失败"
    elif "attempted" in states:
        summary = "已尝试"
    elif "blocked" in states:
        summary = "已拦截"
    else:
        summary = "未发起"
    return "通知：" + summary, lines


def _map_summary(record):
    deliveries = record.get("deliveries") if isinstance(record.get("deliveries"), dict) else {}
    details = record.get("delivery_details") if isinstance(
        record.get("delivery_details"), dict) else {}
    states = []
    reasons = []
    for channel, _ in _MAP_LABELS:
        status = deliveries.get(channel, "not_attempted")
        if status == "not_attempted":
            continue
        states.append(status)
        reason = _delivery_reason(details, channel)
        if reason:
            reasons.append((status, reason))
    if not states:
        return "模型：未发起"
    if "returned" in states and any(status in ("failed", "unknown") for status in states):
        summary = "部分失败"
    elif "returned" in states:
        summary = "已返回"
    elif "attempted" in states:
        summary = "已尝试"
    elif "blocked" in states:
        reason = next((reason for status, reason in reasons if status == "blocked"), "")
        summary = "未分析" + (f"（{reason}）" if reason else "")
    elif "failed" in states:
        summary = "失败"
    elif "unknown" in states:
        summary = "结果未知"
    else:
        summary = "未发起"
    return "模型：" + summary


def record_markers(record):
    """Fixed markers for one manifest; never claims phone receipt or user confirmation."""
    deliveries = record.get("deliveries") if isinstance(record.get("deliveries"), dict) else {}
    markers = []
    feishu_sent = any(deliveries.get(name) == "accepted" for name in _FEISHU_CHANNELS)
    feishu_touched = any(deliveries.get(name) not in (None, "not_attempted")
                         for name in _FEISHU_CHANNELS)
    map_touched = any(deliveries.get(name) not in (None, "not_attempted")
                      for name in _MAP_CHANNELS)
    legacy_recapture = deliveries.get("recapture") == "returned"
    map_returned = any(deliveries.get(name) == "returned" for name in _MAP_CHANNELS)
    if feishu_sent:
        markers.append("已通知")
    if not feishu_touched and not map_touched and not legacy_recapture:
        markers.append("仅本地")
    if legacy_recapture:
        markers.append("复拍图结果未核实")
    if map_returned:
        markers.append("模型已返回")
    else:
        details = record.get("delivery_details") if isinstance(
            record.get("delivery_details"), dict) else {}
        reason = ""
        for name in _MAP_CHANNELS:
            status = deliveries.get(name)
            detail = ((details.get(name) or {}).get("detail") if isinstance(
                details.get(name), dict) else "") or ""
            if status in ("blocked", "failed", "unknown", "attempted"):
                reason = detail or status
                break
        if not reason:
            reason = "not_attempted"
        markers.append("未分析：" + _detail_label(reason))
    conclusion = _human_conclusion(record)
    if conclusion:
        markers.append("人工登记：" + conclusion)
    else:
        markers.append("待人工核实")
    return markers


def _delta_text(delta):
    if not isinstance(delta, dict):
        return ""
    parts = []
    for key, label in (("mean", "亮度"), ("bright", "高光"), ("dark", "暗部"),
                       ("contrast", "对比度"), ("fire_score", "火焰分数"),
                       ("smoke_score", "烟雾分数")):
        value = delta.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = round(float(value), 1 if abs(float(value)) >= 1 else 2)
            parts.append(f"{label} {value:+g}")
    return "、".join(parts)


def comparison_line(record, *, brief=False):
    if not isinstance(record, dict):
        return ""
    comparison = record.get("comparison")
    if brief:
        if not isinstance(comparison, dict):
            return ""
        if comparison.get("reliable"):
            delta = _delta_text(comparison.get("delta"))
            return "留证对照：可靠" + ("（" + delta + "）" if delta else "") + "；不自动解除预警"
        reasons = [item for item in (comparison.get("reasons") or ())
                   if isinstance(item, str) and item][:6]
        return "留证对照：无法可靠对比（" + "、".join(reasons) + "）；不自动解除预警"
    parts = ["本地留证：" + _display_state(record)]
    missing = record.get("missing_reason")
    if missing:
        parts.append("缺图：" + _missing_label(missing))
    if isinstance(comparison, dict):
        if comparison.get("reliable"):
            delta = _delta_text(comparison.get("delta"))
            parts.append("留证对照：可靠" + ("（" + delta + "）" if delta else ""))
        else:
            reasons = comparison.get("reasons") or ()
            reasons = [item for item in reasons if isinstance(item, str) and item][:6]
            parts.append("留证对照：无法可靠对比（" + "、".join(reasons) + "）")
        parts.append("仅描述可见变化，不自动解除预警")
    return "；".join(parts)


def _comparison_status(record):
    comparison = record.get("comparison")
    if not isinstance(comparison, dict):
        return "暂无对照"
    if comparison.get("reliable") is True:
        return "前后对照可用"
    return "对照不足"


def record_detail_text(record):
    if not isinstance(record, dict):
        return "未找到该留证记录。"
    lines = [
        "留证详情 · " + _display_state(record),
        "时间：" + _short_stamp(record.get("first_observed_ms")),
    ]
    hit = record.get("hit_frames", 0)
    peak = record.get("peak_score")
    if isinstance(peak, (int, float)) and not isinstance(peak, bool):
        lines.append(f"命中：{hit} 帧 · 峰值 {peak:.2f}")
    else:
        lines.append(f"命中：{hit} 帧")
    people = record.get("first_people") if isinstance(record.get("first_people"), dict) else {}
    clear = bool(people.get("clear") and people.get("available")
                 and not people.get("person_candidate") and not people.get("boxes")
                 and not people.get("stable") and not people.get("obstructed")
                 and people.get("frame_ok", True))
    lines.append("首帧：" + ("无人且可见性通过" if clear else "人员或可见性未通过（仅保留指标）"))
    missing = record.get("missing_reason")
    if missing:
        lines.append("缺图：" + _missing_label(missing))
    roles = record.get("roles") if isinstance(record.get("roles"), dict) else {}
    role_names = [name for name in ("first", "confirmed", "recovery") if name in roles]
    role_labels = {"first": "首次", "confirmed": "确认", "recovery": "恢复"}
    lines.append("图像：" + ("、".join(role_labels[n] for n in role_names) if role_names else "无"))
    lines.append("对照：" + _comparison_status(record))
    notify, notify_lines = _feishu_summary(record)
    lines.append(notify)
    lines.extend(notify_lines)
    lines.append(_map_summary(record))
    actions = record.get("human_actions") if isinstance(record.get("human_actions"), list) else []
    if actions:
        names = []
        for entry in actions[:16]:
            if not isinstance(entry, dict):
                continue
            action = entry.get("action", "")
            if action not in HUMAN_ACTIONS:
                continue
            names.append(action)
        lines.append("人工：" + ("、".join(names) if names else "待人工核实"))
    else:
        lines.append("人工：待人工核实")
    lines.append("说明：仅描述可见变化，不自动解除预警；平台受理不等于手机实收或用户确认。")
    return "\n".join(lines)


def history_items(records, limit=5):
    items = [record for record in (records or ()) if isinstance(record, dict)]
    items.sort(key=lambda item: (item.get("first_observed_ms", 0), item.get("id", "")),
               reverse=True)
    try:
        limit = max(1, min(10, int(limit)))
    except (TypeError, ValueError):
        limit = 5
    shown = items[:limit]
    rows = []
    for index, record in enumerate(shown, 1):
        state = _display_state(record)
        if record.get("state") == "transient":
            state = ("疑似烟雾" if record.get("kind") == "smoke" else "疑似火焰") + " · " + state
        line = (f"{index}. {state} · {_comparison_status(record)} · "
                + _short_stamp(record.get("first_observed_ms")))
        rows.append((record, line))
    return len(items), rows


def history_text(records, limit=5, *, hint=True):
    total, rows = history_items(records, limit)
    if not rows:
        return "本地留证：暂无记录。"
    lines = [f"本地留证 · 共 {total} 条"]
    lines.extend(line for _, line in rows)
    if hint:
        lines.append("发送「留证详情 1」查看详情。")
    return "\n".join(lines)


def _people(values):
    values = values if isinstance(values, dict) else {}
    boxes = values.get("boxes") or ()
    return {
        "clear": bool(values.get("clear", False)),
        "available": bool(values.get("available", True)),
        "person_candidate": bool(values.get("person_candidate", False)),
        "boxes": len(boxes),
        "stable": int(values.get("stable", 0) or 0),
        "obstructed": bool(values.get("obstructed", False)),
        "frame_ok": bool(values.get("frame_ok", True)),
    }


def _people_clear(people):
    return bool(people["clear"] and people["available"]
                and not people["person_candidate"] and people["boxes"] == 0
                and not people["stable"] and not people["obstructed"]
                and people["frame_ok"])


def _quality(sample):
    hist = getattr(sample, "histogram", None)
    total = sum(hist) if hist else 0
    mean = float(getattr(sample, "mean", 0.0) or 0.0)
    contrast = 0.0
    if hist and total:
        variance = sum(n * (i - mean) ** 2 for i, n in enumerate(hist)) / total
        contrast = math.sqrt(max(0.0, variance))
    return {
        "mean": round(mean, 2),
        "bright": round(float(getattr(sample, "bright", 0.0) or 0.0), 2),
        "dark": round(float(getattr(sample, "dark", 0.0) or 0.0), 2),
        "contrast": round(contrast, 2),
        **{name: round(float(getattr(sample, name)), 5)
           for name in ("warm_fraction", "core_fraction", "warm_spread")
           if hasattr(sample, name)},
    }


def _jpeg(sample):
    data = getattr(sample, "jpeg", None)
    if isinstance(data, bytearray):
        data = bytes(data)
    if not isinstance(data, bytes) or not 0 < len(data) <= JPEG_MAX_BYTES:
        return None
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    return data


def _frame_ids(sample, observed):
    frame = getattr(sample, "frame", None)
    return {"observed_ms": observed,
            "task_id": str(getattr(frame, "task_id", "") or "")[:96],
            "evidence_id": str(getattr(frame, "evidence_id", "") or "")[:96]}


class IncidentArchive:
    """One binding-scoped private folder; one writer thread; bounded memory."""

    def __init__(self, home, binding, *, max_events=MAX_EVENTS, max_age_ms=MAX_AGE_MS,
                 max_bytes=MAX_BYTES, queue_size=32):
        self.max_events = int(max_events)
        self.max_age_ms = int(max_age_ms)
        self.max_bytes = int(max_bytes)
        self.root = Path(home) / "incidents"
        self.folder = self.root / sha256(str(binding).encode()).hexdigest()[:32]
        self.available = True
        self.last_error = ""
        self.dropped = 0
        self._open = {}
        self._pre = deque()
        self._round = None
        self._source = None
        self._time_invalid = False
        self._live = {}
        self._by_event = {}
        self._pending = {}
        self._cleared_events = set()
        self._changes = []
        self._queue = Queue(maxsize=max(1, int(queue_size)))
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.is_symlink():
                raise OSError("archive root is a symlink")
            os.chmod(self.root, 0o700)
            self.folder.mkdir(mode=0o700, exist_ok=True)
            if self.folder.is_symlink():
                raise OSError("archive folder is a symlink")
            os.chmod(self.folder, 0o700)
            self._cleanup_partials()
        except OSError as exc:
            self.available = False
            self.last_error = type(exc).__name__
        self._thread = threading.Thread(target=self._writer, name="incident-archive",
                                        daemon=True)
        self._thread.start()

    # ----- directory helpers -------------------------------------------------
    def _cleanup_partials(self):
        if not self.folder.exists():
            return
        for entry in self.folder.iterdir():
            if entry.name.startswith(".tmp-") and entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)

    @staticmethod
    def _write_file(path, data):
        tmp = path.with_name("." + path.name + ".tmp")
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _writer(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                if isinstance(item, tuple) and item and item[0] == "patch":
                    self._patch_item(item[1], item[2])
                else:
                    self._write_item(*item)
            finally:
                self._queue.task_done()

    def _write_item(self, event_id, manifest_text, images, now_ms):
        if not self.available:
            return
        try:
            manifest = json.loads(manifest_text)
            if isinstance(manifest.get("deliveries"), dict):
                manifest["deliveries"]["record"] = "written"
            target = self.folder / event_id
            if target.is_symlink() or target.exists() and not target.is_dir():
                raise OSError("invalid archive target")
            if not target.exists():
                temp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=self.folder))
                try:
                    os.chmod(temp, 0o700)
                    for name, data in images.items():
                        if name not in self._safe_names():
                            raise ValueError("invalid image name")
                        self._write_file(temp / name, bytes(data))
                    self._write_file(temp / "manifest.json",
                                     json.dumps(manifest, ensure_ascii=False,
                                                separators=(",", ":")).encode("utf-8"))
                    os.replace(temp, target)
                finally:
                    if temp.exists():
                        shutil.rmtree(temp, ignore_errors=True)
            else:
                for name, data in images.items():
                    if name not in self._safe_names():
                        raise ValueError("invalid image name")
                    self._write_file(target / name, bytes(data))
                self._write_file(target / "manifest.json",
                                 json.dumps(manifest, ensure_ascii=False,
                                            separators=(",", ":")).encode("utf-8"))
                os.chmod(target, 0o700)
            self.last_error = ""
            if event_id in self._live and isinstance(self._live[event_id].get("deliveries"), dict):
                self._live[event_id]["deliveries"]["record"] = "written"
            self._cleanup(now_ms)
        except Exception as exc:
            self.last_error = type(exc).__name__
            self.dropped += 1
            if event_id in self._live and isinstance(self._live[event_id].get("deliveries"), dict):
                self._live[event_id]["deliveries"]["record"] = "failed"

    def _patch_item(self, record_id, patch_text):
        if not self.available:
            return
        if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
            return
        try:
            patch = json.loads(patch_text)
            target = self.folder / record_id
            manifest_path = target / "manifest.json"
            if (target.is_symlink() or not target.is_dir() or target.name.startswith(".")
                    or not manifest_path.is_file()):
                return
            manifest = json.loads(manifest_path.read_text("utf-8"))
            if (not isinstance(manifest, dict) or manifest.get("version") != VERSION
                    or manifest.get("id") != record_id):
                return
            if not self._apply_update(manifest, patch):
                return
            self._write_file(
                manifest_path,
                json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            self.last_error = ""
        except Exception as exc:
            self.last_error = type(exc).__name__
            self.dropped += 1

    def _forget(self, record_id):
        manifest = self._live.pop(record_id, None)
        if manifest is not None:
            event_id = manifest.get("event_id")
            if isinstance(event_id, str) and self._by_event.get(event_id) == record_id:
                self._by_event.pop(event_id, None)

    @staticmethod
    def _safe_names():
        return frozenset({"first.jpg", "confirmed.jpg", "recovery.jpg",
                          "pre-0.jpg", "pre-1.jpg", "pre-2.jpg", "pre-3.jpg"})

    def _cleanup(self, now_ms):
        entries = []
        total = 0
        for folder in self.folder.iterdir():
            if folder.name.startswith(".") or not folder.is_dir():
                continue
            try:
                manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
                if manifest.get("version") != VERSION:
                    continue
                size = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
                first = int(manifest.get("first_observed_ms", 0))
                state = manifest.get("state", "")
                entries.append((folder, size, first, state))
                total += size
            except (OSError, ValueError, TypeError):
                continue
        if _valid_time(now_ms):
            keep = []
            for entry in entries:
                folder, size, first, state = entry
                if first and now_ms - first > self.max_age_ms:
                    shutil.rmtree(folder, ignore_errors=True)
                    total -= size
                    self._forget(folder.name)
                else:
                    keep.append(entry)
            entries = keep
        # Completed records are evicted first, then oldest records if still over.
        def eviction_key(entry):
            folder, size, first, state = entry
            completed = state in ("transient", "recovered", "ended")
            return (0 if completed else 1, first, folder.name)
        for folder, size, first, state in sorted(entries, key=eviction_key):
            if len(entries) <= self.max_events and total <= self.max_bytes:
                break
            shutil.rmtree(folder, ignore_errors=True)
            self._forget(folder.name)
            total -= size
            entries = [e for e in entries if e[0] != folder]

    # ----- public inspection / cleanup --------------------------------------
    def list_records(self):
        records = []
        if not self.available:
            return records
        try:
            for folder in self.folder.iterdir():
                if folder.name.startswith(".") or not folder.is_dir():
                    continue
                try:
                    data = json.loads((folder / "manifest.json").read_text("utf-8"))
                    if isinstance(data, dict) and data.get("version") == VERSION:
                        records.append(data)
                except (OSError, ValueError, TypeError):
                    continue
        except OSError:
            pass
        records.sort(key=lambda item: (item.get("first_observed_ms", 0), item.get("id", "")))
        return records

    def recent_records(self, limit=10):
        records = self.list_records()
        records.sort(key=lambda item: (item.get("first_observed_ms", 0), item.get("id", "")),
                     reverse=True)
        try:
            limit = max(1, min(20, int(limit)))
        except (TypeError, ValueError):
            limit = 10
        return records[:limit]

    def find_record(self, record_id):
        if not self.available or not isinstance(record_id, str) \
                or not _RECORD_ID.fullmatch(record_id):
            return None
        target = self.folder / record_id
        if target.is_symlink() or not target.is_dir() or target.name.startswith("."):
            return None
        try:
            data = json.loads((target / "manifest.json").read_text("utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if isinstance(data, dict) and data.get("version") == VERSION and data.get("id") == record_id:
            return data
        return None

    def history_text(self, limit=5, *, hint=True):
        return history_text(self.list_records(), limit=limit, hint=hint)

    def history_items(self, limit=5):
        return history_items(self.list_records(), limit=limit)

    def record_detail_text(self, record_id):
        record = self.find_record(record_id)
        if record is None:
            return "未找到该留证记录。"
        return record_detail_text(record)

    def latest_line(self):
        state = self.status()
        if not state["available"]:
            return "本地留证：不可用（" + (state.get("last_error") or "error") + "）"
        records = self.list_records()
        if not records:
            return "本地留证：暂无（发「查看留证」）"
        latest = max(records, key=lambda item: (item.get("first_observed_ms", 0),
                                                item.get("id", "")))
        state = {
            "candidate": "候选观察中", "confirmed": "待人工核实",
            "recovering": "消退观察中", "recovered": "已消退待核实",
            "transient": "短暂候选未确认", "ended": "监测结束待核实",
        }.get(latest.get("state"), "待核实")
        return "本地留证 " + str(len(records)) + " 条 · 最近 " + state + "（发「查看留证」）"

    def comparison_text(self, *, event_id=None, kind=None, record_id=None, brief=False):
        manifest = self._resolve(record_id=record_id, event_id=event_id, kind=kind)
        if manifest is None:
            return ""
        return comparison_line(manifest, brief=brief)

    # ----- non-blocking channel / human result backfill ---------------------
    def note_delivery(self, *, channel, status, detail="", at_ms=None,
                      event_id=None, kind=None, record_id=None):
        if channel not in DELIVERY_CHANNELS or not _allowed_status(channel, status):
            return False
        patch = {"kind": "delivery", "channel": channel, "status": status,
                 "detail": _safe_detail(detail), "at_ms": at_ms}
        manifest = self._resolve(record_id=record_id, event_id=event_id, kind=kind)
        if manifest is None:
            if isinstance(event_id, str) and event_id:
                if event_id in self._cleared_events:
                    return False
                pending = self._pending.setdefault(event_id, [])
                if len(pending) < 64:
                    pending.append(patch)
                return True
            return False
        deliveries = manifest.get("deliveries") if isinstance(
            manifest.get("deliveries"), dict) else {}
        if deliveries.get(channel) == status:
            details = manifest.get("delivery_details") if isinstance(
                manifest.get("delivery_details"), dict) else {}
            entry = details.get(channel) if isinstance(details.get(channel), dict) else {}
            if (entry.get("detail") or "") == patch["detail"]:
                return True
        if not self._apply_update(manifest, patch):
            return False
        return self._enqueue_patch(manifest["id"], patch)

    def note_human(self, *, action, at_ms, actor_ref="", event_id=None, kind=None,
                   record_id=None):
        if action not in HUMAN_ACTIONS or not _valid_time(at_ms):
            return False
        patch = {"kind": "human", "action": action, "at_ms": at_ms,
                 "actor_ref": _safe_ref(actor_ref)}
        manifest = self._resolve(record_id=record_id, event_id=event_id, kind=kind)
        if manifest is None:
            if isinstance(event_id, str) and event_id:
                if event_id in self._cleared_events:
                    return False
                pending = self._pending.setdefault(event_id, [])
                if len(pending) < 64:
                    pending.append(patch)
                return True
            return False
        if not self._apply_update(manifest, patch):
            return False
        return self._enqueue_patch(manifest["id"], patch)

    def _resolve(self, *, record_id=None, event_id=None, kind=None):
        if record_id is not None:
            if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
                return None
            return self._live.get(record_id)
        if event_id:
            rid = self._by_event.get(event_id)
            if rid is not None:
                return self._live.get(rid)
            return None
        if kind in ("fire", "smoke"):
            rec = self._open.get(kind)
            if rec is not None:
                return rec["manifest"]
            candidates = [m for m in self._live.values() if m.get("kind") == kind]
            if candidates:
                return max(candidates, key=lambda m: (m.get("updated_at_ms") or 0,
                                                      m.get("first_observed_ms") or 0))
        return None

    def _register(self, rec):
        manifest = rec["manifest"]
        rid = manifest["id"]
        self._live[rid] = manifest
        self._bind_event(rec)

    def _bind_event(self, rec):
        manifest = rec["manifest"]
        rid = manifest["id"]
        event_id = manifest.get("event_id")
        if isinstance(event_id, str) and event_id:
            self._by_event[event_id] = rid
            self._cleared_events.discard(event_id)
            for patch in self._pending.pop(event_id, ()):
                self._apply_update(manifest, patch)

    def _apply_update(self, manifest, patch):
        if not isinstance(manifest, dict) or not isinstance(patch, dict):
            return False
        kind = patch.get("kind")
        if kind == "delivery":
            channel = patch.get("channel")
            status = patch.get("status")
            if channel not in DELIVERY_CHANNELS or not _allowed_status(channel, status):
                return False
            deliveries = manifest.setdefault("deliveries", {})
            current = deliveries.get(channel, "not_attempted")
            if current in _TERMINAL_DELIVERY and status not in _TERMINAL_DELIVERY:
                return False
            deliveries[channel] = status
            detail = _safe_detail(patch.get("detail", ""))
            at_ms = patch.get("at_ms")
            if detail or _valid_time(at_ms):
                entry = {"detail": detail}
                if _valid_time(at_ms):
                    entry["at_ms"] = at_ms
                manifest.setdefault("delivery_details", {})[channel] = entry
            if _valid_time(at_ms):
                manifest["updated_at_ms"] = at_ms
            return True
        if kind == "human":
            action = patch.get("action")
            at_ms = patch.get("at_ms")
            if action not in HUMAN_ACTIONS or not _valid_time(at_ms):
                return False
            actions = manifest.setdefault("human_actions", [])
            if not isinstance(actions, list):
                actions = manifest["human_actions"] = []
            if any(isinstance(item, dict) and item.get("action") == action for item in actions):
                return True
            if len(actions) >= 32:
                return False
            entry = {"action": action, "at_ms": at_ms}
            ref = _safe_ref(patch.get("actor_ref", ""))
            if ref:
                entry["actor_ref"] = ref
            actions.append(entry)
            manifest["updated_at_ms"] = at_ms
            return True
        return False

    def _enqueue_patch(self, record_id, patch):
        if not self.available:
            return False
        try:
            self._queue.put_nowait(("patch", record_id,
                                    json.dumps(patch, ensure_ascii=False,
                                               separators=(",", ":"))))
            return True
        except Full:
            self.last_error = "queue_full"
            self.dropped += 1
            return False

    def clear_history(self):
        for manifest in self._live.values():
            event_id = manifest.get("event_id") if isinstance(manifest, dict) else None
            if isinstance(event_id, str) and event_id:
                self._cleared_events.add(event_id)
        if len(self._cleared_events) > 256:
            self._cleared_events = set(list(self._cleared_events)[-256:])
        self.end_round(0, reason="cleared")
        self.flush()
        removed = 0
        if self.available:
            try:
                for folder in self.folder.iterdir():
                    if folder.is_dir() and not folder.is_symlink():
                        shutil.rmtree(folder, ignore_errors=True)
                        if not folder.exists():
                            removed += 1
            except OSError as exc:
                self.last_error = type(exc).__name__
        self._live.clear()
        self._by_event.clear()
        self._pending.clear()
        self._changes = []
        self.flush()
        return removed

    def flush(self, timeout=None):
        # Queue.join has no timeout; tests use it after bounded jobs.
        self._queue.join()

    # ----- event state -------------------------------------------------------
    def _safe_enqueue(self, rec, images=None, now_ms=0):
        if not self.available:
            return False
        manifest = json.loads(json.dumps(rec["manifest"], ensure_ascii=False))
        try:
            self._queue.put_nowait((rec["manifest"]["id"],
                                    json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
                                    {k: bytes(v) for k, v in (images or {}).items()},
                                    now_ms))
            return True
        except Full:
            self.last_error = "queue_full"
            self.dropped += 1
            rec["manifest"]["degraded"] = "queue_full"
            return False

    @staticmethod
    def _display(kind, state):
        name = "疑似火焰" if kind == "fire" else "疑似烟雾"
        if state == "candidate":
            return name + " · 观察中"
        if state == "transient":
            return "短暂候选，未确认"
        if state == "confirmed":
            return name + " · 待人工核实"
        if state == "recovering":
            return name + " · 消退观察中 · 待人工核实"
        if state == "recovered":
            return name + "已消退 · 待人工核实"
        return name + " · 监测结束待核实"

    def _new_record(self, kind, sample, *, observed, now, round_id, source,
                    grant_version, calibrated, people, score, quality,
                    detector_status, event_id):
        rid = "INC-" + secrets.token_hex(4)
        hazard = "fire" if kind == "fire" else "smoke"
        manifest = {
            "version": VERSION,
            "id": rid,
            "source": source,
            "round_id": round_id,
            "event_id": event_id,
            "kind": kind,
            "state": "candidate",
            "display_state": self._display(kind, "candidate"),
            "first_observed_ms": observed,
            "first_frame": _frame_ids(sample, observed),
            "last_frame": _frame_ids(sample, observed),
            "confirmed_ms": None,
            "last_seen_ms": observed,
            "recovered_ms": None,
            "peak_score": float(score or 0.0),
            "hit_frames": 1,
            "grant_version": grant_version,
            "calibrated_at_start": bool(calibrated),
            "detector_status": detector_status,
            "quality": quality,
            "first_people": people,
            "roles": {},
            "pre": [],
            "missing_reason": "",
            "degraded": "",
            "comparison": None,
            "deliveries": {channel: ("queued" if channel == "record" else "not_attempted")
                           for channel in DELIVERY_CHANNELS},
            "delivery_details": {},
            "human_actions": [],
            "created_at_ms": now,
            "updated_at_ms": now,
        }
        return {"manifest": manifest, "kind": hazard, "images": {}, "recovery_since": None}

    def _capture_role(self, rec, role, filename, sample, people, score, observed):
        """Return independent JPEG bytes when the frame passes local image gates."""
        if role in ("first", "confirmed", "recovery") and rec["manifest"]["roles"].get(role):
            return None
        data = _jpeg(sample)
        if data is None:
            rec["manifest"]["missing_reason"] = rec["manifest"].get("missing_reason") or "jpeg_unavailable"
            return None
        if not _people_clear(people):
            rec["manifest"]["missing_reason"] = rec["manifest"].get("missing_reason") or "people_or_visibility_gate"
            return None
        data = bytes(data)
        rec["manifest"]["roles"][role] = {
            "file": filename, "observed_ms": observed, "quality": _quality(sample),
            "people": people, "score": float(score or 0.0),
            **_frame_ids(sample, observed),
        }
        return data

    def discard_previews(self):
        self._pre.clear()

    def observe(self, sample, *, now_ms, round_id, source, grant_version,
                armed=True, calibrated=True, allow_record=True, allow_images=False,
                people=None, scores=None, fire_active=False, smoke_active=False,
                hazards_available=True, detector_status=None, event_id=None):
        self._changes = []
        if not armed or not allow_record:
            self.end_round(now_ms, reason="disarmed" if not armed else "record_disabled")
            return self._changes
        if not _valid_time(now_ms):
            self._time_invalid = True
            self.end_round(now_ms, reason="time_untrusted")
            return self._changes
        self._time_invalid = False
        frame = getattr(sample, "frame", None)
        observed = getattr(frame, "observed_at_ms", None)
        frame_source = getattr(frame, "source_id", None)
        source_ok = frame_source == source
        if (self._round != round_id or self._source != source):
            self.end_round(now_ms, reason="round_changed")
            self._round, self._source = round_id, source
        people = _people(people)
        if not allow_images:
            self.discard_previews()
        quality = _quality(sample)
        hazards = set(getattr(sample, "hazards", ()) or ())
        scores = scores if isinstance(scores, dict) else {}
        detector_status = dict(detector_status or {})
        detector_status.setdefault("hazards_available", bool(hazards_available))
        detector_status.setdefault("people_available", people["available"])
        jpeg = _jpeg(sample) if allow_images else None
        valid_observed = (type(observed) is int and _valid_time(observed)
                          and source_ok and people["frame_ok"] and 0 <= now_ms - observed <= 5000)
        if not valid_observed or not hazards_available:
            # Unknown time, source or detector state cannot prove continuous recovery.
            for rec in self._open.values():
                if rec["manifest"]["state"] == "recovering":
                    rec["recovery_since"] = None
                if not hazards_available:
                    rec["manifest"]["detector_unavailable"] = True
            return self._changes
        # Rolling pre-event ring is only retained with explicit local image consent.
        if allow_images and jpeg and not hazards and _people_clear(people):
            self._pre = deque(entry for entry in self._pre
                              if observed - entry["observed_ms"] <= PRE_WINDOW_MS)
            if not self._pre or observed - self._pre[-1]["observed_ms"] >= PRE_INTERVAL_MS:
                size = sum(len(entry["jpeg"]) for entry in self._pre)
                if len(self._pre) < PRE_MAX_FRAMES and size + len(jpeg) <= PRE_MAX_BYTES:
                    self._pre.append({"observed_ms": observed, "jpeg": bytes(jpeg),
                                      "quality": quality, "people": people,
                                      **_frame_ids(sample, observed)})
        else:
            self._pre = deque(entry for entry in self._pre
                              if type(observed) is int and observed - entry["observed_ms"] <= PRE_WINDOW_MS)

        for kind in ("fire", "smoke"):
            rec = self._open.get(kind)
            if rec is not None and rec["manifest"]["state"] in ("transient", "recovered", "ended"):
                self._open.pop(kind, None)
                rec = None
            # Only fire is linked to an automatic delivery and MAP event.
            linked_id = event_id if kind == "fire" else None
            present = kind in hazards
            active = bool(fire_active if kind == "fire" else smoke_active)
            score = float(scores.get("fire_max" if kind == "fire" else "smoke_max", 0.0) or 0.0)
            if present or (active and rec is not None):
                if rec is None:
                    rec = self._new_record(
                        kind, sample, observed=observed, now=now_ms, round_id=round_id,
                        source=source, grant_version=grant_version, calibrated=calibrated,
                        people=people, score=score, quality=quality,
                        detector_status=detector_status, event_id=linked_id)
                    self._open[kind] = rec
                    self._register(rec)
                    images = {}
                    manifest = rec["manifest"]
                    for entry in self._pre:
                        if observed - entry["observed_ms"] <= PRE_WINDOW_MS and entry["observed_ms"] < observed:
                            slot = len(manifest["pre"])
                            if slot >= PRE_MAX_FRAMES:
                                break
                            filename = f"pre-{slot}.jpg"
                            manifest["pre"].append({
                                "file": filename, "observed_ms": entry["observed_ms"],
                                "quality": entry["quality"], "people": entry["people"],
                                "task_id": entry.get("task_id", ""),
                                "evidence_id": entry.get("evidence_id", ""),
                            })
                            images[filename] = bytes(entry["jpeg"])
                    if allow_images:
                        data = self._capture_role(rec, "first", "first.jpg", sample,
                                                  people, score, observed)
                        if data is not None:
                            images["first.jpg"] = data
                    else:
                        manifest["missing_reason"] = "images_not_authorized"
                    if active:
                        manifest["state"] = "confirmed"
                        manifest["confirmed_ms"] = observed
                        manifest["display_state"] = self._display(kind, "confirmed")
                    self._safe_enqueue(rec, images, now_ms)
                    self._changes.append({
                        "id": manifest["id"], "kind": kind, "state": manifest["state"],
                        "event_id": manifest.get("event_id"), "transition": "created"})
                    continue
                manifest = rec["manifest"]
                if present:
                    manifest["hit_frames"] = int(manifest.get("hit_frames", 0)) + 1
                    manifest["last_seen_ms"] = observed
                    manifest["last_frame"] = _frame_ids(sample, observed)
                    manifest["peak_score"] = max(float(manifest.get("peak_score", 0.0)), score)
                if linked_id and manifest.get("event_id") != linked_id:
                    manifest["event_id"] = linked_id
                    self._bind_event(rec)
                    self._safe_enqueue(rec, None, now_ms)
                if present and active and manifest["state"] == "candidate":
                    manifest["state"] = "confirmed"
                    manifest["confirmed_ms"] = observed
                    manifest["display_state"] = self._display(kind, "confirmed")
                    images = {}
                    if allow_images:
                        data = self._capture_role(rec, "confirmed", "confirmed.jpg",
                                                  sample, people, score, observed)
                        if data is not None:
                            images["confirmed.jpg"] = data
                    manifest["updated_at_ms"] = now_ms
                    self._safe_enqueue(rec, images, now_ms)
                    self._changes.append({
                        "id": manifest["id"], "kind": kind, "state": "confirmed",
                        "event_id": manifest.get("event_id"), "transition": "confirmed"})
                elif present and manifest["state"] == "recovering":
                    manifest["state"] = "confirmed"
                    manifest["display_state"] = self._display(kind, "confirmed")
                    rec["recovery_since"] = None
                    manifest["updated_at_ms"] = now_ms
                    self._safe_enqueue(rec, None, now_ms)
                    self._changes.append({
                        "id": manifest["id"], "kind": kind, "state": "confirmed",
                        "event_id": manifest.get("event_id"), "transition": "confirmed"})
            else:
                if rec is None:
                    continue
                manifest = rec["manifest"]
                state = manifest["state"]
                if state in ("candidate", "confirmed"):
                    if state == "candidate":
                        manifest["state"] = "transient"
                        manifest["display_state"] = self._display(kind, "transient")
                        manifest["ended_ms"] = observed
                        manifest["updated_at_ms"] = now_ms
                        self._open.pop(kind, None)
                        self._safe_enqueue(rec, None, now_ms)
                        self._changes.append({
                            "id": manifest["id"], "kind": kind, "state": "transient",
                            "event_id": manifest.get("event_id"), "transition": "transient"})
                    else:
                        manifest["state"] = "recovering"
                        manifest["display_state"] = self._display(kind, "recovering")
                        rec["recovery_since"] = observed
                        manifest["updated_at_ms"] = now_ms
                        self._safe_enqueue(rec, None, now_ms)
                        self._changes.append({
                            "id": manifest["id"], "kind": kind, "state": "recovering",
                            "event_id": manifest.get("event_id"), "transition": "recovering"})
                elif state == "recovering":
                    if rec["recovery_since"] is None:
                        rec["recovery_since"] = observed
                        continue
                    if observed - rec["recovery_since"] < 5000:
                        continue
                    manifest["state"] = "recovered"
                    manifest["recovered_ms"] = observed
                    manifest["display_state"] = self._display(kind, "recovered")
                    manifest["updated_at_ms"] = now_ms
                    manifest["post_quality"] = quality
                    manifest["post_people"] = people
                    images = {}
                    if allow_images:
                        data = self._capture_role(rec, "recovery", "recovery.jpg", sample,
                                                  people, score, observed)
                        if data is not None:
                            images["recovery.jpg"] = data
                        elif not _people_clear(people):
                            manifest["missing_reason"] = manifest.get("missing_reason") or "recovery_people_or_visibility"
                    manifest["comparison"] = self._compare(rec, sample, people, score,
                                                           calibrated, hazards_available,
                                                           source_ok, observed, valid_observed)
                    self._open.pop(kind, None)
                    self._safe_enqueue(rec, images, now_ms)
                    self._changes.append({
                        "id": manifest["id"], "kind": kind, "state": "recovered",
                        "event_id": manifest.get("event_id"), "transition": "recovered"})
        return self._changes

    def _compare(self, rec, sample, people, score, calibrated, hazards_available,
                 source_ok, observed, valid_observed):
        manifest = rec["manifest"]
        pre = manifest.get("pre") or []
        first = manifest.get("roles", {}).get("first")
        post_quality = _quality(sample)
        reasons = []
        if not pre:
            reasons.append("无事前对照")
        if not calibrated:
            reasons.append("环境基准不足")
        if not hazards_available:
            reasons.append("烟火检测不可用")
        if not source_ok or not valid_observed:
            reasons.append("同源或时效不可确认")
        if not _people_clear(people):
            reasons.append("恢复画面人员或可见性未通过")
        if not first:
            reasons.append("首次合格图缺失")
        reliable = not reasons
        score_key = "smoke_score" if manifest["kind"] == "smoke" else "fire_score"
        base = (pre[-1]["quality"] if pre else (first or {}).get("quality") or manifest.get("quality", {}))
        result = {
            "reliable": reliable,
            "reasons": reasons,
            "note": "仅描述可见变化，不自动解除预警",
            "before_ms": pre[-1]["observed_ms"] if pre else manifest.get("first_observed_ms"),
            "after_ms": observed if type(observed) is int else None,
            "delta": {
                "mean": round(post_quality.get("mean", 0) - base.get("mean", 0), 2),
                "bright": round(post_quality.get("bright", 0) - base.get("bright", 0), 2),
                "dark": round(post_quality.get("dark", 0) - base.get("dark", 0), 2),
                "contrast": round(post_quality.get("contrast", 0) - base.get("contrast", 0), 2),
                score_key: round(float(score or 0.0) - float(manifest.get("peak_score", 0.0)), 2),
            },
            "people_before": ((first or {}).get("people") or manifest.get("first_people")),
            "people_after": people,
            "hazards": {score_key + "_after": float(score or 0.0),
                        "peak_" + score_key: float(manifest.get("peak_score", 0.0)),
                        "hazard_detector_available": bool(hazards_available)},
        }
        return result

    def end_round(self, now_ms, *, reason="ended"):
        """Finalize in-memory open records; already submitted records stay."""
        if self._open:
            for kind, rec in list(self._open.items()):
                manifest = rec["manifest"]
                if manifest.get("state") not in ("transient", "recovered", "ended"):
                    manifest["state"] = "ended" if manifest.get("state") == "confirmed" else "transient"
                    manifest["display_state"] = self._display(kind, manifest["state"])
                    manifest["ended_ms"] = now_ms if _valid_time(now_ms) else None
                    manifest["end_reason"] = reason
                    manifest["updated_at_ms"] = now_ms
                    self._safe_enqueue(rec, None, now_ms if _valid_time(now_ms) else 0)
            self._open.clear()
        self._pre.clear()

    def status(self):
        return {"available": self.available, "last_error": self.last_error,
                "dropped": self.dropped, "open": len(self._open)}

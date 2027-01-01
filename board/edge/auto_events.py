"""In-memory automatic-inspection events and independent delivery state.

This module performs no disk, network, camera, audio, or MAP I/O. It keeps only
the most recent event summaries and at most one original / one recapture frame
per retained event. JPEG bytes never appear in snapshots or cards.
"""
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import re
import secrets
import time
from typing import NamedTuple

from spiderman.agent.minicpm import (
    ANOMALY_CANDIDATES,
    ANOMALY_EVIDENCE,
    ANOMALY_UNCERTAINTIES,
)
from spiderman.notifications.watch_card import EVENT_ACTIONS, EVENT_VERSION, event_card


FIRE = "fire"
SMOKE_RESERVED = "smoke"
SUPPORTED_KINDS = (FIRE,)
EVENT_STATES = ("active", "recovered", "closed")
DELIVERY_STATUSES = ("pending", "accepted", "failed", "unknown", "skipped")
TERMINAL_STATUSES = ("accepted", "failed", "unknown", "skipped")
DELIVERY_CHANNELS = (
    "feishu_text", "feishu_card", "feishu_photo", "map_analysis",
    "safe_recapture", "recapture", "recapture_map", "voice",
)
PHOTO_CHANNELS = ("feishu_photo", "map_analysis", "safe_recapture")
RECAPTURE_CHANNELS = ("recapture", "recapture_map")
DELIVERY_LABELS = {
    "feishu_text": "飞书文字",
    "feishu_card": "飞书卡片",
    "feishu_photo": "飞书图片",
    "map_analysis": "MAP 分析",
    "safe_recapture": "安全补采分析",
    "recapture": "复拍",
    "recapture_map": "复拍 MAP",
    "voice": "语音请求",
}
DELIVERY_STATUS_LABELS = {
    "pending": "待发",
    "accepted": "平台已接收",
    "failed": "失败",
    "unknown": "结果未知",
    "skipped": "已跳过",
}
CHANNEL_ALIASES = {
    "text": "feishu_text",
    "feishu_text": "feishu_text",
    "card": "feishu_card",
    "feishu_card": "feishu_card",
    "feishu": "feishu_photo",
    "photo": "feishu_photo",
    "feishu_photo": "feishu_photo",
    "map": "map_analysis",
    "analysis": "map_analysis",
    "map_analysis": "map_analysis",
    "safe_recapture": "safe_recapture",
    "recapture_initial": "safe_recapture",
    "recapture": "recapture",
    "recapture_photo": "recapture",
    "recapture_map": "recapture_map",
    "voice": "voice",
}
FIRST_PHOTO_ALIASES = {
    "feishu": "feishu_photo",
    "photo": "feishu_photo",
    "feishu_photo": "feishu_photo",
    "map": "map_analysis",
    "analysis": "map_analysis",
    "map_analysis": "map_analysis",
    "safe_recapture": "safe_recapture",
    "recapture_initial": "safe_recapture",
}
RECAPTURE_PHOTO_ALIASES = {
    "recapture": "recapture",
    "recapture_photo": "recapture",
    "recapture_map": "recapture_map",
}

ANALYSIS_CANDIDATES = ANOMALY_CANDIDATES
ANALYSIS_EVIDENCE = ANOMALY_EVIDENCE
MODEL_UNCERTAINTIES = tuple(x for x in ANOMALY_UNCERTAINTIES if x)
SYSTEM_UNCERTAINTIES = (
    "模型超时", "结果过期", "输出超出约定范围", "来源或证据不匹配",
    "结果无效", "结果未知",
)
ANALYSIS_UNCERTAINTIES = MODEL_UNCERTAINTIES + SYSTEM_UNCERTAINTIES
_INVALIDATING_UNCERTAINTIES = {
    "模型超时", "结果过期", "输出超出约定范围", "来源或证据不匹配",
    "结果无效", "结果未知",
}
_SCREEN_EVIDENCE = {"可见显示器边框", "可见界面元素", "可见画面外延"}
_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
_SAFE_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_IDENTIFIER = re.compile(r"[^\s\x00-\x1f\x7f]{1,128}\Z")
_EVENT_ID = re.compile(r"EV-[0-9a-f]{8}\Z")
_TEXT_ACTIONS = EVENT_ACTIONS


def _safe_code(value, default="error"):
    if isinstance(value, str) and _SAFE_CODE.fullmatch(value):
        return value
    return default


def _safe_label(value, default="device"):
    if isinstance(value, str) and _SAFE_LABEL.fullmatch(value):
        return value
    return default


def _visible_id(value):
    if not isinstance(value, str):
        return "无"
    cleaned = re.sub(r"[^A-Za-z0-9_.:-]", "_", value)
    return cleaned[:40] or "无"


def _valid_identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _valid_jpeg(value):
    return (isinstance(value, bytes) and len(value) >= 4
            and value.startswith(b"\xff\xd8\xff") and value.endswith(b"\xff\xd9"))


def _timestamp(stamp):
    if type(stamp) is not int or stamp < 0:
        return "时间不明"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(stamp / 1000 + 8 * 3600)) + " 北京时间"


def _short_stamp(stamp):
    if type(stamp) is not int or stamp < 0:
        return "时间不明"
    return time.strftime("%H:%M:%S", time.gmtime(stamp / 1000 + 8 * 3600)) + " 北京时间"


def _safe_recapture_text(event):
    stamp = _get(event, "safe_recapture_observed_ms")
    if type(stamp) is not int:
        stamp = _get(event, "safe_recapture_at")
    return ("安全补采：已取得符合条件的新帧（" + _timestamp(stamp) +
            "）；原始触发记录保留。")


def _safe_recapture_brief(event):
    stamp = _get(event, "safe_recapture_observed_ms")
    if type(stamp) is not int:
        stamp = _get(event, "safe_recapture_at")
    return "安全补采：已取得新帧（" + _short_stamp(stamp) + "）"


def _canonical_channel(channel):
    if not isinstance(channel, str):
        return None
    return CHANNEL_ALIASES.get(channel)


def _truthy(value):
    if callable(value):
        try:
            value = value()
        except Exception:
            return False
    return value is True


def _age_problem(observed_ms, now_ms, max_age_ms):
    if (type(observed_ms) is not int or observed_ms < 0
            or type(now_ms) is not int or now_ms < 0):
        return "invalid_frame_time"
    age = now_ms - observed_ms
    if age < 0:
        return "frame_time_future"
    if age > max_age_ms:
        return "frame_stale"
    return ""


def _auto_enabled(policy, name):
    if policy is None:
        return False
    auto = getattr(policy, "auto", None)
    candidates = (auto, policy) if auto is not None and auto is not policy else (policy,)
    for obj in candidates:
        prop = name + "_enabled"
        if hasattr(obj, prop):
            try:
                if getattr(obj, prop) is True:
                    return True
            except Exception:
                continue
        if isinstance(obj, Mapping):
            if prop in obj:
                if obj[prop] is True:
                    return True
                continue
            if obj.get(name) is not True:
                continue
            capture = obj.get("capture") is True or obj.get("capture_enabled") is True
            if name not in ("capture", "voice") and not capture:
                continue
            if obj.get(name + "_paused") is True:
                continue
            if name == "recapture_map" and (
                    obj.get("recapture") is not True or obj.get("map") is not True):
                continue
            return True
    return False


def _people_safe(people_state, *, source=None):
    missing = object()

    def read(*names):
        for name in names:
            if isinstance(people_state, Mapping):
                if name in people_state:
                    return people_state[name]
            elif hasattr(people_state, name):
                return getattr(people_state, name)
        return missing

    if isinstance(people_state, bool):
        return (True, "ok") if people_state else (False, "people_not_clear")
    if people_state is None:
        return False, "people_unknown"

    clear = read("clear", "people_clear")
    available = read("available", "people_available")
    candidate = read("person_candidate", "candidate")
    boxes = read("boxes", "person_boxes")
    stable = read("stable", "stable_count", "people_stable")
    people_count = read("people", "people_count", "count")
    obstructed = read("obstructed", "occluded", "blocked")
    frame_ok = read("frame_ok", "frame_valid", "frame_matches", "matches")
    source_ok = read("source_ok",)
    frame_source = read("frame_source", "frame_source_id")
    other_task = read("other_task", "other_task_active")

    if clear is not missing and clear is not True:
        return False, "people_not_clear"
    if available is not missing and available is not True:
        return False, "people_detection_unavailable"
    if candidate is not missing and candidate is not False:
        return False, "person_candidate"
    if boxes is not missing:
        try:
            if boxes is None or len(boxes) != 0:
                return False, "people_present"
        except TypeError:
            if boxes is not False and boxes != 0:
                return False, "people_present"
    if stable is not missing and stable not in (0, None):
        return False, "stable_people_not_zero"
    if people_count is not missing and people_count not in (0, None):
        return False, "people_present"
    if obstructed is True:
        return False, "occluded"
    if frame_ok is not missing and frame_ok is not True:
        return False, "frame_mismatch"
    if source_ok is not missing and source_ok is not True:
        return False, "source_mismatch"
    if frame_source is not missing and source is not None and frame_source != source:
        return False, "source_mismatch"
    if other_task is True:
        return False, "other_task_active"

    explicit_clear = clear is True
    explicit_empty = (available is True and boxes is not missing and boxes is not None)
    if not (explicit_clear or explicit_empty):
        return False, "people_unknown"
    return True, "ok"


def channels(event, *, policy, access_policy, armed, online, map_key_available,
             now_ms, people_state, other_task=False):
    """Return independent (allowed, safe_reason) decisions for one event.

    ``policy`` is the current round's ``AutoPolicy`` (or a compatible mapping).
    Phone pause bits are represented by the effective *_enabled properties, so
    they can only close channels. Original media permission is still checked
    for Feishu through ``access_policy.enabled("回图")``.
    """
    result = {}

    def set_all(reason):
        for key in ("capture", "feishu", "map", "recapture", "recapture_map", "voice"):
            result[key] = (False, reason)

    if event is None or not isinstance(event, AutoEvent):
        set_all("event_missing")
        return result
    if type(now_ms) is not int or now_ms < 0:
        set_all("invalid_time")
        return result

    access = access_policy
    if hasattr(access_policy, "policy") and not hasattr(access_policy, "enabled"):
        access = access_policy.policy
    access_error = bool(getattr(access_policy, "error", ""))
    privacy = bool(getattr(access, "privacy", False)) if access is not None else True
    if access_policy is None or access is None:
        set_all("no_access_policy")
        return result
    if access_error:
        set_all("access_error")
        return result
    if privacy:
        set_all("privacy")
        return result
    if event.cancelled_at is not None:
        set_all("event_revoked")
        return result
    if not _truthy(armed):
        set_all("not_armed")
        return result

    cap = _auto_enabled(policy, "capture")
    photo_grant = False
    try:
        photo_grant = access.enabled("回图") is True
    except Exception:
        photo_grant = False
    online_ok = _truthy(online)
    map_key_ok = _truthy(map_key_available)
    other = other_task is True
    state_ok = event.state != "closed"
    people_ok, people_reason = _people_safe(people_state, source=event.source)

    # capture: in-memory event image only; still requires this round's grant.
    if not cap:
        result["capture"] = (False, "capture_not_granted")
    elif not state_ok:
        result["capture"] = (False, "event_closed")
    else:
        result["capture"] = (True, "ok")

    def image_frame_gate():
        if not state_ok:
            return "event_closed"
        if event.photo is None:
            return "no_event_photo"
        return _age_problem(event.observed_ms, now_ms, event.max_age_ms)

    # Feishu image delivery additionally needs the original 回图 permission.
    if not cap:
        result["feishu"] = (False, "capture_not_granted")
    elif not _auto_enabled(policy, "feishu"):
        result["feishu"] = (False, "feishu_not_granted_or_paused")
    elif not photo_grant:
        result["feishu"] = (False, "photo_permission_missing")
    elif not online_ok:
        result["feishu"] = (False, "offline")
    elif not state_ok:
        result["feishu"] = (False, "event_closed")
    elif event.photo is None:
        result["feishu"] = (False, "no_event_photo")
    else:
        age = image_frame_gate()
        if age:
            result["feishu"] = (False, age)
        elif not people_ok:
            result["feishu"] = (False, people_reason)
        else:
            result["feishu"] = (True, "ok")

    # MAP analysis is independent of Feishu's original 回图 permission.
    if not cap:
        result["map"] = (False, "capture_not_granted")
    elif not _auto_enabled(policy, "map"):
        result["map"] = (False, "map_not_granted_or_paused")
    elif not map_key_ok:
        result["map"] = (False, "map_key_missing")
    elif not online_ok:
        result["map"] = (False, "offline")
    elif other:
        result["map"] = (False, "other_task_active")
    elif not state_ok:
        result["map"] = (False, "event_closed")
    elif event.photo is None:
        result["map"] = (False, "no_event_photo")
    else:
        age = image_frame_gate()
        if age:
            result["map"] = (False, age)
        elif not people_ok:
            result["map"] = (False, people_reason)
        else:
            result["map"] = (True, "ok")

    # Automatic recapture: only after recovery, within the granted source.
    recapture_state = event.recapture.status
    recapture_base_reason = ""
    if not cap:
        recapture_base_reason = "capture_not_granted"
    elif not _auto_enabled(policy, "recapture"):
        recapture_base_reason = "recapture_not_granted_or_paused"
    elif not online_ok:
        recapture_base_reason = "offline"
    elif not state_ok:
        recapture_base_reason = "event_closed"
    elif event.state != "recovered":
        recapture_base_reason = "not_recovered"
    elif recapture_state in ("observed", "cancelled"):
        recapture_base_reason = "recapture_unavailable"
    elif not people_ok:
        recapture_base_reason = people_reason
    if recapture_base_reason:
        result["recapture"] = (False, recapture_base_reason)
    else:
        result["recapture"] = (True, "ok")

    if not cap:
        result["recapture_map"] = (False, "capture_not_granted")
    elif not _auto_enabled(policy, "recapture_map"):
        result["recapture_map"] = (False, "recapture_map_not_granted_or_paused")
    elif not map_key_ok:
        result["recapture_map"] = (False, "map_key_missing")
    elif not online_ok:
        result["recapture_map"] = (False, "offline")
    elif other:
        result["recapture_map"] = (False, "other_task_active")
    elif not state_ok:
        result["recapture_map"] = (False, "event_closed")
    elif event.state != "recovered":
        result["recapture_map"] = (False, "not_recovered")
    elif recapture_state in ("observed", "cancelled"):
        result["recapture_map"] = (False, "recapture_unavailable")
    elif not people_ok:
        result["recapture_map"] = (False, people_reason)
    else:
        result["recapture_map"] = (True, "ok")

    # Local fixed voice warning is independent of capture/Feishu/MAP grants.
    if not _auto_enabled(policy, "voice"):
        result["voice"] = (False, "voice_not_granted_or_paused")
    elif not online_ok:
        result["voice"] = (False, "offline")
    elif not state_ok:
        result["voice"] = (False, "event_closed")
    else:
        result["voice"] = (True, "ok")
    return result


@dataclass
class DeliveryState:
    status: str = "pending"
    attempts: int = 0
    token: str | None = field(default=None, repr=False)
    attempted_at: int | None = None
    updated_at: int | None = None
    detail: str = ""
    confirmed_at: int | None = None

    def summary(self):
        return {
            "status": self.status,
            "attempts": self.attempts,
            "attempted_at": self.attempted_at,
            "updated_at": self.updated_at,
            "detail": self.detail,
            "confirmed_at": self.confirmed_at,
        }


@dataclass
class RecaptureState:
    status: str = "none"  # none / waiting / requested / observed / cancelled
    requested_at: int | None = None
    manual: bool = False
    completed_at: int | None = None
    cancelled_at: int | None = None
    cancel_reason: str = ""
    token: str | None = field(default=None, repr=False)

    def summary(self):
        return {
            "status": self.status,
            "requested_at": self.requested_at,
            "manual": self.manual,
            "completed_at": self.completed_at,
            "cancelled_at": self.cancelled_at,
            "cancel_reason": self.cancel_reason,
        }


@dataclass
class AutoEvent:
    id: str
    round_id: str
    source: str
    kind: str
    created_at: int
    observed_ms: int
    task_id: str
    evidence_id: str
    grant_version: int
    max_age_ms: int = field(default=2000, repr=False)
    state: str = "active"
    capture_reason: str = "ok"
    photo: bytes | None = field(default=None, repr=False, compare=False)
    recovered_at: int | None = None
    closed_at: int | None = None
    close_reason: str = ""
    cancelled_at: int | None = None
    handled_at: int | None = None
    handled_by: str = ""
    handler_ref: str = field(default="", repr=False)
    conclusion: str = ""
    conclusion_at: int | None = None
    review_requested_at: int | None = None
    broadcast_stopped_at: int | None = None
    analysis: dict | None = None
    recapture_analysis: dict | None = None
    recapture: RecaptureState = field(default_factory=RecaptureState)
    recapture_photo: bytes | None = field(default=None, repr=False, compare=False)
    recapture_observed_ms: int | None = None
    recapture_task_id: str = ""
    recapture_evidence_id: str = ""
    safe_recapture_used: bool = False
    safe_recapture_reason: str = ""
    safe_recapture_at: int | None = None
    safe_recapture_observed_ms: int | None = None
    analysis_pending: bool = False
    trigger_hint: str = field(default="", repr=False)
    deliveries: dict = field(
        default_factory=lambda: {name: DeliveryState() for name in DELIVERY_CHANNELS}
    )

    def to_summary(self):
        return {
            "id": self.id,
            "round_id": self.round_id,
            "source": self.source,
            "kind": self.kind,
            "created_at": self.created_at,
            "observed_ms": self.observed_ms,
            "task_id": self.task_id,
            "evidence_id": self.evidence_id,
            "grant_version": self.grant_version,
            "state": self.state,
            "capture_reason": self.capture_reason,
            "recovered_at": self.recovered_at,
            "closed_at": self.closed_at,
            "close_reason": self.close_reason,
            "cancelled_at": self.cancelled_at,
            "handled_at": self.handled_at,
            "handled_by": self.handled_by,
            "conclusion": self.conclusion,
            "conclusion_at": self.conclusion_at,
            "review_requested_at": self.review_requested_at,
            "broadcast_stopped_at": self.broadcast_stopped_at,
            "photo_available": self.photo is not None,
            "recapture": self.recapture.summary(),
            "recapture_photo_available": self.recapture_photo is not None,
            "recapture_observed_ms": self.recapture_observed_ms,
            "recapture_task_id": self.recapture_task_id,
            "recapture_evidence_id": self.recapture_evidence_id,
            "safe_recapture_used": self.safe_recapture_used,
            "safe_recapture_reason": self.safe_recapture_reason,
            "safe_recapture_at": self.safe_recapture_at,
            "safe_recapture_observed_ms": self.safe_recapture_observed_ms,
            "analysis_pending": self.analysis_pending,
            "analysis": _copy_analysis(self.analysis),
            "recapture_analysis": _copy_analysis(self.recapture_analysis),
            "deliveries": {name: self.deliveries[name].summary()
                           for name in DELIVERY_CHANNELS},
        }


@dataclass(frozen=True)
class AutoNotice:
    kind: str
    event_id: str
    payload: object
    permitted: Callable[[], bool]
    options: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in ("card", "text", "photo"):
            raise ValueError("invalid notice kind")
        if not callable(self.permitted):
            raise ValueError("notice permission must be callable")


class HandleResult(NamedTuple):
    text: str
    action: str = ""
    ok: bool = True
    event_id: str | None = None


@dataclass
class _PhotoClaim:
    event_id: str
    channel: str
    token: str
    which: str  # first / recapture / safe


def _copy_analysis(value):
    if not isinstance(value, dict):
        return None
    return {
        "candidate": value.get("candidate", "无法判断"),
        "evidence": list(value.get("evidence", ())),
        "uncertainty": value.get("uncertainty", ""),
        "extra_uncertainty": list(value.get("extra_uncertainty", ())),
        "recorded_at": value.get("recorded_at"),
    }


def _normalise_analysis(result, *, now_ms):
    """Keep only fixed model enums. Unknown text becomes a fixed invalid reason."""
    if result is None:
        return None
    if isinstance(result, Mapping):
        candidate = result.get("candidate")
        evidence = result.get("evidence", ())
        uncertainty = result.get("uncertainty", "")
        if uncertainty in (None, ""):
            extra = result.get("uncertainty_extra", result.get("extra_uncertainty", ()))
        else:
            extra = result.get("uncertainty_extra", result.get("extra_uncertainty", ()))
    else:
        candidate = getattr(result, "candidate", None)
        evidence = getattr(result, "evidence", ())
        uncertainty = getattr(result, "uncertainty", "")
        extra = getattr(result, "extra_uncertainty", ())

    extras = []
    invalid = False
    if candidate not in ANALYSIS_CANDIDATES:
        candidate = "无法判断"
        invalid = True
    if isinstance(evidence, str) or not isinstance(evidence, (tuple, list)):
        evidence = ()
        invalid = True
    else:
        cleaned = []
        for item in evidence:
            if item not in ANALYSIS_EVIDENCE or item in cleaned:
                invalid = True
                continue
            cleaned.append(item)
        if len(cleaned) > 6:
            cleaned = cleaned[:6]
            invalid = True
        evidence = tuple(cleaned)
    if uncertainty in (None, ""):
        uncertainty = ""
    elif uncertainty in MODEL_UNCERTAINTIES or uncertainty in SYSTEM_UNCERTAINTIES:
        uncertainty = uncertainty
    else:
        uncertainty = ""
        invalid = True
    if extra in (None, ""):
        extras = []
    elif isinstance(extra, str):
        extras = [extra] if extra in ANALYSIS_UNCERTAINTIES else []
        if extra and not extras:
            invalid = True
    elif isinstance(extra, (tuple, list)):
        extras = []
        for item in extra:
            if item in ANALYSIS_UNCERTAINTIES and item not in extras:
                extras.append(item)
            else:
                invalid = True
    else:
        extras = []
        invalid = True
    if invalid:
        candidate = "无法判断"
        extras = list(dict.fromkeys(extras + ["输出超出约定范围"]))
    uncertain_model = {
        "依据不足", "证据冲突", "画面不清晰", "无法判断来源",
    }
    conflicting_evidence = {"证据冲突", "无可见屏幕依据"}
    if candidate == "疑似屏幕内容":
        if not (_SCREEN_EVIDENCE & set(evidence)):
            extras = list(dict.fromkeys(extras + ["依据不足"]))
            candidate = "无法判断"
            evidence = ()
        elif (uncertainty in uncertain_model
              or any(item in conflicting_evidence for item in evidence)
              or any(item in uncertain_model for item in extras)):
            extras = list(dict.fromkeys(extras + ["依据不足"]))
            candidate = "无法判断"
            evidence = ()
    elif candidate == "未见明确火焰":
        if (uncertainty in uncertain_model
                or any(item in conflicting_evidence or item == "画面依据不足"
                       for item in evidence)
                or any(item in uncertain_model for item in extras)):
            candidate = "无法判断"
            evidence = ()
    if (uncertainty in _INVALIDATING_UNCERTAINTIES
            or any(item in _INVALIDATING_UNCERTAINTIES for item in extras)):
        candidate = "无法判断"
        evidence = ()
    if candidate == "无法判断" and not uncertainty and not extras:
        extras = ["结果无效"]
    return {
        "candidate": candidate,
        "evidence": evidence,
        "uncertainty": uncertainty,
        "extra_uncertainty": tuple(extras),
        "recorded_at": now_ms,
    }


def _analysis_view(value):
    if not isinstance(value, dict):
        return None
    candidate = value.get("candidate", "无法判断")
    if candidate not in ANALYSIS_CANDIDATES:
        candidate = "无法判断"
    evidence = value.get("evidence", ())
    if not isinstance(evidence, (tuple, list)):
        evidence = ()
    evidence = tuple(dict.fromkeys(
        item for item in evidence
        if isinstance(item, str) and item in ANALYSIS_EVIDENCE
    ))
    uncertainty = value.get("uncertainty", "")
    if not isinstance(uncertainty, str) or uncertainty not in MODEL_UNCERTAINTIES:
        uncertainty = ""
    extra = value.get("extra_uncertainty", ())
    if isinstance(extra, str):
        extra = (extra,)
    if not isinstance(extra, (tuple, list)):
        extra = ()
    extra = tuple(dict.fromkeys(
        item for item in extra
        if isinstance(item, str) and item in ANALYSIS_UNCERTAINTIES
    ))
    recorded = value.get("recorded_at")
    return {
        "candidate": candidate,
        "evidence": evidence,
        "uncertainty": uncertainty,
        "extra_uncertainty": extra,
        "recorded_at": recorded if type(recorded) is int else None,
    }


def _identifiers(prefix):
    """Local correlation IDs only. Callback credentials stay independently random."""
    value = secrets.randbits(32)
    # An odd stride visits each 32-bit value once. No retained ID set,
    # no reuse within this instance, even across disarms and reconnects.
    stride = secrets.randbits(32) | 1
    for _ in range(1 << 32):
        yield f"{prefix}-{value:08x}"
        value = (value + stride) & 0xffffffff
    raise RuntimeError("event identifier space exhausted")


class AutoEvents:
    def __init__(self, source, *, clock=time.monotonic, wall_clock=time.time,
                 max_events=10, max_photo_age_ms=2000, recapture_delay_ms=5000):
        if not isinstance(source, str) or not source.strip() or len(source) > 64:
            raise ValueError("invalid event source")
        if not callable(clock) or not callable(wall_clock):
            raise ValueError("invalid clocks")
        if type(max_events) is not int or not 1 <= max_events <= 100:
            raise ValueError("invalid max_events")
        if (type(max_photo_age_ms) is not int or not 0 <= max_photo_age_ms <= 60000
                or type(recapture_delay_ms) is not int
                or not 0 <= recapture_delay_ms <= 600000):
            raise ValueError("invalid event timing")
        self.source = source
        self.clock = clock
        self.wall_clock = wall_clock
        self.max_events = max_events
        self.max_photo_age_ms = max_photo_age_ms
        self.recapture_delay_ms = recapture_delay_ms
        self._events = OrderedDict()
        self._used_tasks = set()
        self._used_evidence = set()
        self._event_ids = _identifiers("EV")
        self._round_ids = _identifiers("RD")
        # Each channel may hold at most one claim/token against the same
        # retained bytes. Feishu and MAP uploads can therefore proceed
        # independently without duplicating the image payload.
        self._inflight: dict[tuple[str, str], _PhotoClaim] = {}
        self._counter = 0
        self.round_id = ""
        self.start_round()

    # ----- round and event lifecycle -----------------------------------------

    def _now_ms(self):
        return max(0, int(round(self.wall_clock() * 1000)))

    def start_round(self):
        self.round_id = next(self._round_ids)
        self._events.clear()
        self._used_tasks.clear()
        self._used_evidence.clear()
        self._inflight.clear()
        self._counter = 0
        return self.round_id

    def reset(self):
        return self.start_round()

    def _new_event_id(self):
        return next(self._event_ids)

    def _active_duplicate(self, kind):
        return any(e.kind == kind and e.state == "active"
                   for e in self._events.values())

    def _trim(self):
        while len(self._events) > self.max_events:
            old_id, old = self._events.popitem(last=False)
            for key in [key for key in self._inflight if key[0] == old_id]:
                self._inflight.pop(key, None)
            old.photo = None
            old.recapture_photo = None

    def _frame_info(self, sample, now_ms, observed_ms=None, *, source_ok=True):
        if source_ok is not True:
            return None, "source_mismatch"
        frame = getattr(sample, "frame", None)
        if frame is None:
            return None, "missing_frame"
        if getattr(frame, "source_id", None) != self.source:
            return None, "source_mismatch"
        observed = getattr(frame, "observed_at_ms", None) if observed_ms is None else observed_ms
        if type(observed) is not int or observed < 0:
            return None, "invalid_frame_time"
        age = _age_problem(observed, now_ms, self.max_photo_age_ms)
        if age:
            return None, age
        task_id = getattr(frame, "task_id", None)
        evidence_id = getattr(frame, "evidence_id", None)
        if not _valid_identifier(task_id) or not _valid_identifier(evidence_id):
            return None, "invalid_evidence"
        jpeg = getattr(sample, "jpeg", None)
        if not _valid_jpeg(jpeg):
            return None, "invalid_jpeg"
        return {
            "observed_ms": observed,
            "task_id": task_id,
            "evidence_id": evidence_id,
            "jpeg": jpeg,
        }, "ok"

    @staticmethod
    def _people_reject(sample, *, people_clear, people_available, person_candidate,
                       stable_people=0):
        if people_available is not True or getattr(sample, "people_available", True) is not True:
            return "people_detection_unavailable"
        if person_candidate is True or getattr(sample, "person_candidate", False) is True:
            return "person_candidate"
        boxes = getattr(sample, "boxes", ())
        try:
            if boxes is None or len(boxes) != 0:
                return "people_present"
        except TypeError:
            if boxes:
                return "people_present"
        for value in (stable_people,
                      getattr(sample, "stable_people", 0),
                      getattr(sample, "people_stable", 0)):
            if value not in (0, None):
                return "stable_people_not_zero"
        if people_clear is not True or getattr(sample, "clear", True) is not True:
            return "people_not_clear"
        return ""

    def open_event(self, kind, sample, *, observed_ms=None, people_clear,
                   people_available=True, person_candidate=False, source_ok=True,
                   grant_version=0, round_id=None, stable_people=0):
        if kind not in SUPPORTED_KINDS:
            return None, "unsupported_kind"
        if round_id is not None and round_id != self.round_id:
            return None, "stale_round"
        if self._active_duplicate(kind):
            return None, "duplicate_active"
        now_ms = self._now_ms()
        info, reason = self._frame_info(sample, now_ms, observed_ms, source_ok=source_ok)
        if reason != "ok":
            return None, reason
        people = self._people_reject(
            sample, people_clear=people_clear, people_available=people_available,
            person_candidate=person_candidate, stable_people=stable_people,
        )
        if people:
            return None, people
        if (info["task_id"] in self._used_tasks
                or info["evidence_id"] in self._used_evidence):
            return None, "reused_evidence"

        self._cancel_recurrence_recaptures(now_ms)
        event = AutoEvent(
            id=self._new_event_id(), round_id=self.round_id, source=self.source,
            kind=kind, created_at=now_ms, observed_ms=info["observed_ms"],
            task_id=info["task_id"], evidence_id=info["evidence_id"],
            grant_version=grant_version if type(grant_version) is int else 0,
            max_age_ms=self.max_photo_age_ms, photo=info["jpeg"],
        )
        self._events[event.id] = event
        self._used_tasks.add(info["task_id"])
        self._used_evidence.add(info["evidence_id"])
        self._trim()
        return event, "ok"

    def open_text_event(self, kind, sample=None, *, observed_ms=None,
                        reason="text_only", grant_version=0, round_id=None):
        """Create a text-only event when an image cannot be safely captured."""
        if kind not in SUPPORTED_KINDS:
            return None, "unsupported_kind"
        if round_id is not None and round_id != self.round_id:
            return None, "stale_round"
        if self._active_duplicate(kind):
            return None, "duplicate_active"
        now_ms = self._now_ms()
        frame = getattr(sample, "frame", None)
        task_id = getattr(frame, "task_id", "")
        evidence_id = getattr(frame, "evidence_id", "")
        if not _valid_identifier(task_id):
            task_id = ""
        if not _valid_identifier(evidence_id):
            evidence_id = ""
        if type(observed_ms) is int and 0 <= observed_ms <= now_ms:
            observed = observed_ms
        else:
            frame_observed = getattr(frame, "observed_at_ms", None)
            observed = (frame_observed if type(frame_observed) is int
                        and 0 <= frame_observed <= now_ms else now_ms)
        self._cancel_recurrence_recaptures(now_ms)
        event = AutoEvent(
            id=self._new_event_id(), round_id=self.round_id, source=self.source,
            kind=kind, created_at=now_ms, observed_ms=observed,
            task_id=task_id, evidence_id=evidence_id,
            grant_version=grant_version if type(grant_version) is int else 0,
            max_age_ms=self.max_photo_age_ms, capture_reason=_safe_code(reason, "text_only"),
        )
        self._events[event.id] = event
        self._trim()
        return event, "ok"

    def recover(self, event_id, observed_ms, *, round_id=None):
        event = self.get(event_id, round_id=round_id)
        if event is None or event.state == "closed":
            return False
        if type(observed_ms) is not int or observed_ms < 0:
            return False
        if event.state == "recovered":
            return observed_ms >= event.recovered_at
        if observed_ms < event.observed_ms:
            return False
        event.state = "recovered"
        event.recovered_at = observed_ms
        if event.recapture.status == "none":
            event.recapture.status = "waiting"
        return True

    def mark_closed(self, event_id, now_ms=None, reason="", *, round_id=None):
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return False
        if event.state == "closed":
            return True
        at = self._now_ms() if now_ms is None else now_ms
        if type(at) is not int or at < 0:
            return False
        event.state = "closed"
        event.closed_at = at
        event.close_reason = _safe_code(reason, "closed")
        self._drop_photos(event)
        if event.recapture.status in ("waiting", "requested"):
            self._cancel_recapture_state(event, at, "closed")
        return True

    def active(self, kind=None):
        return tuple(event for event in self._events.values()
                     if event.state == "active" and (kind is None or event.kind == kind))

    def get(self, event_id, *, round_id=None):
        if round_id is not None and round_id != self.round_id:
            return None
        if not isinstance(event_id, str):
            return None
        event = self._events.get(event_id)
        if event is None or event.round_id != self.round_id:
            return None
        return event

    def snapshot(self):
        return [event.to_summary()
                for event in list(self._events.values())[-self.max_events:]]

    # ----- channel permissions -----------------------------------------------

    def channels(self, event, *, policy, access_policy, armed, online,
                 map_key_available, now_ms, people_state, other_task=False):
        if isinstance(event, str):
            event = self.get(event)
        return channels(
            event, policy=policy, access_policy=access_policy, armed=armed,
            online=online, map_key_available=map_key_available,
            now_ms=now_ms, people_state=people_state, other_task=other_task,
        )

    # ----- photo custody and delivery ----------------------------------------

    def _new_token(self, prefix="AT"):
        self._counter += 1
        return prefix + "-" + secrets.token_hex(6) + "-" + format(self._counter, "x")

    def _drop_photos(self, event):
        event.photo = None
        event.recapture_photo = None
        for key in [key for key in self._inflight if key[0] == event.id]:
            self._inflight.pop(key, None)

    def _call_permitted(self, permitted):
        if not callable(permitted):
            return False
        try:
            return permitted() is True
        except Exception:
            return False

    def take_photo(self, event_id, now_ms, permitted, *, channel="feishu",
                   round_id=None):
        target = FIRST_PHOTO_ALIASES.get(channel)
        if target is None:
            return None, "wrong_photo_channel"
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return None, "event_missing"
        if event.cancelled_at is not None:
            return None, "event_revoked"
        if event.state == "closed":
            return None, "event_closed"
        if event.photo is None:
            return None, "no_event_photo"
        delivery = event.deliveries[target]
        if delivery.attempts > 0:
            return None, "photo_already_taken"
        if (event.id, target) in self._inflight:
            return None, "photo_in_flight"
        age = _age_problem(event.observed_ms, now_ms, self.max_photo_age_ms)
        if age:
            return None, age
        if not self._call_permitted(permitted):
            return None, "not_permitted"
        token = self._new_token()
        delivery.status = "pending"
        delivery.attempts = 1
        delivery.token = token
        delivery.attempted_at = now_ms
        delivery.updated_at = now_ms
        delivery.detail = ""
        self._inflight[(event.id, target)] = _PhotoClaim(event.id, target, token, "first")
        return event.photo, "ok"

    def take_recapture_photo(self, event_id, now_ms, permitted, *,
                             channel="recapture", round_id=None):
        target = RECAPTURE_PHOTO_ALIASES.get(channel)
        if target is None:
            return None, "wrong_photo_channel"
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return None, "event_missing"
        if event.cancelled_at is not None:
            return None, "event_revoked"
        if event.recapture.status != "observed" or event.recapture_photo is None:
            return None, "no_recapture_photo"
        delivery = event.deliveries[target]
        if delivery.attempts > 0:
            return None, "photo_already_taken"
        if (event.id, target) in self._inflight:
            return None, "photo_in_flight"
        age = _age_problem(event.recapture_observed_ms, now_ms, self.max_photo_age_ms)
        if age:
            return None, age
        if not self._call_permitted(permitted):
            return None, "not_permitted"
        token = self._new_token()
        delivery.status = "pending"
        delivery.attempts = 1
        delivery.token = token
        delivery.attempted_at = now_ms
        delivery.updated_at = now_ms
        delivery.detail = ""
        self._inflight[(event.id, target)] = _PhotoClaim(event.id, target, token, "recapture")
        return event.recapture_photo, "ok"

    def release_photo(self, event_id, *, channel=None, round_id=None):
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return False
        released = False
        if channel is None or channel == "all":
            released = event.photo is not None or event.recapture_photo is not None
            self._drop_photos(event)
            return released
        target = FIRST_PHOTO_ALIASES.get(channel)
        if target is not None:
            released = event.photo is not None
            event.photo = None
            for key in [key for key in self._inflight
                        if key[0] == event.id and key[1] in PHOTO_CHANNELS]:
                self._inflight.pop(key, None)
            return released
        target = RECAPTURE_PHOTO_ALIASES.get(channel)
        if target is not None:
            released = event.recapture_photo is not None
            event.recapture_photo = None
            for key in [key for key in self._inflight
                        if key[0] == event.id and key[1] in RECAPTURE_CHANNELS]:
                self._inflight.pop(key, None)
            return released
        return False

    def begin_delivery(self, event_id, channel, *, at=None, round_id=None):
        target = _canonical_channel(channel)
        if target is None:
            return None
        event = self.get(event_id, round_id=round_id)
        if event is None or event.cancelled_at is not None or event.state == "closed":
            return None
        state = event.deliveries[target]
        if state.attempts > 0:
            return None
        stamp = self._now_ms() if at is None else at
        if type(stamp) is not int or stamp < 0:
            return None
        token = self._new_token()
        state.status = "pending"
        state.attempts = 1
        state.token = token
        state.attempted_at = stamp
        state.updated_at = stamp
        state.detail = ""
        return token

    def delivery_token(self, event_id, channel, *, round_id=None):
        target = _canonical_channel(channel)
        event = self.get(event_id, round_id=round_id)
        if target is None or event is None:
            return None
        return event.deliveries[target].token

    def _release_claim_and_maybe_photo(self, event, target, status):
        if target == "safe_recapture":
            self._inflight.pop((event.id, target), None)
            if status in TERMINAL_STATUSES or event.cancelled_at is not None:
                event.photo = None
        elif target in PHOTO_CHANNELS:
            self._inflight.pop((event.id, target), None)
            # safe_recapture belongs to the safe-recapture flow only; a normal
            # event must not wait forever on its untouched delivery slot.
            names = [name for name in PHOTO_CHANNELS
                     if name != "safe_recapture" or event.safe_recapture_used]
            states = [event.deliveries[name] for name in names]
            if (event.cancelled_at is not None or event.photo is None
                    or all(state.status in TERMINAL_STATUSES for state in states)):
                event.photo = None
        elif target in RECAPTURE_CHANNELS:
            self._inflight.pop((event.id, target), None)
            states = [event.deliveries[name] for name in RECAPTURE_CHANNELS]
            if (event.cancelled_at is not None or event.recapture_photo is None
                    or all(state.status in TERMINAL_STATUSES for state in states)):
                event.recapture_photo = None

    def mark_delivery(self, event_id, channel, status, detail="", at=None, *,
                      attempt=None, round_id=None):
        target = _canonical_channel(channel)
        if target is None or status not in DELIVERY_STATUSES:
            return False
        event = self.get(event_id, round_id=round_id)
        if event is None or event.cancelled_at is not None:
            return False
        if target in PHOTO_CHANNELS and event.photo is None and status == "pending":
            return False
        stamp = self._now_ms() if at is None else at
        if type(stamp) is not int or stamp < 0:
            return False
        state = event.deliveries[target]
        active_token = state.token
        if attempt is not None:
            if active_token is None or attempt != active_token:
                return False
        if status in TERMINAL_STATUSES:
            if state.status == status and state.attempts > 0 and active_token is None:
                return attempt is None
            if active_token is None and state.attempts > 0 and state.status in TERMINAL_STATUSES:
                return False
            if state.attempts == 0:
                # Direct bookkeeping call without an explicit begin/take.
                state.attempts = 1
                state.attempted_at = stamp
            state.status = status
            state.detail = _safe_code(detail, "result")
            state.updated_at = stamp
            state.token = None
            self._release_claim_and_maybe_photo(event, target, status)
            return True
        if status == "pending":
            state.status = "pending"
            state.updated_at = stamp
            if detail:
                state.detail = _safe_code(detail, "pending")
            if state.attempts == 0:
                state.attempts = 1
                state.attempted_at = stamp
                state.token = self._new_token()
            return True
        return False

    def mark_user_confirmed(self, event_id, channel, at=None, *, round_id=None):
        target = _canonical_channel(channel)
        event = self.get(event_id, round_id=round_id)
        if target is None or event is None:
            return False
        state = event.deliveries[target]
        if state.status != "accepted":
            return False
        stamp = self._now_ms() if at is None else at
        if type(stamp) is not int or stamp < 0:
            return False
        if state.confirmed_at is None:
            state.confirmed_at = stamp
        return True

    def clear_pending(self, reason="revoked", *, now_ms=None):
        """Drop pending images/tasks and fence all late results for old events."""
        stamp = self._now_ms() if now_ms is None else now_ms
        if type(stamp) is not int or stamp < 0:
            stamp = self._now_ms()
        code = _safe_code(reason, "revoked")
        cleared = 0
        for event in self._events.values():
            event.cancelled_at = stamp if event.cancelled_at is None else event.cancelled_at
            if event.state != "closed":
                event.state = "closed"
                event.closed_at = stamp
                event.close_reason = code
            self._drop_photos(event)
            for state in event.deliveries.values():
                if state.status == "pending":
                    state.status = "skipped"
                    state.detail = code
                    state.updated_at = stamp
                    state.token = None
                    cleared += 1
            if event.recapture.status in ("waiting", "requested"):
                self._cancel_recapture_state(event, stamp, code)
        self._inflight.clear()
        return cleared

    # ----- safety-gated initial recapture ------------------------------------

    def request_safe_recapture(self, event_id, now_ms, *, reason="",
                               round_id=None, permitted=None):
        """Allow one fresh, safe frame for an active event whose initial
        capture was text-only (for example because of a low-confidence person
        candidate).  The original event, its observed time and capture_reason
        remain unchanged; only the new frame is used for analysis."""
        event = self.get(event_id, round_id=round_id)
        if event is None or event.cancelled_at is not None:
            return None, "event_missing"
        if event.state != "active":
            return None, "not_active"
        if event.photo is not None:
            return None, "has_event_photo"
        if event.safe_recapture_used:
            return None, "safe_recapture_used"
        if event.deliveries["safe_recapture"].attempts > 0:
            return None, "safe_recapture_attempted"
        if type(now_ms) is not int or now_ms < 0:
            return None, "invalid_time"
        if not self._call_permitted(permitted):
            return None, "not_permitted"
        token = self._new_token("SR")
        state = event.deliveries["safe_recapture"]
        state.status = "pending"
        state.attempts = 1
        state.token = token
        state.attempted_at = now_ms
        state.updated_at = now_ms
        state.detail = ""
        event.safe_recapture_reason = _safe_code(reason, "initial_blocked")
        event.safe_recapture_at = now_ms
        self._inflight[(event.id, "safe_recapture")] = _PhotoClaim(
            event.id, "safe_recapture", token, "safe")
        return token, "ok"

    def notice_safe_recapture(self, event_id, now_ms, sample, permitted, *,
                              round_id=None):
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return None
        state = event.deliveries["safe_recapture"]
        if state.token is None or state.status != "pending":
            return None
        info, reason = self._frame_info(sample, now_ms, source_ok=True)
        if reason != "ok":
            return None
        if (info["task_id"] in self._used_tasks
                or info["evidence_id"] in self._used_evidence):
            return None
        if not self._call_permitted(permitted):
            return None
        jpeg = info["jpeg"]
        event.photo = jpeg
        event.safe_recapture_used = True
        event.safe_recapture_observed_ms = info["observed_ms"]
        token = state.token
        self._used_tasks.add(info["task_id"])
        self._used_evidence.add(info["evidence_id"])
        guard = self._guard(event.id, "safe_recapture", token, event.round_id,
                            permitted, photo_which="safe")
        return AutoNotice(
            "photo", event.id, jpeg, guard,
            {"channel": "safe_recapture", "attempt": token, "round_id": event.round_id,
             "photo": "safe", "observed_ms": event.observed_ms,
             "safe_observed_ms": info["observed_ms"]},
        )

    def safe_recapture_reason(self, event_id, *, round_id=None):
        """Return a fixed diagnostic code for a text-only initial event."""
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return "event_missing"
        if event.photo is not None:
            return ""
        if event.safe_recapture_used:
            return "safe_recapture_used"
        if event.deliveries["safe_recapture"].attempts > 0:
            return "safe_recapture_attempted"
        if event.state != "active":
            return "not_active"
        return event.safe_recapture_reason or event.capture_reason or "initial_blocked"

    # ----- immutable template rendering --------------------------------------

    def event_summary(self, event):
        return event_summary(event)

    def event_analysis_text(self, event):
        return event_analysis_text(event)

    def event_recapture_text(self, event):
        return event_recapture_text(event)

    def event_status_card(self, event, code, actions=_TEXT_ACTIONS):
        if isinstance(event, str):
            event = self.get(event)
        if event is None:
            raise ValueError("event missing")
        return event_status_card(event, code, actions=actions)

    # ----- analysis observations ---------------------------------------------

    def _analysis_allowed(self, event, channel, attempt):
        if event.cancelled_at is not None:
            return False, "event_revoked"
        state = event.deliveries[channel]
        if state.status == "skipped" and state.attempts == 0:
            return False, "delivery_skipped"
        if attempt is not None:
            if state.token is None or attempt != state.token:
                return False, "stale_attempt"
        elif (state.attempts > 0 and state.token is None
              and state.status not in ("pending", "accepted")):
            return False, "attempt_closed"
        return True, "ok"

    def record_analysis(self, event_id, result, *, round_id=None, attempt=None,
                        now_ms=None):
        event = self.get(event_id, round_id=round_id)
        if event is None or event.analysis is not None:
            return False
        channel = "map_analysis"
        safe_state = event.deliveries["safe_recapture"]
        if (safe_state.attempts > 0
                and (attempt is None or safe_state.token == attempt)):
            channel = "safe_recapture"
        ok, _ = self._analysis_allowed(event, channel, attempt)
        if not ok:
            return False
        stamp = self._now_ms() if now_ms is None else now_ms
        if type(stamp) is not int or stamp < 0:
            return False
        normalised = _normalise_analysis(result, now_ms=stamp)
        if normalised is None:
            return False
        event.analysis = normalised
        return True

    def record_recapture_analysis(self, event_id, result, *, round_id=None,
                                  attempt=None, now_ms=None):
        event = self.get(event_id, round_id=round_id)
        if (event is None or event.recapture.status != "observed"
                or event.recapture_analysis is not None):
            return False
        ok, _ = self._analysis_allowed(event, "recapture_map", attempt)
        if not ok:
            return False
        stamp = self._now_ms() if now_ms is None else now_ms
        if type(stamp) is not int or stamp < 0:
            return False
        normalised = _normalise_analysis(result, now_ms=stamp)
        if normalised is None:
            return False
        event.recapture_analysis = normalised
        return True

    # ----- manual event actions ----------------------------------------------

    def handle_event(self, event_id, command, actor_open_id, now_ms, *,
                     expected_actor_open_id=None, round_id=None):
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return HandleResult("事件不存在或已失效，未执行。", ok=False, event_id=None)
        if (not isinstance(command, str) or command not in EVENT_ACTIONS
                or not _valid_identifier(actor_open_id)
                or type(now_ms) is not int or now_ms < 0):
            return HandleResult("操作无效，未执行。", ok=False, event_id=event.id)
        if (expected_actor_open_id is not None
                and actor_open_id != expected_actor_open_id):
            return HandleResult("无权处理该事件，未执行。", ok=False, event_id=event.id)
        if (event.cancelled_at is not None or event.state == "closed") \
                and command != "查看状态":
            return HandleResult("事件已失效或关闭，未执行原操作。", ok=False,
                                event_id=event.id)
        ref = sha256(actor_open_id.encode("utf-8")).hexdigest()[:12]
        if command == "查看状态":
            return HandleResult(event_status_text(event), action="", ok=True,
                                event_id=event.id)
        if command == "停止播报":
            if event.broadcast_stopped_at is None:
                event.broadcast_stopped_at = now_ms
            return HandleResult(
                f"已请求停止事件 {event.id} 的本次播报。事件仍保留待核实，不自动结案。",
                action="mute", ok=True, event_id=event.id)
        if command == "我来处理":
            if event.handled_at is None:
                event.handled_at = now_ms
                event.handled_by = "绑定用户"
                event.handler_ref = ref
                text = (f"已为事件 {event.id} 登记处理人：绑定用户 · "
                        f"{_short_stamp(now_ms)}。事件仍保持待核实，不自动结案；"
                        "处理后复拍须晚于该时间。")
            else:
                text = (f"事件 {event.id} 已登记过处理人：绑定用户 · "
                        f"{_short_stamp(event.handled_at)}。未重复修改。")
            return HandleResult(text, action="", ok=True, event_id=event.id)
        if command == "申请复查":
            if event.review_requested_at is None:
                event.review_requested_at = now_ms
            recapture_state = event.recapture.status
            if (event.state == "recovered"
                    and recapture_state not in ("requested", "observed", "cancelled")):
                return HandleResult(
                    f"已登记事件 {event.id} 的复查请求。请由上层按当前授权创建同源新任务；"
                    "未获授权时不会拍摄或计费。", action="recapture", ok=True,
                    event_id=event.id)
            if recapture_state in ("requested", "observed"):
                text = f"事件 {event.id} 的复查已进入处理或已有复拍观察，未重复创建任务。"
            elif recapture_state == "cancelled":
                text = f"事件 {event.id} 的本次复拍已取消，保留待核实，不自动重试。"
            else:
                text = f"已登记事件 {event.id} 的复查请求；当前事件尚未消退，暂不创建复拍任务。"
            return HandleResult(text, action="", ok=True, event_id=event.id)
        conclusion = command  # 已核实 / 误报
        if event.conclusion != conclusion:
            event.conclusion = conclusion
            event.conclusion_at = now_ms
            if event.handled_at is None:
                event.handled_at = now_ms
                event.handled_by = "绑定用户"
                event.handler_ref = ref
            text = (f"已为事件 {event.id} 登记人工结论：{conclusion} · "
                    f"{_short_stamp(now_ms)}。仅记录人工核对，不自动结案或取消预警。")
        else:
            text = (f"事件 {event.id} 已登记人工结论：{conclusion} · "
                    f"{_short_stamp(event.conclusion_at)}。未重复修改。")
        return HandleResult(text, action="", ok=True, event_id=event.id)

    # ----- recapture state ----------------------------------------------------

    def _cancel_recapture_state(self, event, at, reason):
        event.recapture.status = "cancelled"
        event.recapture.token = None
        event.recapture.cancelled_at = at
        event.recapture.cancel_reason = _safe_code(reason, "cancelled")
        for key in [key for key in self._inflight
                    if key[0] == event.id and key[1] in RECAPTURE_CHANNELS]:
            self._inflight.pop(key, None)
        event.recapture_photo = None

    def _cancel_recurrence_recaptures(self, now_ms):
        for other in self._events.values():
            if (other.kind == FIRE and other.state == "recovered"
                    and other.recapture.status in ("waiting", "requested")):
                self._cancel_recapture_state(other, now_ms, "recurrence")

    def request_recapture(self, event_id, now_ms, *, manual=False, round_id=None,
                          permitted=None):
        event = self.get(event_id, round_id=round_id)
        if event is None or event.cancelled_at is not None:
            return None, "event_missing"
        if event.state != "recovered":
            return None, "not_recovered"
        if type(now_ms) is not int or now_ms < 0:
            return None, "invalid_time"
        state = event.recapture
        if state.status == "requested":
            return None, "recapture_pending"
        if state.status == "observed":
            return None, "recapture_already_observed"
        if state.status == "cancelled":
            return None, "recapture_cancelled"
        if state.status not in ("waiting", "none"):
            return None, "recapture_unavailable"
        if now_ms <= event.recovered_at:
            return None, "recapture_before_recovery"
        if event.handled_at is not None and now_ms < event.handled_at:
            return None, "before_handled"
        if not manual and now_ms < event.recovered_at + self.recapture_delay_ms:
            return None, "recapture_wait"
        if permitted is not None and not self._call_permitted(permitted):
            return None, "not_permitted"
        token = self._new_token("RC")
        state.status = "requested"
        state.requested_at = now_ms
        state.manual = bool(manual)
        state.token = token
        state.cancelled_at = None
        state.cancel_reason = ""
        return token, "ok"

    def cancel_recapture(self, event_id, reason="", *, token=None, now_ms=None,
                         round_id=None):
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return False
        state = event.recapture
        if state.status == "cancelled":
            return True
        if state.status not in ("waiting", "requested"):
            return False
        if token is not None and state.status == "requested" \
                and token != state.token:
            return False
        stamp = self._now_ms() if now_ms is None else now_ms
        if type(stamp) is not int or stamp < 0:
            return False
        self._cancel_recapture_state(event, stamp, reason)
        return True

    def complete_recapture(self, event_id, sample, *, observed_ms=None,
                           people_clear, people_available=True,
                           person_candidate=False, source_ok=True, round_id=None,
                           token=None, stable_people=0):
        event = self.get(event_id, round_id=round_id)
        if event is None or event.cancelled_at is not None:
            return False, "event_missing"
        state = event.recapture
        if event.state != "recovered":
            return False, "not_recovered"
        if state.status != "requested":
            return False, "recapture_not_requested"
        if token is not None and (state.token is None or token != state.token):
            return False, "stale_token"
        now_ms = self._now_ms()
        info, reason = self._frame_info(sample, now_ms, observed_ms, source_ok=source_ok)
        if reason != "ok":
            self._cancel_recapture_state(event, now_ms, reason)
            return False, reason
        observed = info["observed_ms"]
        if observed <= event.recovered_at:
            self._cancel_recapture_state(event, now_ms, "before_recovery")
            return False, "before_recovery"
        if state.requested_at is not None and observed <= state.requested_at:
            self._cancel_recapture_state(event, now_ms, "not_new_frame")
            return False, "not_new_frame"
        if event.handled_at is not None and observed <= event.handled_at:
            self._cancel_recapture_state(event, now_ms, "before_handled")
            return False, "before_handled"
        people = self._people_reject(
            sample, people_clear=people_clear, people_available=people_available,
            person_candidate=person_candidate, stable_people=stable_people,
        )
        if people:
            self._cancel_recapture_state(event, now_ms, people)
            return False, people
        if (info["task_id"] == event.task_id
                or info["evidence_id"] == event.evidence_id
                or info["task_id"] in self._used_tasks
                or info["evidence_id"] in self._used_evidence):
            self._cancel_recapture_state(event, now_ms, "reused_evidence")
            return False, "reused_evidence"
        event.recapture_photo = info["jpeg"]
        event.recapture_observed_ms = observed
        event.recapture_task_id = info["task_id"]
        event.recapture_evidence_id = info["evidence_id"]
        state.status = "observed"
        state.completed_at = now_ms
        state.token = None
        self._used_tasks.add(info["task_id"])
        self._used_evidence.add(info["evidence_id"])
        return True, "ok"

    # ----- notices for Link / Monitor ----------------------------------------

    def _guard(self, event_id, channel, token, round_id, extra_permitted=None,
               *, photo_which=None):
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return lambda: False
        if photo_which == "first":
            observed = event.observed_ms
        elif photo_which == "safe":
            observed = event.safe_recapture_observed_ms
        elif photo_which == "recapture":
            observed = event.recapture_observed_ms
        else:
            observed = None

        def permitted():
            if self.round_id != round_id:
                return False
            current = self._events.get(event_id)
            if (current is None or current.round_id != round_id
                    or current.cancelled_at is not None or current.state == "closed"):
                return False
            state = current.deliveries.get(channel)
            if state is None or state.attempts != 1 or state.token != token:
                return False
            if photo_which == "first":
                if current.photo is None:
                    return False
                if _age_problem(observed, self._now_ms(), self.max_photo_age_ms):
                    return False
            elif photo_which == "safe":
                if current.photo is None:
                    return False
                if _age_problem(observed, self._now_ms(), self.max_photo_age_ms):
                    return False
            elif photo_which == "recapture":
                if current.recapture_photo is None:
                    return False
                if _age_problem(observed, self._now_ms(), self.max_photo_age_ms):
                    return False
            if extra_permitted is not None and not self._call_permitted(extra_permitted):
                return False
            return True
        return permitted

    def notice_text(self, event_id, *, permitted=None, round_id=None):
        event = self.get(event_id, round_id=round_id or self.round_id)
        if event is None:
            return None
        token = self.begin_delivery(event.id, "feishu_text", round_id=round_id)
        if token is None:
            return None
        guard = self._guard(event.id, "feishu_text", token, event.round_id, permitted)
        payload = event_summary(event)
        return AutoNotice(
            "text", event.id, payload, guard,
            {"channel": "feishu_text", "attempt": token, "round_id": event.round_id,
             "version": EVENT_VERSION},
        )

    def notice_card(self, event_id, code, *, actions=_TEXT_ACTIONS, permitted=None,
                    round_id=None):
        event = self.get(event_id, round_id=round_id or self.round_id)
        if event is None:
            return None
        payload = event_card(_card_summary(event), code, event.id, actions=actions)
        token = self.begin_delivery(event.id, "feishu_card", round_id=round_id)
        if token is None:
            return None
        guard = self._guard(event.id, "feishu_card", token, event.round_id, permitted)
        return AutoNotice(
            "card", event.id, payload, guard,
            {"channel": "feishu_card", "attempt": token, "round_id": event.round_id,
             "version": EVENT_VERSION, "code": code},
        )

    def notice_status_card(self, event_id, code, *, actions=_TEXT_ACTIONS,
                           permitted=None, round_id=None, extra=""):
        """Status/reply payload using the already-issued card code, no new attempt."""
        round_id = round_id or self.round_id
        event = self.get(event_id, round_id=round_id)
        if event is None:
            return None
        payload = event_status_card(event, code, actions=actions, extra=extra)
        return AutoNotice(
            "card", event.id, payload,
            lambda: (self.get(event.id, round_id=round_id) is not None
                     and (permitted is None or permitted())),
            {"channel": "feishu_card", "round_id": event.round_id,
             "version": EVENT_VERSION, "code": code, "update": True},
        )

    def notice_photo(self, event_id, now_ms, permitted, *, round_id=None):
        target = "feishu_photo"
        jpeg, reason = self.take_photo(event_id, now_ms, permitted,
                                       channel=target, round_id=round_id)
        if jpeg is None:
            return None
        event = self.get(event_id, round_id=round_id or self.round_id)
        token = event.deliveries[target].token
        guard = self._guard(event.id, target, token, event.round_id, permitted,
                            photo_which="first")
        return AutoNotice(
            "photo", event.id, jpeg, guard,
            {"channel": target, "attempt": token, "round_id": event.round_id,
             "photo": "event", "observed_ms": event.observed_ms},
        )

    def notice_analysis(self, event_id, now_ms, permitted, *, round_id=None):
        target = "map_analysis"
        jpeg, reason = self.take_photo(event_id, now_ms, permitted,
                                       channel=target, round_id=round_id)
        if jpeg is None:
            return None
        event = self.get(event_id, round_id=round_id or self.round_id)
        token = event.deliveries[target].token
        guard = self._guard(event.id, target, token, event.round_id, permitted,
                            photo_which="first")
        return AutoNotice(
            "photo", event.id, jpeg, guard,
            {"channel": target, "purpose": "map", "attempt": token,
             "round_id": event.round_id, "photo": "event",
             "observed_ms": event.observed_ms},
        )

    def notice_recapture(self, event_id, now_ms, permitted, *, for_map=False,
                         round_id=None):
        target = "recapture_map" if for_map else "recapture"
        jpeg, reason = self.take_recapture_photo(
            event_id, now_ms, permitted, channel=target, round_id=round_id,
        )
        if jpeg is None:
            return None
        event = self.get(event_id, round_id=round_id or self.round_id)
        token = event.deliveries[target].token
        guard = self._guard(event.id, target, token, event.round_id, permitted,
                            photo_which="recapture")
        return AutoNotice(
            "photo", event.id, jpeg, guard,
            {"channel": target, "purpose": "map" if for_map else "recapture",
             "attempt": token, "round_id": event.round_id, "photo": "recapture",
             "observed_ms": event.recapture_observed_ms},
        )

    def notices_for_event(self, event_id, code, *, permitted=None,
                          actions=_TEXT_ACTIONS, round_id=None):
        """Text and action-card notices; photo routes are requested on demand.

        Only one original JPEG may be in flight, so callers request
        ``notice_photo``, ``notice_analysis`` or ``notice_recapture`` when the
        corresponding channel is actually ready.
        """
        notices = []
        text = self.notice_text(event_id, permitted=permitted, round_id=round_id)
        if text is not None:
            notices.append(text)
        card = self.notice_card(event_id, code, actions=actions,
                                permitted=permitted, round_id=round_id)
        if card is not None:
            notices.append(card)
        return tuple(notices)


# ----- fixed templates (never accept raw model/provider text) ---------------


def _view(event):
    if isinstance(event, AutoEvent):
        return event
    if isinstance(event, Mapping):
        return event
    raise ValueError("invalid event view")


def _get(value, key, default=None):
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _analysis_for_text(value):
    value = _analysis_view(value)
    if value is None:
        return None
    return value


def event_analysis_text(event):
    event = _view(event)
    if (_get(event, "recapture_observed_ms") is not None
            and _get(_get(event, "recapture"), "status", "none") == "observed"):
        return "模型分析 · " + event_recapture_text(event) + "\n" + event_next_step(event)
    value = _analysis_for_text(_get(event, "analysis"))
    if value is None:
        if _get(event, "analysis_pending"):
            return "模型分析：正在分析画面，请先人工核实，不会自动解除预警。"
        return "模型分析：暂无结果，请人工核实，不会自动解除预警。"
    candidate = value["candidate"]
    if candidate not in ANALYSIS_CANDIDATES:
        candidate = "无法判断"
    evidence = [item for item in value["evidence"] if item in ANALYSIS_EVIDENCE]
    uncertainties = []
    if value["uncertainty"] in MODEL_UNCERTAINTIES:
        uncertainties.append(value["uncertainty"])
    for item in value["extra_uncertainty"]:
        if item in ANALYSIS_UNCERTAINTIES and item not in uncertainties:
            uncertainties.append(item)
    if candidate == "疑似屏幕内容":
        detail = "疑似屏幕内容"
        if evidence:
            detail += "（" + "、".join(evidence) + "）"
        reason = next(
            (item for item in uncertainties if item in (
                "依据不足", "证据冲突", "画面不清晰", "无法判断来源")), "")
        if reason:
            detail += "，不确定：" + reason
        return "模型分析：" + detail + "，可能是屏幕中的火焰，请核对屏幕周边及现场；不会自动解除预警。"
    if candidate == "疑似现场火焰":
        reason = next(
            (item for item in uncertainties if item in (
                "依据不足", "证据冲突", "画面不清晰", "无法判断来源")), "")
        suffix = "（" + reason + "）" if reason else ""
        return "模型分析：疑似现场火焰" + suffix + "，请立即核实现场；不会自动解除预警。"
    if candidate == "未见明确火焰":
        return "模型分析：未见明确火焰，仍需核对现场及周边，不能据此认定现场无风险；不会自动解除预警。"
    reason = next(
        (item for item in uncertainties if item in (
            "依据不足", "证据冲突", "画面不清晰", "无法判断来源")), "")
    suffix = "（" + reason + "）" if reason else ""
    return "模型分析：无法判断" + suffix + "，请核对机位与光线，保留待核实；不会自动解除预警。"


_NEXT_STEPS = {
    "疑似屏幕内容": "优先核对屏幕周边及现场；不能仅凭该观察取消提醒",
    "疑似现场火焰": "请立即人工核实现场；不要等待复拍或模型结果",
    "未见明确火焰": "继续核对现场及周边；单帧未见明确火焰不能证明风险已排除",
    "无法判断": "先人工核实现场并检查机位、光线或连接；暂不依据该结果作判断",
}


def event_next_step(event):
    """Map the latest usable observation to a bounded human next step.

    This function only renders fixed advice. It never changes event state,
    deadlines or grants, and a recaptured observation supersedes the first
    only for choosing which fixed advice to show.
    """
    event = _view(event)
    first = _analysis_for_text(_get(event, "analysis"))
    second = _analysis_for_text(_get(event, "recapture_analysis"))
    recapture = _get(event, "recapture")
    recaptured = (_get(event, "recapture_observed_ms") is not None
                  or _get(recapture, "status", "none") == "observed")
    if second is None and recaptured:
        return ("下一步（复拍新证据已取得，尚无第二次有效模型观察）："
                "先人工对照新图与现场，暂不依赖该补充结果；保留待核实，"
                "不会自动解除预警。")
    latest = second if second is not None else first
    if latest is None:
        return "下一步：模型尚无有效观察，先人工核实现场；不会自动解除预警。"
    candidate = latest["candidate"]
    if candidate not in _NEXT_STEPS:
        candidate = "无法判断"
    prefix = "下一步（结合复拍新证据）：" if second is not None else "下一步："
    return prefix + _NEXT_STEPS[candidate] + "。不会自动解除预警。"


def _state_text(event):
    event = _view(event)
    state = _get(event, "state", "active")
    if state == "active":
        text = "进行中 · 待核实"
    elif state == "recovered":
        text = "已消退 · 待核实（尚需人工核对和/或复拍）"
    else:
        text = "已关闭记录 · 待核实（关闭不等于风险已排除）"
    return text


def event_summary(event):
    event = _view(event)
    source = _safe_label(_get(event, "source", ""), "device")
    observed = _get(event, "observed_ms") or _get(event, "created_at") or 0
    lines = [
        "疑似火焰 · 待核实",
        f"触发时间：{_timestamp(observed)}",
        f"设备来源：{source}",
        event_analysis_text(event),
    ]
    handled_at = _get(event, "handled_at")
    if handled_at is not None:
        lines.append(f"处理：绑定用户 · {_short_stamp(handled_at)}")
    conclusion = _get(event, "conclusion", "")
    if conclusion in ("已核实", "误报"):
        lines.append(f"人工结论：{conclusion}（仅登记人工核对，不自动结案）")
    return "\n".join(lines)


_CANCEL_LABELS = {
    "recurrence": "疑似火焰复发",
    "smoke": "仍有烟雾候选",
    "hazards_unavailable": "烟火检测不可用",
    "occluded": "画面遮挡",
    "person_candidate": "出现人形候选",
    "people_present": "画面有人员",
    "people_not_clear": "人员尚未清零",
    "people_detection_unavailable": "人员检测不可用",
    "stable_people_not_zero": "稳定人数未归零",
    "frame_stale": "新帧过期",
    "frame_time_future": "时间回拨",
    "source_mismatch": "来源不符",
    "reused_evidence": "复用旧证据",
    "not_new_frame": "不是请求后的新帧",
    "before_handled": "早于处理登记时间",
    "before_recovery": "早于消退时间",
    "recapture_wait": "未到复拍等待时间",
    "closed": "事件已关闭",
    "revoked": "授权/值守状态变化",
    "timeout": "超时",
}


def _cancel_label(reason):
    return _CANCEL_LABELS.get(reason, "条件不满足")


def event_recapture_text(event):
    event = _view(event)
    recapture = _get(event, "recapture")
    status = _get(recapture, "status", "none") if recapture is not None else "none"
    recapture_observed = _get(event, "recapture_observed_ms")
    if status != "observed" or recapture_observed is None:
        if status == "requested":
            return "复拍：已请求，等待同源新帧；保持待核实。"
        if status == "cancelled":
            reason = _get(recapture, "cancel_reason", "")
            return "复拍：已取消（" + _cancel_label(reason) + "）；保留待核实。"
        return "复拍：尚未形成新证据；保留待核实。"
    first = _analysis_for_text(_get(event, "analysis"))
    second = _analysis_for_text(_get(event, "recapture_analysis"))
    first_candidate = (first["candidate"] if first
                       and first["candidate"] in ANALYSIS_CANDIDATES else "待核实")
    second_candidate = (second["candidate"] if second
                        and second["candidate"] in ANALYSIS_CANDIDATES else "尚无模型结果")
    first_label = "补采" if _get(event, "safe_recapture_used") else "首图"
    lines = [
        f"复拍对照（独立证据，待核实）：{first_label}「{first_candidate}」"
        f" → 复拍「{second_candidate}」（{_short_stamp(recapture_observed)}）",
    ]
    if first and second:
        if first["candidate"] == second["candidate"]:
            lines.append("两次候选相同，仍须人工核实。")
        else:
            lines.append("候选有变化，仅描述两张图，不能证明无风险。")
    else:
        lines.append("尚缺其中一张图结果，保留待核实。")
    return "\n".join(lines)


def _delivery_text(event):
    event = _view(event)
    deliveries = _get(event, "deliveries", {}) or {}
    labels = []
    for channel in DELIVERY_CHANNELS:
        state = deliveries.get(channel)
        if state is None:
            continue
        if channel == "safe_recapture" and (
                not _get(event, "safe_recapture_used")
                and _get(state, "attempts", 0) == 0):
            continue
        status = _get(state, "status", "pending")
        if status == "skipped":
            continue
        label = DELIVERY_STATUS_LABELS.get(status, "结果未知")
        if channel == "voice" and status == "accepted":
            label = "已提交播放，未核实出声"
        confirmed = _get(state, "confirmed_at")
        if confirmed is not None:
            label += " · 用户已确认"
        labels.append(f"{DELIVERY_LABELS[channel]}：{label}")
    return "投递：" + (" · ".join(labels) if labels else "无")


def event_status_text(event):
    event = _view(event)
    lines = [
        f"状态：{_state_text(event)}",
        f"时间：{_timestamp(_get(event, 'observed_ms', 0))} · "
        f"来源 {_safe_label(_get(event, 'source', ''), 'device')}",
        event_analysis_text(event),
    ]
    handled_at = _get(event, "handled_at")
    if handled_at is not None:
        lines.append(f"处理：绑定用户 · {_short_stamp(handled_at)}")
    conclusion = _get(event, "conclusion", "")
    if conclusion in ("已核实", "误报"):
        lines.append(f"人工结论：{conclusion}（仅登记，不自动结案）")
    return "\n".join(lines)


def _card_summary(event, *, update=False, extra=""):
    """Keep the actionable observation above the buttons on a phone."""
    event = _view(event)
    when = _short_stamp(_get(event, "observed_ms"))
    source = _safe_label(_get(event, "source", ""), "device")
    lines = [f"{when} · {source}"]
    if _get(event, "state") == "recovered":
        lines.append("火焰候选已消退，仍需人工核实。")
    else:
        lines.append("检测到疑似火焰，请立即核实现场。")
    if isinstance(event, AutoEvent) and event.trigger_hint:
        lines.append("触发时回看两分钟 · " + event.trigger_hint + "。")
    if _get(event, "safe_recapture_used"):
        lines.append("使用补采图 · " + _short_stamp(_get(event, "safe_recapture_observed_ms")))
    lines.append(event_analysis_text(event))
    if _get(event, "handled_at") is not None:
        lines.append("已接手 · " + _short_stamp(_get(event, "handled_at")))
    conclusion = _get(event, "conclusion")
    if conclusion in ("已核实", "误报"):
        lines.append("人工登记 · " + conclusion)
    return "\n".join(lines)


def event_status_card(event, code, actions=_TEXT_ACTIONS, extra=""):
    return event_card(_card_summary(event, update=True, extra=extra), code,
                      _get(event, "id", ""), actions=actions)

"""Offline wake-word gate and fixed, read-only local queries for XiaoXun.

The Maix-Speech KWS/ASR adapter is deliberately outside this module. A wake
callback must first supply probability frames here, then pass a transcript
to ``LocalAssistant``. This layer never opens a microphone, captures a photo,
calls MAP, uploads media or changes permissions.
"""
from dataclasses import dataclass
from collections import deque
import math
import re
import secrets
import threading
import time

from spiderman.agent.voice import VERIFIED_INTENTS


@dataclass(frozen=True)
class WakeConfig:
    threshold: float = 0.75
    consecutive_hits: int = 3
    max_gap_ms: int = 350
    utterance_timeout_ms: int = 6_000
    cooldown_ms: int = 2_000


@dataclass(frozen=True)
class Intent:
    name: str


@dataclass
class AssistantFacts:
    """A caller-built snapshot. Nothing in this module can mutate it."""
    now_ms: int
    status_text: str = ""
    people_available: bool = False
    people_count: int | None = None
    hazards_available: bool = False
    active_hazards: tuple[str, ...] = ()
    archive_available: bool = True
    events_available: bool = True
    records: tuple[dict, ...] = ()
    events: tuple[dict, ...] = ()
    inspection: dict | None = None


class AssistantEventLedger:
    """Bounded in-process facts for events that do not carry incident photos."""

    _KINDS = frozenset(("person", "more", "less", "cover", "up", "down",
                        "fire", "smoke"))

    def __init__(self, max_events=100):
        if type(max_events) is not int or not 1 <= max_events <= 256:
            raise ValueError("invalid ledger capacity")
        self._events = deque(maxlen=max_events)
        self._lock = threading.RLock()

    def record(self, kinds, observed_ms):
        if not _valid_time(observed_ms):
            return 0
        added = 0
        with self._lock:
            for kind in kinds or ():
                if kind not in self._KINDS:
                    continue
                self._events.append({
                    "kind": kind, "observed_ms": observed_ms,
                    "state": "observed",
                })
                added += 1
        return added

    def snapshot(self):
        with self._lock:
            return [dict(event) for event in self._events]

    def clear(self):
        with self._lock:
            self._events.clear()


def _valid_time(value):
    return type(value) is int and 1_577_836_800_000 <= value <= 4_102_444_800_000


def _clock(now_ms):
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("invalid clock")
    return now_ms


class WakeGate:
    """Require stable probability frames and bound one listening window."""

    def __init__(self, config=None):
        self.config = config or WakeConfig()
        if (not 0.1 <= self.config.threshold < 1
                or type(self.config.consecutive_hits) is not int
                or not 1 <= self.config.consecutive_hits <= 10
                or type(self.config.max_gap_ms) is not int
                or not 50 <= self.config.max_gap_ms <= 1_000
                or type(self.config.utterance_timeout_ms) is not int
                or not 1_000 <= self.config.utterance_timeout_ms <= 15_000
                or type(self.config.cooldown_ms) is not int
                or not 0 <= self.config.cooldown_ms <= 10_000):
            raise ValueError("invalid wake configuration")
        self._lock = threading.RLock()
        self.state = "idle"
        self.last_code = "idle"
        self.wake_id = None
        self._hits = 0
        self._last_hit_ms = None
        self._triggered_ms = None
        self._finished_ms = None
        self._last_seen_ms = None

    def _accept_clock(self, now_ms):
        if self._last_seen_ms is not None and now_ms < self._last_seen_ms:
            self._to_idle("clock_regressed", now_ms)
            self._last_seen_ms = now_ms
            return False
        self._last_seen_ms = now_ms
        return True

    def _reset_hits(self):
        self._hits = 0
        self._last_hit_ms = None

    def _to_idle(self, code, now_ms=None):
        self.state = "idle"
        self.last_code = code
        self.wake_id = None
        self._triggered_ms = None
        self._reset_hits()
        if now_ms is not None:
            self._finished_ms = now_ms

    def observe(self, probability, now_ms, *, enabled):
        """Consume one KWS probability frame.

        ``enabled`` must already include privacy and exclusive microphone
        arbitration. It is not an assertion that the microphone was opened.
        """
        with self._lock:
            now_ms = _clock(now_ms)
            if not self._accept_clock(now_ms):
                return False
            if enabled is not True:
                # Resource conflicts and privacy are not user utterance
                # completions, so they do not impose a wake cooldown.
                self._to_idle("disabled")
                return False
            if self.state == "listening":
                if now_ms - self._triggered_ms >= self.config.utterance_timeout_ms:
                    self._to_idle("timeout", now_ms)
                return False
            if (type(probability) not in (int, float)
                    or not math.isfinite(probability)
                    or not 0.0 <= probability <= 1.0):
                self._reset_hits()
                self.last_code = "invalid_probability"
                return False
            if (self._finished_ms is not None
                    and now_ms - self._finished_ms < self.config.cooldown_ms):
                self._reset_hits()
                self.last_code = "cooldown"
                return False
            if probability < self.config.threshold:
                self._reset_hits()
                self.last_code = "below_threshold"
                return False
            if (self._last_hit_ms is not None
                    and now_ms - self._last_hit_ms <= self.config.max_gap_ms):
                self._hits += 1
            else:
                self._hits = 1
            self._last_hit_ms = now_ms
            if self._hits < self.config.consecutive_hits:
                self.last_code = "pending"
                return False
            self.state = "listening"
            self.last_code = "woke"
            self.wake_id = secrets.token_hex(4)
            self._triggered_ms = now_ms
            self._reset_hits()
            return True

    def finish(self, now_ms):
        with self._lock:
            now_ms = _clock(now_ms)
            was_listening = self.state == "listening"
            if not self._accept_clock(now_ms):
                return was_listening
            if self.state != "listening":
                return False
            self._to_idle("finished", now_ms)
            return True

    def tick(self, now_ms):
        with self._lock:
            now_ms = _clock(now_ms)
            was_listening = self.state == "listening"
            if not self._accept_clock(now_ms):
                return was_listening
            if (self.state == "listening"
                    and now_ms - self._triggered_ms >= self.config.utterance_timeout_ms):
                self._to_idle("timeout", now_ms)
                return True
            return False

    def cancel(self, reason="cancelled", *, now_ms=None):
        with self._lock:
            was_listening = self.state == "listening"
            code = reason if isinstance(reason, str) and re.fullmatch(
                r"[a-z][a-z0-9_]{0,31}", reason) else "cancelled"
            self._to_idle(code, None if now_ms is None else _clock(now_ms))
            return was_listening

    def view(self):
        with self._lock:
            return {
                "state": self.state, "code": self.last_code,
                "wake_id": self.wake_id,
            }


_PUNCTUATION = re.compile(r"[\s，。？！?!、,.：:；;\"'“”‘’（）()]")
_ACTION_ONLY = re.compile(r"(打开|开启|启动|关闭|上传|发送).*(摄像头|相机|录像|图片|照片|权限)")


def parse_intent(text):
    """Map a short transcript to one of a small fixed set of read-only intents."""
    if not isinstance(text, str) or len(text) > 200:
        return Intent("unknown")
    value = _PUNCTUATION.sub("", text)
    if value.startswith("小巡"):
        value = value[2:]
    if not value:
        return Intent("unknown")
    if any(word in value for word in ("不用了", "没事了", "关闭小巡", "停止聆听")):
        return Intent("dismiss")
    if _ACTION_ONLY.search(value):
        return Intent("unknown")
    if "今天" in value:
        return Intent("unsupported_day")
    if any(word in value for word in ("火焰", "烟火", "烟雾", "起火", "着火")):
        return Intent("hazard_status")
    if any(word in value for word in ("智能分析", "模型分析", "分析结果", "巡检结果", "巡检")):
        return Intent("latest_inspection")
    if any(word in value for word in ("有人", "人员", "几个人", "多少人")):
        if any(word in value for word in ("刚才", "刚刚", "最近", "今天", "来过", "来吗", "变化")):
            return Intent("people_recent")
        return Intent("current_people")
    if (any(word in value for word in ("刚才", "刚刚", "最近", "今天"))
            and any(word in value for word in (
                "异常", "发生", "报警", "提醒", "事件", "情况", "动静"))):
        return Intent("recent_anomaly")
    if any(word in value for word in ("状态", "设防", "相机")):
        return Intent("current_status")
    return Intent("unknown")


def _clean_text(value, maximum=240):
    if not isinstance(value, str):
        return ""
    cleaned = "".join(" " if ord(char) < 32 or ord(char) == 127 else char
                      for char in value)
    return " ".join(cleaned.split())[:maximum]


def _short_time(value):
    if not _valid_time(value):
        return "时间不明"
    return time.strftime("%H:%M", time.gmtime(value / 1000 + 8 * 3600))


def _event_time(event):
    for name in ("observed_ms", "created_at", "created_at_ms", "first_observed_ms"):
        value = event.get(name)
        if _valid_time(value):
            return value
    return None


_KIND_LABELS = {
    "fire": "疑似火焰", "smoke": "疑似烟雾",
    "person": "人员变化", "more": "画面人员增加", "less": "画面人员减少",
    "cover": "疑似遮挡", "up": "光线变亮", "down": "光线变暗",
}
_CANDIDATE_LABELS = {
    "疑似现场火焰": "疑似现场火焰",
    "疑似屏幕内容": "疑似屏幕内容",
    "未见明确火焰": "未见明确火焰",
    "无法判断": "无法判断",
    "整体昏暗": "整体昏暗",
    "疑似遮挡": "疑似遮挡",
    "有明显高亮区域": "有明显高亮区域",
    "疑似反光": "疑似反光",
    "可见发光屏幕": "可见发光屏幕",
    "有火焰状区域": "有火焰状区域",
    "有烟雾状区域": "有烟雾状区域",
    "静物轮廓可辨": "静物轮廓可辨",
    "单张画面无法判断": "单张画面无法判断",
}


class LocalAssistant:
    """Answer only from the supplied local snapshot using fixed templates."""

    def __init__(self, *, recent_window_ms=600_000):
        if type(recent_window_ms) is not int or not 60_000 <= recent_window_ms <= 86_400_000:
            raise ValueError("invalid recent window")
        self.recent_window_ms = recent_window_ms

    def answer(self, text, facts):
        return self.answer_intent(parse_intent(text).name, facts)

    def answer_intent(self, intent, facts):
        if not isinstance(facts, AssistantFacts) or not _valid_time(facts.now_ms):
            return "小巡：本地状态暂时不可用，未执行任何操作。"
        method = getattr(self, "_answer_" + intent, None)
        if method is None:
            return self._answer_unknown(facts)
        return "小巡：" + method(facts)

    @staticmethod
    def _answer_unknown(facts):
        return ("小巡：我目前只查询本地状态、最近异常、人员变化、烟火候选"
                "和最近一次巡检；不会自动拍照、上传或改变权限。")

    def _recent_records(self, facts, kinds=None):
        rows = []
        earliest = facts.now_ms - self.recent_window_ms
        for record in facts.records or ():
            if not isinstance(record, dict):
                continue
            observed = record.get("first_observed_ms")
            if not _valid_time(observed) or not earliest <= observed <= facts.now_ms + 5_000:
                continue
            if kinds is not None and record.get("kind") not in kinds:
                continue
            rows.append((observed, record))
        rows.sort(key=lambda row: row[0], reverse=True)
        return rows

    def _recent_events(self, facts, kinds=None):
        rows = []
        earliest = facts.now_ms - self.recent_window_ms
        for event in facts.events or ():
            if (not isinstance(event, dict)
                    or (kinds is not None and event.get("kind") not in kinds)):
                continue
            observed = _event_time(event)
            if observed is None or not earliest <= observed <= facts.now_ms + 5_000:
                continue
            rows.append((observed, event))
        rows.sort(key=lambda row: row[0], reverse=True)
        return rows

    def recent_changes(self, facts):
        combined = []
        if facts.archive_available:
            for observed, record in self._recent_records(facts):
                combined.append((observed, record))
        if facts.events_available:
            for observed, event in self._recent_events(facts):
                combined.append((observed, event))
        rows = []
        for observed, item in sorted(combined, key=lambda row: row[0], reverse=True):
            kind = item.get("kind")
            # A fire/smoke archive record starts when the candidate first
            # appears, while Watch emits the same event after gate persistence.
            # Collapse that near-time duplicate without requiring the two
            # adapters to share an internal event ID.
            if any(kind == previous.get("kind")
                   and abs(observed - previous_observed) <= 2_000
                   for previous_observed, previous in rows):
                continue
            rows.append((observed, item))
        return rows

    def _answer_recent_anomaly(self, facts):
        minutes = self.recent_window_ms // 60_000
        if not facts.archive_available and not facts.events_available:
            return "本地留证和事件记录暂不可用，无法核对最近异常；未查询云端或模型。"
        rows = self.recent_changes(facts)
        if not rows:
            scope = "本次启动后的本地事件" if facts.events_available else "本地异常留证"
            return f"最近 {minutes} 分钟{scope}中没有新增异常；未查询云端或模型。"
        observed, record = rows[0]
        label = _KIND_LABELS.get(record.get("kind"), "异常留证")
        state = _clean_text(record.get("display_state"), 80) or "待人工核实"
        return (f"最近 {minutes} 分钟的本地留证和本次启动事件中"
                f"有 {len(rows)} 条异常或变化记录。"
                f"最近一条在 {_short_time(observed)}，{label}，{state}；仍需人工核实。")

    def _answer_people_recent(self, facts):
        if (facts.people_available and type(facts.people_count) is int
                and 0 <= facts.people_count <= 99):
            current = (f"当前画面检测到 {facts.people_count} 人，身份未确认。"
                       if facts.people_count else
                       "当前画面未检测到人员，身份无法确认。")
        else:
            current = "当前人员检测不可用，身份未确认。"
        minutes = self.recent_window_ms // 60_000
        if not facts.events_available:
            return current + " 本地人员事件暂不可用，无法核对最近变化。"
        rows = self._recent_events(facts, {"person", "more", "less"})
        if not rows:
            return (current + f" 本次启动后的本地事件中，最近 {minutes} 分钟"
                    "没有新增人员变化记录；应用启动前的记录不在该账本内。")
        observed, event = rows[0]
        label = _KIND_LABELS.get(event.get("kind"), "人员变化")
        return (current + f" 本次启动后的本地事件中，最近 {minutes} 分钟"
                f"有 {len(rows)} 条人员变化记录，"
                f"最近一次在 {_short_time(observed)}，{label}。")

    def _answer_current_people(self, facts):
        if (not facts.people_available or type(facts.people_count) is not int
                or not 0 <= facts.people_count <= 99):
            return "当前人员检测不可用，身份未确认。"
        if facts.people_count:
            return f"当前画面检测到 {facts.people_count} 人，身份未确认。"
        return "当前画面未检测到人员，身份无法确认。"

    def _answer_current_status(self, facts):
        status = _clean_text(facts.status_text)
        return ("本地状态：" + (status or "暂不可用") + "。") if status \
            else "本地状态暂不可用，未执行任何操作。"

    def _answer_hazard_status(self, facts):
        labels = [_KIND_LABELS.get(kind, "烟火候选")
                  for kind in facts.active_hazards or () if kind in ("fire", "smoke")]
        recent = self._recent_records(facts, {"fire", "smoke"})
        if labels:
            names = [_KIND_LABELS[kind].removeprefix("疑似")
                     for kind in facts.active_hazards or ()
                     if kind in ("fire", "smoke")]
            if facts.hazards_available:
                current = ("当前检测到疑似" + "、".join(dict.fromkeys(names))
                           + "候选，仍需人工核实。")
            else:
                current = ("此前仍有未解除的疑似" + "、".join(dict.fromkeys(names))
                           + "候选，当前检测源不可用，无法确认是否持续；仍需人工核实。")
        elif not facts.hazards_available:
            return "当前烟火检测不可用，不能据此判断现场无风险。"
        else:
            current = "当前未检测到烟火候选，仍需结合现场判断。"
        minutes = self.recent_window_ms // 60_000
        if not facts.archive_available:
            return current + " 本地留证暂不可用，无法核对最近记录。"
        return current + f" 最近 {minutes} 分钟有 {len(recent)} 条烟火相关留证。"

    @staticmethod
    def _answer_unsupported_day(facts):
        return "目前只能查询最近 10 分钟，不能可靠回答“今天”的完整情况；未查询云端或模型。"

    def _answer_latest_inspection(self, facts):
        inspection = facts.inspection
        if not isinstance(inspection, dict):
            return "本地暂无最近一次智能巡检结果；未发起新的拍摄或模型请求。"
        observed = inspection.get("observed_ms")
        candidate = inspection.get("candidate") or inspection.get("finding")
        label = _CANDIDATE_LABELS.get(candidate, "无法判断")
        parts = [f"最近一次巡检在 {_short_time(observed)}，模型观察：{label}"]
        brightness = inspection.get("brightness")
        if type(brightness) is int and 0 <= brightness <= 255:
            parts.append(f"亮度 {brightness}/255")
        latency = inspection.get("latency_ms")
        if type(latency) is int and 0 <= latency <= 300_000:
            parts.append(f"耗时 {latency / 1000:.2f} 秒")
        return "，".join(parts) + "。不会自动解除预警或替代现场核实。"

    @staticmethod
    def _answer_dismiss(facts):
        return "已结束本次询问，回到等待唤醒；未改变值守或权限。"


class VerifiedAssistant:
    """Use a language model only to route ambiguous speech to fixed facts."""

    def __init__(self, local=None, language=None):
        self.local = local or LocalAssistant()
        self.language = language

    def answer(self, text, facts):
        return self.resolve(text, facts)[1]

    def resolve(self, text, facts):
        """Use the same verified intent for the spoken summary and full text."""
        intent = parse_intent(text).name
        if intent == "unknown" and self.language is not None:
            verified = {
                name: self.local.answer_intent(name, facts)
                for name in VERIFIED_INTENTS
            }
            try:
                selected = self.language.interpret(text, verified)
                if (not isinstance(selected, dict)
                        or set(selected) != {"intent"}
                        or selected.get("intent") not in VERIFIED_INTENTS):
                    raise ValueError("invalid language intent")
                intent = selected["intent"]
            except Exception:
                intent = "unknown"
        return intent, self.local.answer_intent(intent, facts)

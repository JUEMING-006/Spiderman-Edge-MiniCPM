"""Standalone watch and on-demand control. Private text and menu actions share one path."""
from contextlib import nullcontext
from collections import deque
from dataclasses import dataclass, replace
from hashlib import sha256
import logging
import math
from pathlib import Path
from queue import Empty, Full, Queue
import secrets
import sqlite3
import threading
import time
from uuid import uuid4

from spiderman.app.watch import NAMES
if __package__:
    from . import studio_analysis
    from .camera_watch import EdgeWatch
    from .camera_quality import LEGACY, LIVE_HD, PHOTO, WATCH, live_profile
    from .auto_policy import AutoPolicy
    from .auto_events import AutoEvents, AutoNotice, event_summary, event_analysis_text, event_recapture_text
    from .lan_demo import LanDemo
    from .live import wifi_address
    from .feishu_voice import decode_voice
    from .command_agent import AgentAction, AGENT_COMMAND_ACTIONS
    from .inspection import Inspection, is_inspection
    from .lan_probe import LanProbe
    from .permissions import FEATURES
    from .recording import RecordingController
    from .wake_reply import spoken_parts
    from .wake_assistant import (
        AssistantEventLedger, AssistantFacts, LocalAssistant, VerifiedAssistant,
    )
    from spiderman.agent.voice import MapLanguageBackend
    from .security_console import DeviceCard, SecurityCommand
else:
    import studio_analysis
    from camera_watch import EdgeWatch
    from camera_quality import LEGACY, LIVE_HD, PHOTO, WATCH, live_profile
    from auto_policy import AutoPolicy
    from auto_events import AutoEvents, AutoNotice, event_summary, event_analysis_text, event_recapture_text
    from lan_demo import LanDemo
    from live import wifi_address
    from feishu_voice import decode_voice
    from command_agent import AgentAction, AGENT_COMMAND_ACTIONS
    from inspection import Inspection, is_inspection
    from lan_probe import LanProbe
    from permissions import FEATURES
    from recording import RecordingController
    from wake_reply import spoken_parts
    from wake_assistant import (
        AssistantEventLedger, AssistantFacts, LocalAssistant, VerifiedAssistant,
    )
    from spiderman.agent.voice import MapLanguageBackend
    from security_console import DeviceCard, SecurityCommand
from spiderman.notifications.feishu_input import private_audio, private_text
from spiderman.notifications.feishu_output import Receipt
from spiderman.notifications.feishu_scope import Scope
from spiderman.notifications.device_card import (
    DEVICE_VERSION, device_card, private_device_control,
)
from spiderman.notifications.watch_card import (
    ACCESS_BUTTONS, EVENT_ACTIONS, EVENT_VERSION, HISTORY_ACTIONS,
    HISTORY_VERSION, INSPECTION_CONFIRM, history_card, private_control,
    private_event_control, private_history_control,
)


REFRESH_MENU = object()
PHOTO_INTERVAL_MS = 5000
PHOTO_BUDGET_MS = 5000
PHOTO_FRESH_MS = 2000
# Commands that change or consume capture state share one ordering key. A delayed
# start created before a stop can never reopen a session after it.
CONTROL = {"开启值守", "设防", "关闭值守", "撤防", "全部停止", "查看现场", "实时查看", "安卓直连",
           "语音喊话", "喊话", "双向对讲", "对讲", "拍照", "获取新图", "立即拍照",
           "结束查看", "结束通话", "网页测试", "结束测试", "现场演示", "网页喊话",
           "更多", "收起", "看现场"}
# Stop/refresh actions remain valid on a card whose menu epoch is stale.
STALE_OK = {"状态", "异常", "最近异常", "关闭值守", "全部停止", "结束查看", "结束通话",
            "查看留证", "留证", "本地留证", "事件留证", "事件历史"}
HISTORY_COMMANDS = ("查看留证", "留证", "本地留证", "事件留证", "事件历史")
CLEAR_HISTORY_COMMANDS = ("清空本地留证", "清空留证", "删除本地历史", "删除历史")
_ARCHIVE_CHANNELS = ("feishu_text", "feishu_card", "feishu_photo", "map_analysis",
                     "safe_recapture", "recapture", "recapture_map", "voice")
VOICE_REPEAT_COUNT = 2
VOICE_REPEAT_INTERVAL_MS = 5000
# Covers one bounded announcer wait plus a speaker/listener join without
# allowing a stuck playback owner to hold shutdown open indefinitely.
VOICE_MESSAGE_CLOSE_WAIT = 2.0


def _archive_delivery(channel, state):
    """Map an AutoEvents delivery state to the local archive vocabulary."""
    status = getattr(state, "status", "pending")
    detail = getattr(state, "detail", "") or ""
    attempts = int(getattr(state, "attempts", 0) or 0)
    if channel == "voice":
        if attempts == 0 and status == "pending":
            return "not_attempted", ""
        if status == "pending":
            return "attempted", detail or "queued"
        if status == "accepted":
            return "played", detail or "played_unverified"
        if status == "failed":
            return "failed", detail or "failed"
        if status == "unknown":
            return "unknown", detail or "unknown"
        return "not_played", detail or "skipped"
    if channel in ("map_analysis", "safe_recapture", "recapture_map"):
        if attempts == 0 and status == "pending":
            return "not_attempted", ""
        if status == "pending":
            return "attempted", detail or "pending"
        if status == "accepted":
            return "returned", detail or "observed"
        if status == "failed":
            return "failed", detail or "failed"
        if status == "unknown":
            return "unknown", detail or "unknown"
        return "blocked", detail or "skipped"
    if attempts == 0 and status == "pending":
        return "not_attempted", ""
    if status == "pending":
        return "attempted", detail or "queued"
    if status == "accepted":
        return "accepted", detail or "platform_accepted"
    if status == "failed":
        return "failed", detail or "failed"
    if status == "unknown":
        return "unknown", detail or "unknown"
    return "blocked", detail or "skipped"


def _notice_archive_sync(options):
    fn = options.get("_archive_sync") if isinstance(options, dict) else None
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def _status_markdown(summary):
    """Give the mobile status card a clear hierarchy without changing its facts."""
    lines = []
    for index, line in enumerate(str(summary).splitlines()):
        if index == 0:
            lines.append("**" + line + "**")
        elif "　" in line:
            label, value = line.split("　", 1)
            lines.append("**" + label + "**　" + value)
        else:
            lines.append(line)
    return "\n".join(lines)


@dataclass(frozen=True)
class Menu:
    summary: str
    actions: tuple
    epoch: int
    version: str = "edge-v1"
    links: tuple = ()
    confirmation: str = ""
    deadline: float = 0
    patch: bool = False
    # In-process identity only. Never put the invitation or its key in a callback.
    view_key: object = None
    view_phase: str = ""

    def card(self, code):
        def plain(text):
            return {"tag": "plain_text", "content": text}

        if self.view_phase in ("active", "ended"):
            active = self.view_phase == "active"
            return {
                "config": {"update_multi": True, "enable_forward": False},
                "elements": [
                    {"tag": "div", "text": plain(self.summary)},
                    {"tag": "action", "actions": [{
                        "tag": "button", "text": plain("结束" if active else "菜单"),
                        "value": {"version": self.version, "command": self.actions[0], "code": code},
                    }]},
                ],
            }

        labels = {}
        if self.version in ("edge-v2", "edge-v3"):
            labels.update({"拍照": "立即拍照", "异常": "最近异常",
                           "查看现场": "查看现场 · 安卓" if self.version == "edge-v2" else "实时查看"})
        if self.version == "edge-v3":
            labels.update({"拍照": "立即拍照", "异常": "最近异常", "查看现场": "安卓直连",
                           "语音喊话": "语音喊话", "双向对讲": "双向对讲",
                           "结束查看": "结束查看", "结束通话": "结束通话",
                           "全部停止": "全部停止", "权限设置": "权限设置",
                           "开启值守": "开启值守", "关闭值守": "关闭值守"})
        buttons = [{"tag": "button", "text": plain(labels.get(cmd, cmd)),
                    "value": {"version": self.version, "command": cmd, "code": code}}
                   for cmd in self.actions]
        title = "【松果独立值守】操作菜单"
        hint = "最新菜单有效 15 分钟。失效请发「状态」，也可直接发送指令。"
        if self.version == "edge-v3":
            hint = "菜单有效 15 分钟 · 失效后发「状态」刷新"
        if self.version == "inspection-v1":
            title = "松果 CAM · MiniCPM 巡检"
            hint = "仅最新卡片有效。失效请发「状态」。"
            if self.confirmation:
                buttons[0]["type"] = "primary"
        elif self.actions and self.actions[0] == "智能巡检":
            buttons[0]["type"] = "primary"
        link_buttons = [{"tag": "button", "type": "primary", "text": plain(label), "url": url}
                        for label, url in self.links]
        summary_text = ({"tag": "lark_md", "content": _status_markdown(self.summary)}
                        if self.version == "edge-v3" else plain(self.summary))
        hint_element = ({"tag": "note", "elements": [plain(hint)]}
                        if self.version == "edge-v3" else {"tag": "div", "text": plain(hint)})
        card = {
            "header": {"template": "blue", "title": plain(title)},
            "elements": [
                {"tag": "div", "text": summary_text},
                *({"tag": "action", "actions": buttons[i:i+3]} for i in range(0, len(buttons), 3)),
                *({"tag": "action", "actions": link_buttons[i:i+3]} for i in range(0, len(link_buttons), 3)),
                hint_element,
            ],
        }
        if self.version in ("edge-v2", "edge-v3"):
            card["config"] = {"update_multi": True, "enable_forward": False}
        return card


@dataclass(frozen=True)
class SentMenu:
    menu: Menu
    message_id: str
    code: str
    generation: int
    expires: float

    def matches(self, mid, code, command):
        return (self.message_id == mid and self.code == code and command in self.menu.actions
                and time.monotonic() < self.expires)


@dataclass(frozen=True)
class HistoryCard:
    summary: str
    buttons: tuple
    records: tuple = ()
    title: str = "本地留证"
    patch: bool = False
    deadline: float = 0

    def card(self, code):
        return history_card(self.summary, code, self.buttons, title=self.title)


@dataclass(frozen=True)
class SentHistory:
    card: HistoryCard
    message_id: str
    code: str
    generation: int
    expires: float

    @property
    def records(self):
        return self.card.records


@dataclass(frozen=True)
class HistoryCommand:
    command: str
    record_id: str = ""


@dataclass(frozen=True)
class EventCommand:
    command: str
    event_id: str


def failure_code(stage, error):
    kinds = [stage]
    for _ in range(4):
        kind = type(error).__name__.lower()
        kinds.append(kind if kind.isascii() and kind.isidentifier() else "error")
        if type(getattr(error, "errno", None)) is int:
            kinds.append(str(abs(error.errno)))
        error = error.__cause__ or error.__context__
        if error is None:
            break
    return "_".join(kinds)[:80]


class Commands:
    def __init__(self, config, database, started):
        self.scope = Scope(config["open_id"], config["chat_id"], "p2p", "edge", "watch")
        self.binding = dict(scope=self.scope, tenant_key=config["tenant_key"],
                            app_id=config["app_id"], max_age_ms=min(30000, config["max_event_age_ms"]))
        self.started = started
        self.last_at = 0
        self.db = sqlite3.connect(database, timeout=0.2)
        self.db.execute("CREATE TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY, at INTEGER NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS voice_claims("
                        "key TEXT PRIMARY KEY, at INTEGER NOT NULL, status TEXT NOT NULL)")
        self._db_thread = threading.get_ident()
        self._audio_updates = Queue(8)

    def take_audio(self, payload, now):
        """Validate and claim one private Feishu voice message, at most once."""
        if not isinstance(payload, dict):
            return None
        header = payload.get("header")
        event = payload.get("event")
        message = event.get("message") if isinstance(event, dict) else None
        if (not isinstance(header, dict) or header.get("event_type") != "im.message.receive_v1"
                or not isinstance(message, dict) or message.get("message_type") != "audio"):
            return None
        try:
            mid, created, file_key, duration = private_audio(payload, now_ms=now, **self.binding)
            if created < self.started:
                return None
            key = sha256((self.scope.chat_id + "/" + mid).encode()).hexdigest()
            with self.db:
                self.db.execute("DELETE FROM voice_claims WHERE at < ?", (now - 86400000,))
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO voice_claims VALUES (?,?,'unknown')",
                    (key, created)).rowcount
            if not inserted:
                return None
            return key, mid, created, file_key, duration, created + self.binding["max_age_ms"]
        except Exception:
            return None

    def mark_audio(self, key, status):
        if not isinstance(key, str) or status not in (
                "played", "denied", "expired", "busy", "failed", "offline", "unsupported"):
            return
        if threading.get_ident() != self._db_thread:
            # SQLite belongs to the command loop. Never retry a voice message
            # if its final receipt could not be persisted.
            try:
                self._audio_updates.put_nowait((key, status))
            except Full:
                pass
            return
        try:
            with self.db:
                self.db.execute("UPDATE voice_claims SET status=? WHERE key=?", (status, key))
        except Exception:
            pass

    def flush_audio(self):
        for _ in range(self._audio_updates.maxsize):
            try:
                item = self._audio_updates.get_nowait()
            except Empty:
                return
            self.mark_audio(*item)

    def take(self, payload, now, *, sent=None, epoch=None, event_cards=None, history=None,
             device_binding=None):
        header = payload.get("header") if isinstance(payload, dict) else None
        if not isinstance(header, dict):
            return None
        special = None
        text = ""
        try:
            if header.get("event_type") == "card.action.trigger":
                event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
                action = event.get("action") if isinstance(event.get("action"), dict) else {}
                value = action.get("value") if isinstance(action.get("value"), dict) else {}
                version = value.get("version")
                if version == EVENT_VERSION:
                    if not event_cards:
                        return None
                    code = value.get("code")
                    entry = event_cards.get(code) if isinstance(code, str) else None
                    if not isinstance(entry, dict) or entry.get("expires", 0) <= time.monotonic():
                        return None
                    mid, at, text, code2, event_id = private_event_control(
                        payload, now_ms=now, event=entry["event"],
                        message_id=entry["message_id"], code=code, **self.binding)
                    if text not in EVENT_ACTIONS:
                        return None
                    mid = "edge-event:" + header["event_id"]
                    special = EventCommand(text, event_id)
                elif version == HISTORY_VERSION:
                    if not history or history.expires <= time.monotonic():
                        return None
                    mid, at, command, code, record = private_history_control(
                        payload, now_ms=now, message_id=history.message_id,
                        code=history.code, records=history.records, **self.binding)
                    special = HistoryCommand(command, record)
                    mid = "edge-history:" + header["event_id"]
                elif version == DEVICE_VERSION:
                    if (device_binding is None
                            or device_binding.expires <= time.monotonic()):
                        return None
                    callback = private_device_control(
                        payload, now_ms=now, message_id=device_binding.message_id,
                        code=device_binding.code, revision=device_binding.revision,
                        allowed_actions=device_binding.allowed_actions, **self.binding)
                    at = callback.created_ms
                    special = SecurityCommand(callback.command, callback.device_id)
                    mid = "edge-device:" + header["event_id"]
                else:
                    if not sent:
                        return None
                    mid, at, text, code = private_control(payload, version=sent.menu.version,
                                                          now_ms=now, **self.binding)
                    if not sent or not sent.matches(mid, code, text):
                        return None
                    if sent.menu.epoch != epoch and text not in STALE_OK:
                        text = REFRESH_MENU
                    elif text in INSPECTION_CONFIRM:
                        if sent.menu.version != "inspection-v1" or not sent.menu.confirmation:
                            return None
                        text = "确认巡检 " + sent.menu.confirmation
                    mid = "edge-button:" + header["event_id"]
                    special = None
            else:
                mid, at, text = private_text(payload, now_ms=now, **self.binding)
                if text in ACCESS_BUTTONS:
                    text = "权限设置"
                elif text == "设备安全中心":
                    text = "设备安全"
        except (ValueError, PermissionError):
            return None
        if at < self.started:
            return None
        key = sha256(mid.encode()).hexdigest()
        with self.db:
            self.db.execute("DELETE FROM seen WHERE at < ?", (now - 86400000,))
            if not self.db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (key, at)).rowcount:
                return None
            if isinstance(text, str) and (text in CONTROL or is_inspection(text)):
                # A delayed start must never reopen a task stopped later.
                if not self.db.execute("INSERT INTO seen VALUES('control',?) ON CONFLICT(key) "
                                       "DO UPDATE SET at=excluded.at WHERE seen.at < excluded.at",
                                       (at,)).rowcount:
                    return None
        self.last_at = at
        return special if special is not None else text


class Monitor:
    def __init__(self, source, session, read, send, *, photo=None, live_factory=None, detectors=None,
                 menu=None, access=None, lease=None, web=None, online=None, photo_status=None,
                 metrics=None, signer=None, inspection_model=None, auto_model=None,
                 announcer=None, notice=None, wall_clock=None, auto_grants=None,
                 archive=None, recording_backend=None, recording_upload=None,
                 recording_chat=None, security_console=None, session_for=None,
                 read_for=None, wake_runtime=None, wake_access=None,
                 wake_vision_release=None, wake_vision_restore=None,
                 language_model=None, official_voice=None):
        self.signer = signer
        self.inspection = Inspection(inspection_model) if inspection_model is not None else None
        self.source, self.session, self.read, self.send = source, session, read, send
        self.session_for, self.read_for = session_for, read_for
        self.camera_profile = None
        self.security_console = security_console
        self.auto_grants = auto_grants
        self.archive = archive
        language_backend = None
        if (language_model is not None
                and callable(getattr(language_model, "complete_text_json", None))):
            language_backend = MapLanguageBackend(language_model.complete_text_json)
        self.local_assistant = VerifiedAssistant(LocalAssistant(), language_backend)
        self.assistant_events = AssistantEventLedger()
        self._recent_signals = ()
        self.wake_runtime = wake_runtime
        self.wake_access = wake_access
        self.wake_vision_release = wake_vision_release
        self.wake_vision_restore = wake_vision_restore
        self.official_voice = official_voice
        self._official_requested = False
        self._official_last_state = "idle"
        self._tool_snapshot = {}
        self._private_latch = False
        self._close_cleanup_pending = False
        self._cleanup_retries = 0
        self._cleanup_retry_at = None
        self._wake_started = False
        self._wake_vision_released = False
        self._wake_resource_fault = False
        self._wake_failed = ""
        self._wake_notice = ""
        self._wake_answer_lock = threading.Lock()
        self._wake_generation = 0
        self._assistant_people_available = False
        self._assistant_hazards_available = False
        self._assistant_detection_wall_ms = None
        self._assistant_detection_monotonic = None
        self.auto_policy = auto_grants.policy if auto_grants is not None else AutoPolicy()
        self.auto_events = AutoEvents(self.source, wall_clock=lambda: self.wall_clock() / 1000)
        self.auto_model = auto_model
        self.announcer = announcer
        self.notice = notice
        self.wall_clock = wall_clock or (lambda: time.time_ns() // 1_000_000)
        self._auto_job = None
        self._auto_paused = False
        self._auto_recapture = None
        self._auto_codes = {}
        self._auto_people = None
        self._auto_block_reason = ""
        self._auto_scores = {}
        self._notice_last_ms = {}
        self._voice_repeats = {}
        self._card_origin = False
        self._voice_message_lock = threading.Lock()
        self._manual_warning_active = False
        self._manual_warning_thread = None
        self.last_auto_gap_ms = None
        if self.announcer is not None:
            try:
                self.announcer.busy = self._auto_audio_busy
            except Exception:
                pass
        self.watch = self.owner = self.cam = self.lease_owner = None
        self._lease_identity = None
        self.fault = False
        self.recent = ""
        self.started = 0
        self.pending_notice = False
        self.photo, self.live_factory, self.detectors = photo, live_factory, detectors
        self.photos = self.video = False
        self.live = None
        self._pending_demo = None
        self._closing_live = None
        self._closing_live_purpose = None
        self._closing_live_requested = False
        self._closing_live_ui_done = False
        self._closing_pending_demo = None
        self._closing_pending_requested = False
        self._direct_view_key = None
        self.recording_chat = recording_chat if isinstance(recording_chat, str) else ""
        self.recording = (RecordingController(recording_backend, recording_upload)
                          if recording_backend is not None and callable(recording_upload)
                          and self.recording_chat else None)
        self._recording_live = None
        self._recording_ticket = None
        self._recording_deadline = None
        self._recording_worker = None
        self._recording_result = None
        self.probe = None
        self.request = None
        self.request_id = self.request_epoch = self.request_grant = None
        self.next_photo = 0
        self.count = None
        self.menu = menu
        self.access = access
        self.lease = lease or nullcontext
        self.problem = ""
        self.epoch = 0
        self.video_epoch = 0
        self.policy_version = 0
        self._photo_open_ms = None
        self.last_photo = {}
        self.last_photo_metrics = {}
        self.request_actor = ""
        self.web = web
        self.online = online or (lambda: True)
        self.photo_status = photo_status
        self.metrics = metrics
        self._web_view = False
        self._web_view_id = None
        self._web_view_started = None
        self._web_photo_state = "idle"
        self._web_photo_message = ""
        self._web_notice = ""
        self._web_seen = deque(maxlen=256)
        self._last_web_snapshot = None
        self._last_web_push = 0.0
        self._last_stop_ms = 0
        self.apply_grants()
        self._sync_web()

    # ----- grants and helpers -------------------------------------------------

    def apply_grants(self):
        if self.access:
            self.photos = self.access.policy.enabled("回图")
            self.video = self.access.policy.enabled("连线")

    def save_wake_access(self, enabled):
        """Persist the local-only grant for the resident wake listener."""
        if type(enabled) is not bool or self.wake_access is None:
            self.send("当前版本未提供小巡唤醒授权。")
            return False
        if enabled and self.wake_runtime is None:
            self.send("小巡唤醒组件不可用，未保存授权。")
            return False
        if not enabled:
            if not self._stop_wake_for_input():
                return False
        if not self.wake_access.save(enabled):
            self.send("唤醒授权保存失败，请在本机重试。")
            return False
        self._wake_failed = ""
        self._wake_notice = ""
        if not enabled:
            self.problem = ""
        return True

    def ask_local(self):
        if (not self._wake_started or not self.wake_access
                or not self.wake_access.enabled or self.wake_access.error
                or self._wake_input_blocked()):
            return False
        return self.wake_runtime.ask()

    def _wake_input_blocked(self):
        if (not self._web_online() or self.private or self.fault
                or self._cleanup_in_progress() or self._web_view
                or self.watch is not None or self.owner is not None
                or self.cam is not None
                or self._official_voice_busy()
                or self._official_requested
                or self._manual_warning_active or self._voice_message_lock.locked()
                or self.request is not None
                or self._auto_job is not None
                or (self.inspection is not None and self.inspection.busy())
                or self._recording_resources_active()):
            return True
        live = self.live
        if live is not None and not self._live_ended(live):
            return True
        if self.announcer is not None:
            try:
                state = self.announcer.state
            except Exception:
                return True
            if isinstance(state, dict) and (
                    state.get("current") is not None
                    or state.get("pending") is not None):
                return True
        return False

    def _cleanup_in_progress(self):
        return bool(
            self._close_cleanup_pending
            or self._closing_live is not None
            or self._closing_pending_demo is not None
        )

    def _mark_cleanup_failed(self, problem):
        self.fault = True
        if not self.problem:
            self.problem = problem
        self._close_cleanup_pending = True

    def _official_voice_busy(self):
        voice = self.official_voice
        if voice is None:
            return False
        try:
            return bool(voice.busy())
        except Exception:
            return True

    def _lease_identity_valid(self):
        identity = self._lease_identity
        validator = getattr(identity, "valid", None)
        if not callable(validator):
            return True
        try:
            return bool(validator())
        except Exception:
            return False

    def _enforce_lease_identity(self):
        """Stop all owned hardware consumers if the busy marker changed."""
        if self.lease_owner is None or self._lease_identity_valid():
            return True
        try:
            if self._official_voice_busy():
                self.official_voice.stop("ownership")
        except Exception:
            pass
        try:
            self.close()
        except Exception:
            self.fault = True
        self.fault = True
        self.problem = "运行占用标记已变化，请现场核查"
        return False

    def _official_start_block_reason(self, *, check_audio_lock=True):
        if self.private:
            return "private"
        if self._cleanup_in_progress():
            return "closing"
        if self.fault:
            return "fault"
        if not self._web_online():
            return "offline"
        # Keep the old session object as a barrier until its thread, audio and
        # camera resources have been synchronously cleaned up.
        pending = self._pending_demo
        if self.live is not None or (pending is not None and (
                not isinstance(pending, LanDemo) or not pending.unclaimed())):
            return "live"
        if self.watch is None and (self.owner is not None or self.cam is not None):
            return "busy"
        if (self.request is not None or self._web_view
                or self._recording_resources_active()
                or self._auto_job is not None
                or (self.inspection is not None and self.inspection.busy())
                or self._manual_warning_active
                or (check_audio_lock and self._voice_message_lock.locked())):
            return "busy"
        if self.announcer is not None:
            try:
                state = self.announcer.state
            except Exception:
                return "busy"
            if isinstance(state, dict) and (
                    state.get("current") is not None
                    or state.get("pending") is not None):
                return "busy"
        return ""

    def pet_voice_view(self):
        voice = self.official_voice
        if voice is None:
            return {"configured": False, "available": False, "fallback": True,
                    "state": "unavailable", "can_toggle": False,
                    "notice_code": "", "notice": ""}
        try:
            raw = voice.view()
            if not isinstance(raw, dict):
                raise ValueError
            state = raw.get("state")
            if state not in ("idle", "starting", "active", "stopping", "fault",
                             "failed", "timeout", "unavailable"):
                raise ValueError
            notice_code = raw.get("notice_code")
            notice = raw.get("notice")
            result = {
                "configured": True,
                "available": bool(raw.get("available")),
                "fallback": bool(raw.get("fallback", False)),
                "state": state,
                "can_toggle": bool(raw.get("can_toggle")),
                "notice_code": notice_code if isinstance(notice_code, str) else "",
                "notice": str(notice)[:32] if isinstance(notice, str) else "",
            }
        except Exception:
            return {"configured": True, "available": False, "fallback": False,
                    "state": "unavailable", "can_toggle": False,
                    "notice_code": "unavailable", "notice": "官方语音暂不可用"}
        blocked = self._official_start_block_reason()
        if result["state"] == "idle":
            result["available"] = bool(result["available"] and not blocked)
            result["can_toggle"] = bool(result["can_toggle"] and not blocked)
        elif result["state"] in ("starting", "active"):
            # A fault in an unrelated resource must not trap an already
            # running official microphone session without a stop control.
            result["can_toggle"] = bool(result["can_toggle"])
        else:
            result["can_toggle"] = False
        if blocked == "busy" and result["state"] == "idle":
            result["notice_code"] = "resource_busy"
            result["notice"] = "当前正在使用麦克风或扬声器"
        if (self.watch is not None and not self.private and not self.fault
                and result["state"] in ("idle", "starting", "active")
                and result["notice_code"] in ("", "starting", "ended")):
            label = studio_analysis.attention_label(self._tool_snapshot, time.monotonic())
            if label:
                result["notice"] = f"近两分钟 · {label}，请核实"
        return result

    def pet_voice_toggle(self):
        view = self.pet_voice_view()
        if not view.get("configured") or not view.get("can_toggle"):
            return False
        state = view.get("state")
        if state == "idle":
            if self._official_requested:
                self._official_requested = False
            else:
                self._official_requested = True
            return True
        if state in ("starting", "active"):
            self._official_requested = False
            return True
        return False

    def _sync_official_voice(self):
        voice = self.official_voice
        if voice is None:
            return
        try:
            voice.step()
        except Exception:
            try:
                voice.stop("manual")
            except Exception:
                self.fault = True
                self.problem = "语音资源释放异常，请到现场检查"
            self._official_requested = False
        try:
            state = voice.view().get("state", "unavailable")
        except Exception:
            state = "unavailable"
        if (self._official_last_state in ("starting", "active", "stopping")
                and state == "idle"):
            self._official_requested = False
        if self._official_requested and state == "idle":
            if self._start_official_voice():
                # The sampled idle state predates this start. Preserve the
                # new state so an immediate exit consumes the tap exactly once.
                state = self._official_last_state
            else:
                self._official_requested = False
        elif not self._official_requested and state in ("starting", "active"):
            try:
                voice.stop("manual")
                state = voice.view().get("state", state)
            except Exception:
                self.fault = True
                self.problem = "语音资源释放异常，请到现场检查"
        if state == "fault":
            self.fault = True
            self.problem = "语音资源释放异常，请到现场检查"
        self._official_last_state = state
        if not self._official_voice_busy():
            if (state == "idle" and not self.fault
                    and isinstance(self._pending_demo, LanDemo)):
                self._pending_demo.resume_claim()
            self._release_lease_if_idle()

    def _start_official_voice(self):
        voice = self.official_voice
        if (voice is None or self._official_start_block_reason()
                or not self._voice_message_lock.acquire(False)):
            return False
        try:
            try:
                if self._official_start_block_reason(check_audio_lock=False):
                    return False
                # A status menu pre-creates an unused LAN invitation. Only
                # reserve it if the browser hasn't claimed it since the tap.
                pending = self._pending_demo
                if pending is not None and not pending.unclaimed(pause=True):
                    return False
                self._ensure_lease()
            except FileExistsError:
                self.problem = "设备有占用标记，请现场核查"
                return False
            except Exception:
                return False
            if not self._stop_wake_for_input():
                self._release_lease_if_idle()
                return False
            if self._official_start_block_reason(check_audio_lock=False):
                self._release_lease_if_idle()
                return False
            if self.announcer is not None:
                try:
                    self.announcer.stop("official_voice")
                    if not self._wait_announcer():
                        self._release_lease_if_idle()
                        return False
                except Exception:
                    self._release_lease_if_idle()
                    return False
                if self._official_start_block_reason(check_audio_lock=False):
                    self._release_lease_if_idle()
                    return False
            try:
                started = bool(voice.start())
            except Exception:
                started = False
            if not started:
                try:
                    failed_state = voice.view().get("state")
                except Exception:
                    failed_state = "fault"
                if failed_state == "fault":
                    self.fault = True
                    self.problem = "语音资源释放异常，请到现场检查"
                self._release_lease_if_idle()
                return False
            try:
                self._official_last_state = voice.view().get(
                    "state", "starting"
                )
            except Exception:
                self._official_last_state = "starting"
            return True
        finally:
            self._voice_message_lock.release()

    def tool_snapshot(self):
        """Return an immutable, bounded view for the official tool bridge."""
        return dict(self._tool_snapshot)

    def _clear_tool_detection(self):
        self._assistant_people_available = False
        self._assistant_hazards_available = False
        self._assistant_detection_wall_ms = None
        self._assistant_detection_monotonic = None

    def _publish_tool_snapshot(self, *, force_privacy=False):
        captured = time.monotonic()
        private = bool(self.private or force_privacy)
        closing = self._cleanup_in_progress()
        if private:
            mode = "privacy"
        elif self.fault or closing:
            mode = "fault"
        elif not self._web_online():
            mode = "offline"
        elif self.watch is not None:
            mode = ("armed" if getattr(self.watch, "reference", None) is not None
                    else "pending")
        else:
            mode = "unarmed"
        camera_active = bool(self.cam is not None and not private and not closing)
        detected = getattr(self, "_assistant_detection_monotonic", None)
        detection_fresh = bool(
            type(detected) in (int, float)
            and math.isfinite(detected)
            and 0 <= captured - detected <= 5
        )
        detection_usable = bool(
            mode in ("armed", "pending")
            and camera_active
            and detection_fresh
        )
        people_available = bool(
            detection_usable
            and self._assistant_people_available
            and type(self.count) is int and 0 <= self.count <= 9999
        )
        gates = getattr(self.watch, "gates", {}) if self.watch is not None else {}
        hazard_states = {}
        if isinstance(gates, dict):
            for name in ("fire", "smoke"):
                gate = gates.get(name)
                active = getattr(gate, "active", None)
                count = getattr(gate, "count", None)
                if (type(active) is bool
                        and type(count) is int and count >= 0):
                    hazard_states[name] = active
        hazards_available = bool(
            detection_usable and self._assistant_hazards_available
            and len(hazard_states) == 2
        )
        active = tuple(
            name for name in ("fire", "smoke")
            if hazards_available and hazard_states[name]
        )
        self._tool_snapshot = {
            "captured_monotonic": captured,
            "detected_monotonic": (
                detected if people_available or hazards_available else None
            ),
            "online": bool(self._web_online()),
            "mode": mode,
            "camera": camera_active,
            "people_available": people_available,
            "people_count": self.count if people_available else None,
            "hazards_available": hazards_available,
            "active_hazards": active,
            "recent_signals": (getattr(self, "_recent_signals", ())
                               if mode in ("armed", "pending") else ()),
            "privacy": private,
            "fault": bool(self.fault or closing),
        }

    def _release_wake_vision(self):
        if self._wake_vision_released:
            return True
        callback = self.wake_vision_release
        if callback is None:
            return True
        try:
            callback()
        except Exception:
            return False
        self._wake_vision_released = True
        return True

    def _mark_wake_resource_fault(self, problem):
        self._wake_resource_fault = True
        self.fault = True
        self.problem = problem

    def _clear_wake_resource_fault(self):
        if not self._wake_resource_fault:
            return
        wake_problems = {
            "小巡识别后视觉检测恢复失败，请到现场检查",
            "小巡唤醒未能释放麦克风，请到现场检查",
            "小巡语音资源未能释放，请到现场检查",
        }
        if self.fault and self.problem in wake_problems:
            self.fault = False
            self.problem = ""
        self._wake_resource_fault = False

    def _restore_wake_vision(self):
        if not self._wake_vision_released:
            self._clear_wake_resource_fault()
            return True
        callback = self.wake_vision_restore
        if callback is None:
            self._wake_vision_released = False
            self._clear_wake_resource_fault()
            return True
        try:
            callback()
        except Exception:
            self._mark_wake_resource_fault(
                "小巡识别后视觉检测恢复失败，请到现场检查"
            )
            self.send(self.problem + "。")
            return False
        self._wake_vision_released = False
        self._clear_wake_resource_fault()
        return True

    def _drain_wake(self):
        try:
            return self.wake_runtime.drain()
        except Exception:
            return ()

    def _stop_wake_for_input(self):
        """Release speech and restore vision before another consumer starts."""
        self._wake_generation += 1
        runtime = self.wake_runtime
        if runtime is None or not self._wake_started:
            return self._restore_wake_vision()
        try:
            released = bool(runtime.stop())
        except Exception:
            released = False
        if released:
            self._wake_started = False
            self._drain_wake()
            return self._restore_wake_vision()
        self._wake_started = True
        self._mark_wake_resource_fault(
            "小巡唤醒未能释放麦克风，请到现场检查"
        )
        if self._wake_notice != self.problem:
            self._wake_notice = self.problem
            self.send(self.problem + "。")
        return False

    def _sync_wake(self, now):
        runtime = self.wake_runtime
        policy = self.wake_access
        if runtime is None or policy is None:
            return
        enabled = bool(policy.enabled and not policy.error)
        if not enabled or self._wake_input_blocked():
            if self._wake_started or self._wake_vision_released:
                self._stop_wake_for_input()
            else:
                # Never replay wake events queued before a disconnect.
                self._drain_wake()
            return
        if not self._wake_failed and not self._wake_started:
            try:
                self._wake_started = bool(runtime.start())
            except Exception:
                self._wake_started = False
                self._wake_failed = "speech_start_failed"
                self.problem = "小巡唤醒启动失败，请检查板端语音组件"
                self.send(self.problem + "。")
        for kind, value in self._drain_wake():
            if kind == "woke":
                if not self._release_wake_vision():
                    cancel = getattr(runtime, "cancel_utterance", None)
                    if callable(cancel):
                        cancel()
                    self.send("小巡：视觉检测暂未释放，请稍后再试。")
                    continue
                begin = getattr(runtime, "begin_utterance", None)
                try:
                    allowed = True if begin is None else bool(begin())
                except Exception:
                    allowed = False
                if not allowed:
                    cancel = getattr(runtime, "cancel_utterance", None)
                    if callable(cancel):
                        cancel()
                    self._restore_wake_vision()
                    self.send("小巡：语音识别资源暂不可用。")
                    continue
                self.send("小巡：我在，请说。")
            elif kind == "transcript" and isinstance(value, str) and value.strip():
                if self._restore_wake_vision() and not self._schedule_wake_answer(value):
                    give = getattr(runtime, "give_reply", None)
                    if callable(give):
                        give(("unavailable",))
            elif kind == "playback_failed":
                self.send("小巡：现场播音失败，请查看文字回复。")
            elif kind == "timeout":
                self._restore_wake_vision()
                self.send("小巡：没有听清，先回到等待唤醒。")
            elif kind == "failed":
                code = value if isinstance(value, str) and value else "speech_unavailable"
                self._wake_failed = code[:40]
                try:
                    released = bool(runtime.stop())
                except Exception:
                    released = False
                if released:
                    self._wake_started = False
                    self.problem = {
                        "mic_init_failed": "小巡 · 麦克风启动失败",
                        "kws_config_failed": "小巡 · 关键词加载失败",
                        "sensevoice_timeout": "小巡 · 短句识别启动超时",
                        "sensevoice_run_failed": "小巡 · 短句识别失败",
                    }.get(code, "小巡唤醒暂不可用，请检查板端语音模型")
                    self._restore_wake_vision()
                else:
                    # The runtime still owns the microphone, NPU or AI ISP.
                    # Keep every conflicting consumer blocked until an explicit
                    # stop() can prove that release succeeded.
                    self._wake_started = True
                    self._mark_wake_resource_fault(
                        "小巡语音资源未能释放，请到现场检查"
                    )
                self.send(self.problem + "。")

    def _schedule_wake_answer(self, text):
        """Answer away from the camera loop; MAP failures must not stall frames."""
        generation = self._wake_generation

        def current():
            return (generation == self._wake_generation and self.wake_access
                    and self.wake_access.enabled and not self.wake_access.error
                    and not self.private and not self.fault and self._web_online())

        if not self._wake_answer_lock.acquire(False):
            self.send("小巡：上一问仍在处理，请稍候。")
            return False
        try:
            facts = self.assistant_facts()
        except Exception:
            self._wake_answer_lock.release()
            self.send("小巡：本地状态暂时不可用，未执行任何操作。")
            return False

        def answer():
            value = "小巡：本地状态暂时不可用，未执行任何操作。"
            parts = ("unavailable",)
            give = getattr(self.wake_runtime, "give_reply", None)
            try:
                if not current():
                    return
                if callable(give) and isinstance(self.local_assistant, VerifiedAssistant):
                    intent, value = self.local_assistant.resolve(text, facts)
                    parts = spoken_parts(intent, facts)
                else:
                    value = self.local_assistant.answer(text, facts)
            except Exception:
                pass
            finally:
                self._wake_answer_lock.release()
            if current():
                if callable(give):
                    give(parts)
                self.send(value)

        try:
            threading.Thread(
                target=answer,
                name="edge-wake-answer",
                daemon=True,
            ).start()
        except Exception:
            self._wake_answer_lock.release()
            self.send("小巡：回答任务启动失败，未执行任何操作。")
            return False
        return True

    def wake_view(self):
        if self.wake_access is None:
            return {"enabled": False, "state": "unavailable", "code": "not_installed"}
        state = "disabled"
        code = "disabled"
        if self.wake_access.error:
            state, code = "error", "policy_invalid"
        elif self.wake_access.enabled and self._wake_failed:
            state, code = "error", self._wake_failed
        elif self.wake_access.enabled and self._wake_started:
            try:
                view = self.wake_runtime.view()
            except Exception:
                view = {}
            state = view.get("state", "running")
            code = view.get("code", "running")
        elif self.wake_access.enabled:
            state, code = "paused", "resource_busy"
        return {"enabled": bool(self.wake_access.enabled),
                "state": state, "code": code}

    @property
    def private(self):
        return bool(
            getattr(self, "_private_latch", False)
            or (self.access and self.access.policy.privacy)
        )

    def _calibrated(self):
        # A watch starts tracking people before an empty scene is available.
        return getattr(self.watch, "reference", None) is not None

    def _effective(self, name):
        if not self.access or self.access.error:
            return False
        if self._calibrated():
            return self.access.policy.enabled(name)
        return self.access.policy.standby_enabled(name)

    def _photo_allowed(self):
        if (self.private or self.fault or self._official_voice_busy()
                or self._official_requested or self._cleanup_in_progress()
                or self.photo is None or self._auto_job is not None):
            return False
        if self.access:
            return self._effective("回图")
        # Legacy local-toggle mode keeps the 0.3.1 calibration gate.
        return self.photos and self._calibrated()

    def _video_allowed(self):
        if (self.private or self.fault or self._official_voice_busy()
                or self._official_requested or self._cleanup_in_progress()
                or not self.live_factory or self._auto_job is not None):
            return False
        if self.access:
            return self._effective("连线")
        return self.video and self._calibrated()

    def _voice_allowed(self, name):
        if (self.private or self.fault or self._official_voice_busy()
                or self._official_requested or self._cleanup_in_progress()
                or not self.live_factory or not self.access
                or self._auto_job is not None):
            return False
        # A v1 喊话 grant may still set P on an authorized video session.
        return not self.access.policy.legacy and self._effective(name)

    def _denied(self, name):
        if self.access and self.access.error:
            return "授权异常，请到现场检查。"
        if self.access and not self._calibrated():
            if not self.access.policy.standby:
                if self.watch is not None:
                    return "环境待校准。请等已设防后再试，或在设备上允许「待机使用」。"
                return "需在设备上首次允许待机使用。请在板端「授权设置」勾选「待机使用」并保存。"
            if self.access.policy.standby_paused:
                return "待机使用已暂停，请在「权限设置」恢复。"
        if name == "喊话" and self.access and self.access.policy.legacy:
            return "独立喊话需在设备「授权设置」确认喊话授权并保存。"
        return "请在「权限设置」核对" + name + "授权。首次授权需在松果 CAM 上完成。"

    @staticmethod
    def _live_purpose(live):
        purpose = getattr(live, "purpose", "video")
        return purpose if isinstance(purpose, str) else "video"

    @staticmethod
    def _live_claimed(live):
        grant = getattr(live, "grant", None)
        used = getattr(grant, "used", True)
        return used if isinstance(used, bool) else True

    @staticmethod
    def _live_ended(live):
        closed = getattr(live, "closed", None)
        if closed is not None and hasattr(closed, "is_set"):
            try:
                state = closed.is_set()
                if isinstance(state, bool) and state:
                    return True
            except Exception:
                pass
        # LanDemo.deadline limits only the unclaimed invitation. A claimed
        # heartbeat view has no wall-clock expiry and is stopped by close,
        # loss of heartbeat or permission revocation.
        if isinstance(live, LanDemo):
            return False
        grant = getattr(live, "grant", None)
        deadline = getattr(grant, "deadline", None)
        if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
            return True
        return False

    @staticmethod
    def _live_remaining(live):
        if isinstance(live, LanDemo):
            return None
        deadline = getattr(getattr(live, "grant", None), "deadline", None)
        if isinstance(deadline, (int, float)):
            return max(0, int(deadline - time.monotonic()))
        return None

    # ----- Feishu web center (lan-web-v1) -------------------------------------

    def _web_running(self):
        return bool(self.web is not None and getattr(self.web, "running", False))

    def _web_online(self):
        try:
            return bool(self.online())
        except Exception:
            return False

    def _web_allowed(self):
        return bool(self._web_running() and self.access and not self.access.error
                    and self.access.policy.web_enabled)

    def _web_video_allowed(self):
        if (not self._web_allowed() or self.private or self.fault or not self._web_online()
                or self._official_voice_busy() or self._official_requested
                or self._cleanup_in_progress() or self._auto_job is not None):
            return False
        if self.access.policy.legacy:
            return False
        if self.watch is not None:
            return self.access.policy.enabled("连线")
        return self.access.policy.standby_enabled("连线")

    def _sync_web(self, *, invalidate=False):
        if self.web is None:
            return
        enabled = bool(self.access and not self.access.error and self.access.policy.web_enabled)
        was_view = self._web_view
        try:
            if invalidate:
                self.web.invalidate_sessions()
            self.web.set_enabled(enabled)
        except Exception:
            pass
        if was_view and (not enabled or invalidate):
            self._web_view = False
            self._web_view_id = None
            self.video_epoch += 1
            if self.watch is None and self.owner is not None:
                self._close_camera()
            else:
                self._release_lease_if_idle()
        self._push_web_state(force=True)

    def _web_view_running(self):
        if not self._web_view or self.web is None:
            return False
        try:
            return bool(self.web.view_active())
        except Exception:
            return False

    def _end_web_view(self, reason="ended", *, from_server=True):
        was = self._web_view
        self._web_view = False
        self._web_view_id = None
        self._web_view_started = None
        if self.web is not None and was:
            try:
                self.web.end_view(reason if reason in ("ended", "privacy", "revoked") else "ended",
                                  from_server=from_server)
            except Exception:
                pass
        if was:
            self.video_epoch += 1
            if self.watch is None and self.owner is not None:
                self._close_camera()
            else:
                self._release_lease_if_idle()

    def web_snapshot(self, now=None):
        """Sanitized state pushed to the LAN page. No media or identifiers."""
        now = int(now if isinstance(now, (int, float)) and not isinstance(now, bool)
                  else time.time() * 1000)
        online = self._web_online()
        active = self._web_view_running() if online else False
        if not online:
            mode = "offline"
        elif self.private:
            mode = "privacy"
        elif self.watch is not None:
            mode = "armed" if self._calibrated() else "pending"
        else:
            mode = "unarmed"
        labels = {"unarmed": "未设防", "pending": "环境待校准", "armed": "已设防",
                  "privacy": "隐私模式", "offline": "设备离线"}
        recent = None
        if self.recent:
            if "（北京时间） · " in self.recent:
                at, text = self.recent.split("（北京时间） · ", 1)
                recent = {"at": at, "text": text}
            else:
                recent = {"at": "", "text": self.recent}
        photo_state, photo_message = self._web_photo_state, self._web_photo_message
        if self.request is not None:
            photo_state = "pending"
            photo_message = photo_message or "正在采集新画面"
        elif photo_state == "pending" and callable(self.photo_status):
            try:
                info = self.photo_status() or {}
            except Exception:
                info = {}
            status = info.get("status") if isinstance(info, dict) else None
            if status == "accepted":
                photo_state, photo_message = "sent", "飞书已受理（不代表手机已实收）"
            elif status in ("failed", "unknown"):
                photo_state, photo_message = "failed", "图片发送未确认，请检查权限；未重发"
        android_live = self.live is not None and not self._live_ended(self.live)
        control = bool(online and not self.private and not self.fault
                       and self.access and not self.access.error)
        remaining = 0
        if active and self.web is not None:
            try:
                remaining = int(self.web.view_remaining_ms())
            except Exception:
                remaining = 0
        return {
            "device": {"name": "松果 CAM", "online": online},
            "mode": mode,
            "modeLabel": labels[mode],
            "count": self.count,
            "updatedAt": now,
            "capabilities": {
                "photo": bool(online and self._photo_allowed()),
                "video": bool(self._web_video_allowed() and not android_live),
                "speak": False,
                "talk": False,
                "control": control,
            },
            "recent": recent,
            "media": {"active": active, "remainingMs": remaining,
                      "purpose": "video" if active else ""},
            "photo": {"pending": self.request is not None, "last": photo_state,
                      "message": photo_message},
            "notice": self._web_notice or self.problem or "",
            "generation": self.menu_epoch,
        }

    def _push_web_state(self, now=None, *, force=False):
        if not self._web_running():
            return
        try:
            snapshot = self.web_snapshot(now)
        except Exception:
            return
        key = {k: v for k, v in snapshot.items() if k != "updatedAt"}
        moment = time.monotonic()
        if not force and key == self._last_web_snapshot and moment - self._last_web_push < 1.0:
            return
        try:
            self.web.set_state(snapshot)
        except Exception:
            return
        self._last_web_snapshot = key
        self._last_web_push = moment

    def _photo_refused(self, message):
        self._web_photo_state = "failed"
        self._web_photo_message = message
        self.send(message)

    def _handle_web_intent(self, intent, now):
        if not isinstance(intent, dict):
            return
        kind = intent.get("type")
        at = intent.get("at")
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            at = now
        if kind == "view_stop":
            self._last_stop_ms = max(self._last_stop_ms, int(at))
            if self._web_view and (intent.get("id") == self._web_view_id
                                   or intent.get("reason") in ("expired", "disconnected",
                                                                 "client_stop", "revoked")):
                self._end_web_view("ended", from_server=True)
            return
        if kind == "view_start":
            view_id = intent.get("id")
            if self.inspection and self.inspection.busy():
                self.web.deny_view(view_id, "busy")
                return
            if not isinstance(view_id, str) or not view_id:
                return
            if int(at) < self._last_stop_ms:
                try:
                    self.web.deny_view(view_id, "stale")
                except Exception:
                    pass
                self._web_notice = "旧的查看请求已失效，请重新点击开始查看。"
                return
            if self.private or self.fault or not self._web_video_allowed():
                try:
                    self.web.deny_view(view_id, "denied")
                except Exception:
                    pass
                return
            if self.live is not None and not self._live_ended(self.live):
                try:
                    self.web.deny_view(view_id, "busy")
                except Exception:
                    pass
                return
            if self._web_view:
                try:
                    self.web.deny_view(view_id, "busy")
                except Exception:
                    pass
                return
            if not self._stop_wake_for_input():
                try:
                    self.web.deny_view(view_id, "unavailable")
                except Exception:
                    pass
                return
            if self.watch is None:
                try:
                    self._open_camera(LIVE_HD)
                except Exception as exc:
                    self.problem = ("相机有占用标记，请现场核查" if isinstance(exc, FileExistsError)
                                    else "相机启动失败，请检查设备")
                    self._web_notice = self.problem
                    try:
                        self.web.deny_view(view_id, "unavailable")
                    except Exception:
                        pass
                    return
            try:
                self.web.activate_view(view_id)
            except Exception:
                if self.watch is None and self.owner is not None:
                    self._close_camera()
                try:
                    self.web.deny_view(view_id, "expired")
                except Exception:
                    pass
                return
            self._web_view = True
            self._web_view_id = view_id
            self._web_view_started = time.monotonic()
            self._web_notice = ""
            self._stop_probe()
            self.video_epoch += 1
            if self.metrics is not None:
                try:
                    self.metrics.count("web_view_starts")
                except Exception:
                    pass
            if self.menu:
                self.show_status("网页查看已开始。\n")
            return
        if kind != "action":
            return
        item_id, action = intent.get("id"), intent.get("action")
        if not isinstance(item_id, str) or item_id in self._web_seen:
            return
        self._web_seen.append(item_id)
        if action in ("watch_stop", "all_stop"):
            self._web_notice = ""
            self.command("关闭值守" if action == "watch_stop" else "全部停止", now, actor="web", at=int(at))
            return
        if int(at) < self._last_stop_ms:
            self._web_notice = "操作已过期，未执行。"
            if self.metrics is not None:
                try:
                    self.metrics.count("web_action_stale")
                except Exception:
                    pass
            return
        if not self._web_online():
            self._web_notice = "设备离线，未执行。"
            return
        if action == "watch_start":
            self._web_notice = ""
            self.command("开启值守", now, actor="web", at=int(at))
        elif action == "photo":
            self._web_notice = ""
            self.command("拍照", now, actor="web", at=int(at))

    def _poll_web(self, now):
        if self.web is None:
            return
        try:
            intents = self.web.drain_intents()
        except Exception:
            intents = []
        for intent in intents or ():
            try:
                self._handle_web_intent(intent, now)
            except Exception:
                continue
        if self._web_view and not self._web_view_running():
            self._end_web_view("ended", from_server=True)

    # ----- hardware ownership ------------------------------------------------

    def _ensure_lease(self):
        if self.lease_owner is not None:
            if not self._lease_identity_valid():
                self.fault = True
                self.problem = "运行占用标记已变化，请现场核查"
                raise PermissionError("busy marker changed")
            return
        owner = self.lease()
        identity = owner.__enter__()
        self.lease_owner = owner
        self._lease_identity = identity

    def _release_lease_if_idle(self):
        if self.lease_owner is None or self._cleanup_in_progress():
            return
        if (self.watch is not None or self.owner is not None
                or self.live is not None or self._official_voice_busy()):
            return
        owner = self.lease_owner
        try:
            owner.__exit__(None, None, None)
        except Exception:
            self.fault = True
            self.problem = "相机释放异常，请到现场检查"
            return
        self.lease_owner = None
        self._lease_identity = None

    def _release_lease_force(self):
        owner = self.lease_owner
        if owner is None:
            return True
        try:
            owner.__exit__(None, None, None)
        except Exception:
            self.fault = True
            self.problem = "相机释放异常，请到现场检查"
            return False
        self.lease_owner = None
        self._lease_identity = None
        return True

    def _open_camera(self, profile=WATCH):
        if self._cleanup_in_progress():
            raise OSError("cleanup pending")
        if ((self._wake_started or self._wake_vision_released)
                and not self._stop_wake_for_input()):
            raise OSError("wake release failed")
        if self.owner is not None and self.cam is not None:
            if self.session_for is None or self.camera_profile == profile:
                return self.cam
            if not self._close_camera():
                raise OSError("camera release failed")
        if self.fault:
            return None
        self._ensure_lease()
        owner = None
        try:
            owner = (self.session_for(profile) if self.session_for is not None
                     else self.session())
            cam = owner.__enter__()
        except Exception:
            self._release_lease_if_idle()
            raise
        self.owner, self.cam = owner, cam
        self.camera_profile = profile
        return cam

    def _read_camera(self, profile=WATCH):
        if self.read_for is not None:
            return self.read_for(self.cam, self.source, profile)
        return self.read(self.cam, self.source)

    def _live_profile(self):
        if isinstance(self.live, LanDemo):
            return live_profile(getattr(self.live, "quality", "hd"))
        return LEGACY

    def _close_camera(self):
        owner = self.owner
        self._clear_tool_detection()
        ok = True
        if owner is not None:
            try:
                owner.__exit__(None, None, None)
            except Exception:
                self.fault = True
                self.problem = "相机释放异常，请到现场检查"
                ok = False
            else:
                self.owner = None
                self.cam = None
                self.camera_profile = None
        else:
            self.cam = None
            self.camera_profile = None
        if not ok:
            self._push_web_state(force=True)
            return False
        self._release_lease_if_idle()
        self._push_web_state(force=True)
        return ok

    # ----- policy changes ----------------------------------------------------

    def save_auto_policy(self, policy):
        if not isinstance(policy, AutoPolicy):
            raise ValueError("invalid auto policy")
        old = self.auto_policy
        if self.auto_grants is not None:
            self.auto_grants.save(policy)
        self.auto_policy = policy
        if old.retain_images_enabled and not policy.retain_images_enabled and self.archive is not None:
            self.archive.discard_previews()
        if self.announcer is not None:
            try:
                self.announcer.mute(not policy.voice_enabled)
                if not policy.voice_enabled:
                    self.announcer.stop("policy")
                    self._wait_announcer()
            except Exception:
                pass
        if old.capture and not policy.capture:
            hook = getattr(self.auto_events, "clear_pending", None)
            if callable(hook):
                try:
                    hook("capture_disabled")
                except Exception:
                    pass
        self._auto_policy_changed(old)
        self._push_web_state(force=True)

    def auto_summary(self):
        policy = self.auto_policy
        base_photo = bool(self.access and not self.access.error
                          and (self._effective("回图") if self._calibrated() else
                               self.access.policy.standby_enabled("回图")))

        def label(on, name, paused=False, reason=""):
            if not on:
                return name + "关"
            if paused:
                return name + "已暂停"
            return name + ("开" if not reason else "不可用（" + reason + "）")

        reasons = []
        if not self._web_online():
            reasons_p = "设备离线"
        else:
            reasons_p = ""
        if not base_photo:
            reasons_p = "需回图和本轮现场授权"
        feishu = label(policy.capture and policy.feishu, "自动飞书图", policy.feishu_paused, reasons_p)
        if not policy.capture and policy.feishu:
            feishu = "自动飞书图需先开事件抓拍"
        map_reason = ""
        if not self._web_online():
            map_reason = "设备离线"
        elif self.auto_model is None:
            map_reason = "未配置 MAP 模型"
        elif policy.capture and policy.map and not self._auto_map_key_available():
            map_reason = "未配置有效 MAP 临时密钥"
        map_text = label(policy.capture and policy.map, "自动MAP", policy.map_paused, map_reason)
        if not policy.capture and policy.map:
            map_text = "自动MAP需先开事件抓拍"
        recapture = label(policy.capture and policy.recapture, "自动复拍", policy.recapture_paused)
        if not policy.capture and policy.recapture:
            recapture = "自动复拍需先开事件抓拍"
        recapture_map_reason = map_reason
        if not policy.map:
            recapture_map_reason = "需先开自动MAP"
        recapture_map = label(
            policy.capture and policy.recapture and policy.recapture_map,
            "复拍再传MAP",
            policy.recapture_paused or policy.map_paused,
            recapture_map_reason)
        if not policy.capture and policy.recapture_map:
            recapture_map = "复拍再传MAP需先开事件抓拍"
        elif policy.capture and not policy.recapture and policy.recapture_map:
            recapture_map = "复拍再传MAP需先开自动复拍"
        voice = label(policy.voice, "语音警告", policy.voice_paused)
        if not policy.voice:
            voice = "语音警告关"
        if policy.capture and policy.safe_recapture:
            supplement = label(policy.safe_recapture_enabled, "安全补采", False,
                               "" if policy.map else "需先开自动MAP")
        else:
            supplement = "安全补采关"
        return " · ".join((label(policy.capture, "事件抓拍"), feishu, map_text,
                            recapture, recapture_map, voice, supplement))

    def _set_auto_block(self, reason):
        labels = {
            "capture_disabled": "事件抓拍未开启",
            "person_candidate": "人员候选（低置信）",
            "people_present": "画面中有人",
            "people_not_clear": "人员状态未确认",
            "people_detection_unavailable": "人员检测不可用",
            "stable_people_not_zero": "已记录人员",
            "no_event_photo": "事件无图片",
            "invalid_jpeg": "抓拍帧无效",
            "missing_frame": "缺少抓拍帧",
            "source_mismatch": "图像来源不匹配",
            "frame_stale": "抓拍帧过期",
            "frame_time_future": "抓拍帧时间异常",
            "map_key_missing": "未配置有效 MAP 临时密钥",
            "no_model": "未配置 MAP 模型",
            "offline": "设备离线",
            "not_armed": "未设防",
            "other_task": "其他查看/巡检任务占用",
            "other_task_active": "其他查看/巡检任务占用",
            "capture_not_granted": "事件抓拍未开启",
            "map_not_granted_or_paused": "自动MAP未开或已暂停",
            "photo_permission_missing": "未授予回图权限",
            "event_closed": "事件已结束",
            "safe_recapture_not_granted": "未授权安全补采",
            "safe_recapture_used": "已使用一次安全补采",
            "not_permitted": "当前授权不允许",
        }
        self._auto_block_reason = labels.get(reason, "其他条件未满足")

    def auto_diagnostic(self):
        if not self._auto_block_reason and not (
                self.watch is not None and self.auto_policy.capture_enabled):
            return ""
        parts = ["自动诊断"]
        if self._auto_block_reason:
            parts.append("阻断=" + self._auto_block_reason)
        scores = self._auto_scores if isinstance(self._auto_scores, dict) else {}
        try:
            parts.append("NPU 检测分数 人={:.2f} 框={:.2f} 火={:.2f} 烟={:.2f}".format(
                float(scores.get("person_max", 0.0)),
                float(scores.get("person_box_max", 0.0)),
                float(scores.get("fire_max", 0.0)),
                float(scores.get("smoke_max", 0.0))))
            if "color" in scores:
                parts.append("暖色 {:.1%} 亮核 {:.1%} 亮度跨度 {:.0f}".format(*scores["color"]))
        except (TypeError, ValueError):
            pass
        return " · ".join(parts)

    def _card_grants(self):
        if not self.access:
            return ("授权　拍照" + ("开" if self.photos else "关")
                    + " · 视频" + ("开" if self.video else "关"))
        p = self.access.policy
        names = {"回图": "拍照", "连线": "视频", "喊话": "喊话",
                 "现场回话": "现场回话"}
        on, paused = [], []
        for name in FEATURES:
            if name in p.allowed:
                (paused if name in p.paused else on).append(names.get(name, name))
        if p.standby:
            (paused if p.standby_paused else on).append("待机")
        if p.web:
            (paused if p.web_paused else on).append("网页")
        rows = []
        if on:
            rows.append("授权　" + "·".join(on[:4]))
            for index in range(4, len(on), 4):
                rows.append("可用　" + "·".join(on[index:index + 4]))
        else:
            rows.append("授权　无")
        if paused:
            for index in range(0, len(paused), 4):
                rows.append("暂停　" + "·".join(paused[index:index + 4]))
        return "\n".join(rows)

    def _card_auto_summary(self):
        p = self.auto_policy
        rows = (
            ("抓拍", p.capture_enabled, p.capture),
            ("飞书图", p.feishu_enabled, p.feishu),
            ("MAP", p.map_enabled, p.map),
            ("复拍", p.recapture_enabled, p.recapture),
            ("复拍MAP", p.recapture_map_enabled, p.recapture_map),
            ("补采", p.safe_recapture_enabled, p.safe_recapture),
            ("语音", p.voice_enabled, p.voice),
            ("留证", p.record_enabled, p.record),
            ("留图", p.retain_images_enabled, p.retain_images),
        )
        on = [name for name, enabled, _ in rows if enabled]
        paused = [name for name, enabled, granted in rows if granted and not enabled]
        if not on:
            result = "自动值守　" + ("已暂停" if paused else "关")
        elif len(on) <= 3:
            result = "自动值守　开 · " + "·".join(on)
        else:
            result = "自动值守　开\n" + "\n".join(
                "启用　" + "·".join(on[index:index + 3])
                for index in range(0, len(on), 3))
        if paused:
            result += "\n" + "\n".join(
                "暂停　" + "·".join(paused[index:index + 3])
                for index in range(0, len(paused), 3))
        return result

    def _quick_view_kind(self):
        if self.live is not None and not self._live_ended(self.live):
            return "end"
        if self._web_view_running():
            return "end"
        if self._web_allowed() and getattr(self.web, "url", None):
            return "link"
        if (self.signer and self.access and not self.access.error
                and self.access.policy.web_enabled
                and Path(__file__).with_name("lan_demo.html").is_file()
                and self._video_allowed()):
            return "web"
        if self._video_allowed():
            return "android"
        return ""

    def _auto_policy_changed(self, old):
        if self._auto_job is not None:
            job = self._auto_job
            allowed = (self.auto_policy.safe_recapture_enabled
                       if job.get("safe_recapture")
                       else self.auto_policy.recapture_map_enabled
                       if job.get("recapture")
                       else self.auto_policy.map_enabled)
            if not allowed:
                self._cancel_auto_job()
                if self.watch is not None and not self.private and not self.fault:
                    self._resume_auto_camera()

    def _cancel_auto_job(self):
        job = self._auto_job
        if job is not None:
            job["cancelled"] = True
            event = self.auto_events.get(job.get("event"))
            if event is not None:
                event.analysis_pending = False
        self._auto_job = None
        self._auto_paused = False

    # ----- automatic inspection: events, notices, voice ----------------------

    def _auto_people_state(self, sample, boxes):
        watch = self.watch
        frame = getattr(sample, "frame", None)
        gates = getattr(watch, "gates", None) or {}
        cover = gates.get("cover")
        return {
            "clear": bool(getattr(sample, "clear", False)),
            "available": bool(getattr(sample, "people_available", True)),
            "person_candidate": bool(getattr(sample, "person_candidate", False)),
            "boxes": tuple(boxes or ()),
            "stable": getattr(getattr(watch, "people", None), "stable", 0) or 0,
            "obstructed": bool("遮挡" in getattr(watch, "status", "")
                               or (cover is not None and getattr(cover, "active", False))),
            "frame_source": getattr(frame, "source_id", None),
            "frame_ok": getattr(frame, "source_id", None) == self.source,
        }

    def _auto_map_key_available(self):
        if self.auto_model is None:
            return False
        checker = getattr(self.auto_model, "check", None)
        if callable(checker):
            try:
                left = checker()
            except Exception:
                return False
            return left is None or (isinstance(left, int) and left > 0)
        return callable(getattr(self.auto_model, "inspect_anomaly", None))

    def _auto_wall_ms(self):
        try:
            value = self.wall_clock()
            return int(value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0)
        except Exception:
            return 0

    def _recapture_to_feishu(self):
        # A manual photo grant alone must never enable unattended delivery.
        return bool(self.auto_policy.recapture_enabled and self.auto_policy.feishu_enabled
                    and self.access and not self.access.error and self.access.policy.enabled("回图"))

    def _auto_event_permitted(self, event_id, channel):
        event = self.auto_events.get(event_id)
        if (event is None or self.private or self.fault or self.watch is None
                or event.round_id != self.auto_events.round_id
                or event.grant_version != self.policy_version):
            return False
        if not self._web_online():
            return False
        if channel in ("feishu_text", "feishu_card"):
            return True
        people = self._auto_people or {
            "clear": False, "available": False, "person_candidate": True,
            "boxes": (), "stable": 1, "obstructed": True,
        }
        people_ok = bool(people.get("clear") and people.get("available")
                         and not people.get("person_candidate") and not people.get("boxes")
                         and not people.get("stable") and not people.get("obstructed"))
        if channel == "recapture":
            return bool(
                people_ok and self._recapture_to_feishu()
                and event.recapture.status in ("waiting", "requested", "observed"))
        if channel == "recapture_map":
            return bool(
                people_ok and self.auto_policy.recapture_map_enabled
                and event.recapture.status in ("waiting", "requested", "observed"))
        if channel == "safe_recapture":
            return bool(
                people_ok and self.auto_policy.safe_recapture_enabled
                and event.state == "active" and event.photo is None
                and not event.safe_recapture_used and self._web_online())
        key = {"feishu_photo": "feishu", "map_analysis": "map",
               "voice": "voice"}.get(channel)
        if key is None:
            return False
        decisions = self.auto_events.channels(
            event, policy=self.auto_policy, access_policy=self.access,
            armed=self.watch is not None, online=True,
            map_key_available=self._auto_map_key_available(),
            now_ms=self._auto_wall_ms(), people_state=people,
            other_task=False,
        )
        return bool(decisions.get(key, (False, ""))[0])

    @staticmethod
    def _card_plain(payload):
        parts = []
        if isinstance(payload, dict):
            title = payload.get("header", {}).get("title", {}).get("content")
            if isinstance(title, str):
                parts.append(title)
        for element in payload.get("elements", []) if isinstance(payload, dict) else []:
            text = element.get("text") if isinstance(element, dict) else None
            if isinstance(text, dict) and isinstance(text.get("content"), str):
                parts.append(text["content"])
        return "\n".join(parts)

    @staticmethod
    def _auto_job_channel(job):
        if job.get("recapture"):
            return "recapture_map"
        if job.get("safe_recapture"):
            return "safe_recapture"
        return "map_analysis"

    def _send_auto_notice(self, notice):
        if not isinstance(notice, AutoNotice):
            return False
        try:
            notice.options["_events"] = self.auto_events
            notice.options["_archive_sync"] = (
                lambda eid=notice.event_id: self._archive_sync_event(eid))
        except Exception:
            pass
        if self.notice is not None:
            try:
                result = self.notice(notice)
            except Exception:
                result = False
            if result is False and not notice.options.get("update"):
                channel = notice.options.get("channel")
                attempt = notice.options.get("attempt")
                if channel:
                    try:
                        self.auto_events.mark_delivery(
                            notice.event_id, channel, "skipped", "offline",
                            attempt=attempt, round_id=notice.options.get("round_id"))
                    except Exception:
                        pass
                    self._archive_sync_event(notice.event_id)
            return result is not False
        if notice.kind == "text":
            self.send(str(notice.payload))
            return True
        if notice.kind == "card":
            text = self._card_plain(notice.payload)
            if text:
                self.send(text)
            return bool(text)
        options = notice.options if isinstance(notice.options, dict) else {}
        channel = options.get("channel")
        if notice.kind == "photo" and channel:
            try:
                self.auto_events.mark_delivery(
                    notice.event_id, channel, "skipped", "no_delivery",
                    attempt=options.get("attempt"), round_id=options.get("round_id"))
            except Exception:
                pass
            self._archive_sync_event(notice.event_id)
        return False

    def _queue_auto_update(self, event_id):
        self._archive_sync_event(event_id)
        event = self.auto_events.get(event_id)
        code = self._auto_codes.get(event_id)
        if event is None or not code:
            return None
        notice = self.auto_events.notice_status_card(
            event_id, code, permitted=lambda: self._auto_event_permitted(event_id, "feishu_card"),
            extra="")
        if notice is not None:
            self._send_auto_notice(notice)
        return notice

    def _auto_voice_offer(self, event_id, kind):
        if (self.announcer is None or not self.auto_policy.voice_enabled
                or not self._web_online() or self._cleanup_in_progress()
                or self._official_voice_busy() or self._official_requested):
            return False
        if not self._stop_wake_for_input():
            return False
        try:
            return bool(self.announcer.announce(event_id, kind))
        except Exception:
            return False

    def _sync_auto_voice(self):
        if self.announcer is None:
            return
        try:
            state = self.announcer.state
        except Exception:
            return
        last = state.get("last") if isinstance(state, dict) else None
        if not isinstance(last, dict):
            return
        event_id = last.get("event_id")
        event = self.auto_events.get(event_id) if isinstance(event_id, str) else None
        if event is None:
            return
        delivery = event.deliveries.get("voice")
        if delivery is None or delivery.status != "pending":
            return
        result = last.get("result")
        reason = last.get("reason")
        try:
            if result == "played":
                self.auto_events.mark_delivery(event.id, "voice", "accepted", "played_unverified",
                                               round_id=event.round_id)
            elif result in ("failed", "missing_asset"):
                self.auto_events.mark_delivery(event.id, "voice", "failed", reason or result,
                                               round_id=event.round_id)
            else:
                self.auto_events.mark_delivery(event.id, "voice", "skipped", result or "skipped",
                                               round_id=event.round_id)
        except Exception:
            pass
        self._archive_sync_event(event.id)

    def _step_voice_repeats(self, now):
        if not self._voice_repeats:
            return
        if (self.private or self.fault or self.watch is None
                or not self.auto_policy.voice_enabled):
            self._voice_repeats.clear()
            return
        gates = getattr(self.watch, "gates", None) or {}
        for key, item in list(self._voice_repeats.items()):
            kind = item["kind"]
            base = item["base"]
            if kind == "fire":
                event = self.auto_events.get(base)
                if (event is None or event.state != "active"
                        or event.cancelled_at is not None
                        or event.handled_at is not None
                        or event.conclusion in ("已核实", "误报")
                        or event.broadcast_stopped_at is not None):
                    self._voice_repeats.pop(key, None)
                    continue
            else:
                gate = gates.get("smoke")
                if not (gate is not None and getattr(gate, "active", False)):
                    self._voice_repeats.pop(key, None)
                    continue
            if now < item["next_ms"]:
                continue
            if self._auto_voice_offer(f"{base}#r{item['seq']}", kind):
                item["seq"] += 1
            item["remaining"] -= 1
            item["next_ms"] = now + VOICE_REPEAT_INTERVAL_MS
            if item["remaining"] <= 0:
                self._voice_repeats.pop(key, None)

    def _open_auto_fire(self, sample, now, boxes, *, trigger_hint=""):
        if not self.auto_policy.capture_enabled:
            return None
        people = self._auto_people_state(sample, boxes)
        self._auto_people = people
        frame = getattr(sample, "frame", None)
        observed = getattr(frame, "observed_at_ms", None)
        observed = observed if type(observed) is int else None
        event = None
        round_id = self.auto_events.round_id
        event, reason = self.auto_events.open_event(
            "fire", sample, observed_ms=observed,
            people_clear=people["clear"], people_available=people["available"],
            person_candidate=people["person_candidate"], source_ok=people["frame_ok"],
            grant_version=self.policy_version, round_id=round_id,
            stable_people=people["stable"],
        )
        if event is None and reason != "duplicate_active":
            event, opened = self.auto_events.open_text_event(
                "fire", sample, observed_ms=observed, reason=reason,
                grant_version=self.policy_version, round_id=round_id,
            )
            if opened != "ok":
                event = None
        if event is None:
            return None
        now_ms = self._auto_wall_ms()
        decisions = self.auto_events.channels(
            event, policy=self.auto_policy, access_policy=self.access,
            armed=self.watch is not None, online=self._web_online(),
            map_key_available=self._auto_map_key_available(), now_ms=now_ms,
            people_state=people,
            other_task=bool(self.live is not None or self._web_view
                            or self.request is not None
                            or (self.inspection is not None and self.inspection.busy())),
        )
        event.analysis_pending = bool(decisions["map"][0])
        event.trigger_hint = trigger_hint
        if self.auto_policy.feishu or self.auto_policy.map or self.auto_policy.recapture_map:
            code = f"{secrets.randbelow(1000000):06d}"
            notice = self.auto_events.notice_card(
                event.id, code, permitted=lambda eid=event.id: self._auto_event_permitted(eid, "feishu_card"))
            if notice is not None and self._send_auto_notice(notice):
                for old_id in tuple(self._auto_codes):
                    if self.auto_events.get(old_id) is None:
                        self._auto_codes.pop(old_id, None)
                self._auto_codes[event.id] = code
        # Feishu photo: same event ID, same trigger JPEG, independently tracked.
        allowed, reason = decisions["feishu"]
        if allowed:
            photo = self.auto_events.notice_photo(
                event.id, now_ms,
                permitted=lambda eid=event.id: self._auto_event_permitted(eid, "feishu_photo"))
            if photo is not None:
                self._send_auto_notice(photo)
            else:
                self.auto_events.mark_delivery(event.id, "feishu_photo", "skipped",
                                               "not_claimed", round_id=event.round_id)
        else:
            self.auto_events.mark_delivery(event.id, "feishu_photo", "skipped",
                                           reason or "denied", round_id=event.round_id)
        # MAP: claim the same frame, then release camera off the main loop.
        allowed, reason = decisions["map"]
        if allowed:
            analysis = self.auto_events.notice_analysis(
                event.id, now_ms,
                permitted=lambda eid=event.id: self._auto_event_permitted(eid, "map_analysis"))
            if analysis is not None and not self._start_auto_job(
                    event, analysis.payload, analysis.options.get("attempt"), recapture=False):
                self.auto_events.mark_delivery(event.id, "map_analysis", "skipped",
                                               "not_started", round_id=event.round_id)
                self._set_auto_block("not_permitted")
            elif analysis is None:
                self.auto_events.mark_delivery(event.id, "map_analysis", "skipped",
                                               "not_claimed", round_id=event.round_id)
                self._set_auto_block(event.capture_reason or "not_permitted")
            else:
                self._auto_block_reason = ""
        else:
            self.auto_events.mark_delivery(event.id, "map_analysis", "skipped",
                                           reason or "denied", round_id=event.round_id)
            self._set_auto_block(event.capture_reason or reason or "not_permitted")
        # Local fixed voice warning; when visual analysis is starting, speak
        # after its result (or failure/timeout) instead of interrupting it.
        voice_allowed, voice_reason = decisions["voice"]
        job = self._auto_job
        if job is not None and job.get("event") == event.id:
            job["voice_deferred"] = True
            job["voice_allowed"] = voice_allowed
            job["voice_reason"] = voice_reason
        else:
            self._auto_fire_voice(event, voice_allowed, voice_reason)
        if event.analysis_pending and not (job is not None and job.get("event") == event.id):
            event.analysis_pending = False
            self._queue_auto_update(event.id)
        self._push_web_state(force=True)
        self._archive_sync_event(event.id)
        return event

    def _auto_fire_voice(self, event, allowed=True, reason=""):
        if event is None:
            return
        delivery = event.deliveries.get("voice")
        if delivery is not None and delivery.attempts > 0:
            return
        now_ms = self._auto_wall_ms()
        if allowed:
            if self._auto_voice_offer(event.id, "fire"):
                self.auto_events.mark_delivery(event.id, "voice", "pending",
                                               round_id=event.round_id, at=now_ms)
                self._voice_repeats[event.id] = {
                    "kind": "fire", "base": event.id, "seq": 1,
                    "remaining": VOICE_REPEAT_COUNT,
                    "next_ms": now_ms + VOICE_REPEAT_INTERVAL_MS,
                }
            else:
                self.auto_events.mark_delivery(event.id, "voice", "skipped",
                                               "muted_busy_or_failed", round_id=event.round_id)
        else:
            self.auto_events.mark_delivery(event.id, "voice", "skipped", reason or "denied",
                                           round_id=event.round_id)
        self._sync_auto_voice()
        self._archive_sync_event(event.id)

    def _archive_observe(self, sample, now, boxes, auto_event=None):
        if self.archive is None:
            return
        try:
            if self.watch is None:
                self.archive.end_round(now, reason="no_watch")
                return
            allow_record = bool(self.auto_policy.record_enabled)
            allow_images = bool(allow_record and self.auto_policy.retain_images_enabled
                                and not self.private and not self.fault)
            if not allow_record or self.private or self.fault:
                self.archive.end_round(now, reason="record_disabled" if not allow_record else "privacy_or_fault")
                return
            people = self._auto_people_state(sample, boxes)
            scores = getattr(self.detectors, "last", None) if self.detectors is not None else {}
            gates = getattr(self.watch, "gates", None) or {}
            hazards_available = bool(getattr(sample, "hazards_available", True))
            detector_status = {
                "people_available": bool(getattr(sample, "people_available", True)),
                "hazards_available": hazards_available,
                "errors": tuple(getattr(self.detectors, "errors", ())) if self.detectors is not None else (),
            }
            changes = self.archive.observe(
                sample, now_ms=now, round_id=self.auto_events.round_id, source=self.source,
                grant_version=self.policy_version,
                calibrated=getattr(self.watch, "reference", None) is not None,
                allow_record=True, allow_images=allow_images,
                people=people, scores=scores if isinstance(scores, dict) else {},
                fire_active=bool(getattr(gates.get("fire"), "active", False)),
                smoke_active=bool(getattr(gates.get("smoke"), "active", False)),
                hazards_available=hazards_available, detector_status=detector_status,
                event_id=(auto_event.id if auto_event is not None else None),
            )
            for change in changes or ():
                event_id = change.get("event_id") if isinstance(change, dict) else None
                if event_id and change.get("state") in ("recovered", "ended"):
                    self._queue_auto_update(event_id)
        except Exception:
            try:
                self.archive.last_error = "observe_error"
            except Exception:
                pass

    def _archive_sync_event(self, event_id):
        if self.archive is None or not isinstance(event_id, str):
            return
        event = self.auto_events.get(event_id)
        if event is None:
            return
        now_ms = self._auto_wall_ms()
        try:
            for channel in _ARCHIVE_CHANNELS:
                state = event.deliveries.get(channel)
                if state is None:
                    continue
                status, detail = _archive_delivery(channel, state)
                at_ms = (getattr(state, "updated_at", None)
                         or getattr(state, "attempted_at", None) or now_ms)
                self.archive.note_delivery(
                    event_id=event.id, channel=channel, status=status,
                    detail=detail, at_ms=at_ms)
        except Exception:
            pass

    def _archive_note_human(self, event_id, command, actor, now_ms):
        if self.archive is None:
            return
        try:
            ref = ""
            if isinstance(actor, str) and actor:
                ref = sha256(actor.encode("utf-8")).hexdigest()[:12]
            self.archive.note_human(event_id=event_id, action=command,
                                    actor_ref=ref, at_ms=int(now_ms))
        except Exception:
            pass

    def _archive_sync_all(self):
        if self.archive is None:
            return
        try:
            for summary in self.auto_events.snapshot():
                self._archive_sync_event(summary.get("id"))
        except Exception:
            pass

    def _archive_summary_line(self):
        if self.archive is None:
            return ""
        try:
            line = self.archive.latest_line()
        except Exception:
            return ""
        if not line:
            return ""
        if "暂无记录" in line and not self.auto_policy.record_enabled:
            return ""
        return line

    def _show_history(self, text):
        if self.archive is None:
            self.send("本地留证未启用。")
            return
        patch = bool(getattr(self, "_card_origin", False))
        arg = ""
        for prefix in ("留证详情", "查看留证", "本地留证", "事件留证", "事件历史", "留证"):
            if text.startswith(prefix) and text != prefix:
                arg = text[len(prefix):].strip()
                break
        if not arg:
            self._history_list_card(patch=patch)
            return
        record = None
        if arg.isdigit():
            index = int(arg)
            records = self.archive.recent_records(10)
            if 1 <= index <= len(records):
                record = records[index - 1]
        else:
            record = self.archive.find_record(arg)
        if record is None:
            self._history_list_card(patch=patch, notice="未找到该留证记录或已清空。\n")
            return
        self._history_detail_card(record.get("id", ""), patch=patch)

    def _history_list_card(self, *, patch=False, notice=""):
        if self.archive is None or not getattr(self.archive, "available", False):
            self.send("本地留证未启用。")
            return
        total, rows = self.archive.history_items(limit=5)
        summary = notice + ("本地留证：暂无记录。" if not rows
                            else f"本地留证 · 共 {total} 条\n点下方条目查看详情。")
        buttons = []
        for record, line in rows:
            rid = record.get("id")
            if isinstance(rid, str) and rid:
                buttons.append((line, "查看", rid))
        buttons.append(("返回状态", "返回状态", ""))
        allowed = tuple(record.get("id") for record, _ in rows
                        if isinstance(record.get("id"), str))
        self._send_history_card(HistoryCard(summary, tuple(buttons), allowed, patch=patch))

    def _history_detail_card(self, record_id, *, patch=False, notice=""):
        if self.archive is None or not getattr(self.archive, "available", False):
            self.send("本地留证未启用。")
            return
        record = self.archive.find_record(record_id) if isinstance(record_id, str) else None
        if record is None:
            self._history_list_card(patch=patch, notice=notice or "未找到该留证记录或已清空。\n")
            return
        records = self.archive.recent_records(10)
        ids = [item.get("id") for item in records if isinstance(item.get("id"), str)]
        if record_id not in ids:
            ids.insert(0, record_id)
        index = ids.index(record_id)
        buttons = []
        if index > 0:
            buttons.append(("上一条", "上一条", ids[index - 1]))
        if index + 1 < len(ids):
            buttons.append(("下一条", "下一条", ids[index + 1]))
        buttons.extend((("返回列表", "返回列表", ""), ("返回状态", "返回状态", "")))
        summary = notice + self.archive.record_detail_text(record_id)
        self._send_history_card(HistoryCard(summary, tuple(buttons), tuple(ids), patch=patch))

    def _send_history_card(self, card):
        if self.menu:
            self.menu(card)
        else:
            self.send(card.summary)

    def handle_history_command(self, command, record_id, now):
        if command == "返回状态":
            self.show_status(patch=True)
            return
        if command == "返回列表":
            self._history_list_card(patch=True)
            return
        if command in ("查看", "上一条", "下一条"):
            self._history_detail_card(record_id, patch=True)

    def _clear_history(self):
        try:
            self.assistant_events.clear()
            self._recent_signals = ()
            # Forget the projection without refreshing the age of camera data.
            if getattr(self, "_tool_snapshot", None):
                self._tool_snapshot = dict(self._tool_snapshot, recent_signals=())
        except Exception:
            self.send("清空本次事件记录失败，请稍后重试。")
            return
        if self.archive is None:
            self.send("已清空本次事件记录；本地留证未启用。")
            return
        try:
            removed = self.archive.clear_history()
        except Exception:
            self.send("本次事件记录已清空，但清空本地留证失败，请稍后重试。")
            return
        self.send(f"已清空本地留证和本次事件记录，删除 {int(removed or 0)} 条留证；"
                  "不改变留图或自动外发授权。")

    def _advance_auto_events(self, sample, now, boxes):
        watch = self.watch
        if watch is None:
            return
        self._auto_people = self._auto_people_state(sample, boxes)
        frame = getattr(sample, "frame", None)
        observed = getattr(frame, "observed_at_ms", None)
        if type(observed) is not int:
            return
        snapshots = self.auto_events.snapshot()
        if not snapshots:
            return
        gates = getattr(watch, "gates", None) or {}
        fire_gate = gates.get("fire")
        fire_active = bool(fire_gate and getattr(fire_gate, "active", False))
        hazards = set(getattr(sample, "hazards", ()) or ())
        hazards_available = bool(getattr(sample, "hazards_available", True))
        present_fire = hazards_available and "fire" in hazards
        # A freshly reopened watch has an inactive gate until it sees enough
        # frames. Fire still visible in the current frame must not be treated
        # as recovery (that created a new event/voice loop after every analysis).
        if (not fire_active and not present_fire and hazards_available
                and self._auto_people["frame_ok"] and not self._auto_people["obstructed"]):
            for event in self.auto_events.active("fire"):
                if self.auto_events.recover(event.id, observed, round_id=self.auto_events.round_id):
                    self._queue_auto_update(event.id)
        cover_gate = gates.get("cover")
        cover_active = bool(cover_gate and getattr(cover_gate, "active", False))
        smoke_gate = gates.get("smoke")
        smoke_active = bool(smoke_gate and getattr(smoke_gate, "active", False))
        people = self._auto_people
        people_ok = bool(people["clear"] and people["available"]
                         and not people["person_candidate"] and not people["boxes"]
                         and not people["stable"] and not people["obstructed"])
        # Authorized safety-gated recapture: an active text-only fire event
        # (e.g. trigger frame had a low-confidence person candidate) may use
        # one fresh safe frame while fire persists.  Never replace or relax
        # people/occlusion gates; the original event and reason stay intact.
        if (fire_active and present_fire and self.auto_policy.safe_recapture_enabled
                and not self.private and not self.fault
                and self.watch is not None and self._web_online()
                and self._auto_map_key_available()):
            for event in self.auto_events.active("fire"):
                if event.photo is not None or event.safe_recapture_used:
                    continue
                if event.deliveries["safe_recapture"].attempts > 0:
                    continue
                if not people_ok:
                    continue
                if self._auto_job is not None:
                    continue
                other_task = bool(self.live is not None or self._web_view
                                  or self.request is not None
                                  or (self.inspection is not None and self.inspection.busy()))
                if other_task:
                    continue
                token, reason = self.auto_events.request_safe_recapture(
                    event.id, self._auto_wall_ms(), reason=event.capture_reason,
                    round_id=self.auto_events.round_id,
                    permitted=lambda eid=event.id: self._auto_event_permitted(eid, "safe_recapture"))
                if token is None:
                    continue
                notice = self.auto_events.notice_safe_recapture(
                    event.id, self._auto_wall_ms(), sample,
                    permitted=lambda eid=event.id: self._auto_event_permitted(eid, "safe_recapture"),
                    round_id=self.auto_events.round_id)
                if notice is not None and not self._start_auto_job(
                        event, notice.payload, notice.options.get("attempt"),
                        recapture=False, safe_recapture=True):
                    self.auto_events.mark_delivery(event.id, "safe_recapture", "skipped",
                                                   "not_started", round_id=event.round_id)
                self._queue_auto_update(event.id)
                break
        for summary in snapshots:
            event = self.auto_events.get(summary["id"])
            if event is None or event.state != "recovered":
                continue
            state = event.recapture.status
            if state not in ("waiting", "requested"):
                continue
            if (fire_active or present_fire or smoke_active or "smoke" in hazards
                    or not hazards_available or cover_active or not people_ok):
                reason = ("hazards_unavailable" if not hazards_available
                          else "recurrence" if fire_active or present_fire
                          else "smoke" if smoke_active or "smoke" in hazards
                          else "occluded" if cover_active else "people_present")
                self.auto_events.cancel_recapture(event.id, reason=reason,
                                                  now_ms=self._auto_wall_ms(),
                                                  round_id=self.auto_events.round_id)
                self._queue_auto_update(event.id)
                continue
            if state == "waiting":
                if not self.auto_policy.recapture_enabled:
                    continue
                token, reason = self.auto_events.request_recapture(
                    event.id, self._auto_wall_ms(), manual=False,
                    round_id=self.auto_events.round_id,
                    permitted=lambda eid=event.id: self._auto_recapture_permitted(eid),
                )
                if token is None:
                    if reason == "recapture_wait":
                        continue
                    if reason == "not_permitted":
                        self.auto_events.mark_delivery(event.id, "recapture", "skipped",
                                                       "not_permitted", round_id=event.round_id)
                    continue
                self._queue_auto_update(event.id)
                continue
            # requested: any new valid frame after the request can become evidence.
            if event.recapture.manual or observed >= (event.recovered_at or 0):
                if event.handled_at is not None and observed <= event.handled_at:
                    # Registered handling happened after the task was requested:
                    # wait for a frame captured after that time instead of cancelling.
                    continue
                token = event.recapture.token
                ok, reason = self.auto_events.complete_recapture(
                    event.id, sample, observed_ms=observed,
                    people_clear=people["clear"], people_available=people["available"],
                    person_candidate=people["person_candidate"], source_ok=people["frame_ok"],
                    round_id=self.auto_events.round_id, token=token,
                    stable_people=people["stable"],
                )
                if ok:
                    self._on_auto_recaptured(event.id, sample, now)
                elif reason not in ("recapture_not_requested", "stale_token"):
                    self._queue_auto_update(event.id)

    def _auto_recapture_permitted(self, event_id):
        event = self.auto_events.get(event_id)
        if (event is None or not self.auto_policy.recapture_enabled
                or self.watch is None or self.private or self.fault
                or event.grant_version != self.policy_version or not self._web_online()):
            return False
        people = self._auto_people or {
            "clear": False, "available": False, "person_candidate": True,
            "boxes": (), "stable": 1, "obstructed": True,
        }
        people_ok = bool(people.get("clear") and people.get("available")
                         and not people.get("person_candidate") and not people.get("boxes")
                         and not people.get("stable") and not people.get("obstructed"))
        if not people_ok:
            return False
        photo_grant = self._recapture_to_feishu()
        map_grant = bool(self.auto_policy.recapture_map_enabled
                         and self._auto_map_key_available())
        return photo_grant or map_grant

    def _auto_remote(self, text):
        if not self.access:
            return
        try:
            if text in ("暂停自动外发", "恢复自动外发"):
                policy = self.auto_policy.remote_outgoing(text.startswith("暂停"))
                self.save_auto_policy(policy)
                if text.startswith("暂停"):
                    self.auto_events.clear_pending("outgoing_paused")
                    self._archive_sync_all()
                    if self._auto_job is not None:
                        self._cancel_auto_job()
                        if self.watch is not None and not self.fault:
                            self._resume_auto_camera()
                self.send(
                    ("已暂停自动外发，未发图片已清除；已送往平台的内容无法撤回。"
                     if text.startswith("暂停") else
                     "已恢复已有的自动外发许可；不会补发暂停期间的旧图。")
                    + "\n" + self.auto_summary())
                return
            if text in ("停止播报", "恢复播报"):
                policy = self.auto_policy.remote_voice(text.startswith("停止"))
                self.save_auto_policy(policy)
                self.send("已停止自动播报；事件状态不变，仍可接收文字提醒。"
                          if text.startswith("停止") else
                          "已恢复已有许可内的自动播报；不会补播停止期间的事件。")
        except PermissionError:
            self.send("当前没有可调整的现场自动许可。请在设备「自动设置」确认本轮授权。")

    def local_toggle_auto_voice(self):
        if not self.auto_policy.voice:
            if self.menu:
                self.show_status()
            return
        pause = not self.auto_policy.voice_paused
        try:
            self.save_auto_policy(self.auto_policy.remote_voice(pause))
        except PermissionError:
            return
        if self.menu:
            self.show_status("已立即静音自动播报。\n" if pause else "已恢复自动播报。\n")

    def handle_event_command(self, command, event_id, actor, now):
        result = self.auto_events.handle_event(
            event_id, command, actor, int(now),
            expected_actor_open_id=actor, round_id=self.auto_events.round_id)
        if result.ok and command in ("我来处理", "申请复查", "停止播报", "已核实", "误报"):
            self._archive_note_human(event_id, command, actor, int(now))
        if result.action == "mute" and self.announcer is not None:
            try:
                self.announcer.stop("event_stopped")
                self._wait_announcer()
            except Exception:
                pass
        elif result.action == "recapture":
            event = self.auto_events.get(event_id)
            if event is not None:
                token, reason = self.auto_events.request_recapture(
                    event.id, self._auto_wall_ms(), manual=True,
                    round_id=self.auto_events.round_id,
                    permitted=lambda eid=event.id: self._auto_recapture_permitted(eid),
                )
                if token is None:
                    result = result._replace(
                        text=result.text + "\n当前未允许自动复拍、画面条件不足或已有复查任务，未创建新任务。")
        self._queue_auto_update(event_id)
        self._archive_sync_event(event_id)
        if result.text:
            self.send(result.text)
        return result

    def save_policy(self, policy):
        if self.inspection:
            self.inspection.cancel()
        auto_interrupted = self._auto_job is not None
        if auto_interrupted:
            job = self._auto_job
            self._mark_auto_delivery_skipped(job, "authorization_changed")
            self._cancel_auto_job()
        if self.auto_policy.any_granted:
            try:
                self.auto_events.clear_pending("authorization_changed")
            except Exception:
                pass
        self.epoch += 1
        self.policy_version += 1
        self.request = self.request_id = None
        if policy.privacy:
            # Latch privacy before any blocking teardown and publish the
            # fail-closed tool view before stopping the voice process.
            self._private_latch = True
            self._publish_tool_snapshot(force_privacy=True)
        self._request_official_stop("authorization")
        if policy.privacy:
            # Make the official tool view fail closed before close() may wait
            # for an external process or bridge shutdown.
            self._publish_tool_snapshot(force_privacy=True)
            self.close(web_reason="privacy")
        if not self.access.save(policy):
            self.close()
            self.apply_grants()
            self.problem = self.access.error
            self._sync_web()
            return
        self._private_latch = False
        self.apply_grants()
        self.problem = self.access.error
        if policy.privacy:
            self.recent = ""
            self._sync_web()
            return
        if self.live is not None and not self._live_ended(self.live):
            purpose = self._live_purpose(self.live)
            if isinstance(self.live, LanDemo):
                self.disconnect_view()
            elif purpose == "video":
                if not self._video_allowed():
                    self.disconnect_view()
                else:
                    want = "V" + ("P" if self._effective("喊话") else "") + ("S" if self._effective("现场回话") else "")
                    flags = getattr(self.live, "flags", None)
                    if isinstance(flags, str) and flags != want:
                        updater = getattr(self.live, "update_flags", None)
                        if callable(updater):
                            updater(want)
                        else:
                            self.disconnect_view()
            elif not self._voice_allowed("喊话") or (purpose == "talk" and not self._voice_allowed("现场回话")):
                self.disconnect_view()
        if self._web_view and not self._web_video_allowed():
            self._end_web_view("revoked", from_server=True)
        self._sync_web()
        if auto_interrupted and self.watch is not None and self.owner is None \
                and not self.private and not self.fault:
            self._resume_auto_camera()

    def _video_active(self):
        return (self.live is not None and self._live_purpose(self.live) == "video"
                and self._live_claimed(self.live))

    # ----- operator-started recording ---------------------------------------

    def _recording_allowed(self, live=None):
        live = self.live if live is None else live
        if self.recording is None or not self.recording_chat:
            return False
        if (self.private or self.fault or self._official_voice_busy()
                or self._official_requested or self._cleanup_in_progress()
                or not self._web_online()
                or self.watch is not None or self.request is not None
                or self._web_view or self._auto_job is not None
                or (self.inspection is not None and self.inspection.busy())
                or not isinstance(live, LanDemo) or self.live is not live
                or not live.active() or not self._live_claimed(live)):
            return False
        if not self.access or self.access.error or not self.access.policy.web_enabled:
            return False
        return all(self._effective(name) for name in ("回图", "连线", "现场回话"))

    def _recording_reason(self, live=None):
        if self.recording is None:
            return "此版本未启用带声录像。"
        if self.private:
            return "隐私模式已禁止录像。"
        if self.fault:
            return "设备异常，暂不能录像。"
        if not self._web_online():
            return "飞书连接中断，暂不能录像。"
        if self.watch is not None:
            return "请先撤防，再开始带声录像。"
        if self.request is not None or self._web_view or self._auto_job is not None:
            return "已有取景或分析任务，请稍后再录像。"
        if not isinstance(live if live is not None else self.live, LanDemo):
            return "请先进入飞书内「看现场」页面。"
        if not self.access or self.access.error or not self.access.policy.web_enabled:
            return "网页入口未授权或已暂停。"
        if not all(self._effective(name) for name in ("回图", "连线", "现场回话")):
            return "需在权限设置允许回图、连线、现场回话。"
        if not (live if live is not None else self.live).active():
            return "现场页面已断开。"
        return ""

    def _recording_status(self, now, live=None, *, message=""):
        view = (self.recording.view() if self.recording is not None
                else {"state": "idle", "code": "unavailable", "warning": "",
                      "duration_ms": 0})
        state = view.get("state", "idle")
        code = view.get("code", state)
        warning = view.get("warning", "")
        if state in ("complete", "failed", "cancelled", "unknown") \
                and warning == "cleanup_failed" and self.recording is not None:
            self.recording.cleanup_pending()
            view = self.recording.view()
            state, code, warning = view.get("state", state), view.get("code", code), view.get("warning", "")
        active = bool(state in ("recording", "ready", "uploading")
                      or (self._recording_worker is not None
                          and self._recording_worker.is_alive()))
        remaining = 0
        if state == "recording" and type(self._recording_deadline) is int:
            remaining = max(0, min(60000, self._recording_deadline - int(now)))
        allowed = self._recording_allowed(live)
        available = bool(allowed and not active and state != "release_required"
                         and warning != "cleanup_failed")
        if not message:
            if warning == "cleanup_failed":
                message = "临时文件清理失败，当前不能开始新录像。"
            elif state == "release_required":
                message = "录像设备尚未释放，请结束查看并检查设备。"
            elif allowed and not active:
                message = ""
            else:
                message = self._recording_reason(live)
        return {
            "available": available,
            "active": active,
            "state": state,
            "code": code,
            "warning": warning,
            "durationMs": view.get("duration_ms", 0) if type(view.get("duration_ms", 0)) is int else 0,
            "remainingMs": remaining,
            "message": message,
        }

    def _sync_recording_status(self, live=None, now=None):
        live = self.live if live is None else live
        if not isinstance(live, LanDemo):
            return
        now = int(time.monotonic_ns() // 1_000_000) if now is None else int(now)
        try:
            live.set_recording(self._recording_status(now, live))
        except Exception:
            pass

    def _recording_permitted(self, live, grant):
        return bool(grant == self.policy_version and self._recording_allowed(live))

    def _recording_resources_active(self):
        if self.recording is None:
            return False
        state = self.recording.view().get("state")
        return bool(state in ("recording", "ready", "uploading", "release_required")
                    or (self._recording_worker is not None
                        and self._recording_worker.is_alive()))

    def _start_recording(self, live, duration_ms, now):
        if self._recording_resources_active() or not self._recording_allowed(live):
            self._sync_recording_status(live, now)
            return False
        if not self._stop_wake_for_input():
            self._sync_recording_status(live, now)
            return False
        live.set_recording({
            "available": False, "active": True, "state": "starting",
            "code": "starting", "durationMs": duration_ms,
            "remainingMs": duration_ms, "message": "正在独占摄像头和麦克风。",
        })
        if self.announcer is not None:
            try:
                self.announcer.stop("recording")
                self._wait_announcer()
            except Exception:
                pass
        try:
            live.stop_audio()
        except Exception:
            pass
        if self.owner is not None and not self._close_camera():
            self._sync_recording_status(live, now)
            return False
        # LanDemo remains alive as the control channel, so the ordinary idle
        # release would keep the service lease. The recording backend owns
        # the same project busy marker for exactly this task.
        if self.lease_owner is not None and not self._release_lease_force():
            self._sync_recording_status(live, now)
            return False
        grant = self.policy_version
        result = self.recording.start(
            owner="bound-private-viewer", chat_id=self.recording_chat,
            duration_ms=duration_ms,
            permitted=lambda: self._recording_permitted(live, grant),
            now_ms=int(now))
        if result.ok:
            self._recording_live = live
            self._recording_ticket = result.ticket
            self._recording_deadline = int(now) + int(duration_ms)
            self._recording_worker = None
            self._recording_result = None
        self._sync_recording_status(live, now)
        return bool(result.ok)

    def _finish_recording(self, live, action, now, reason="authorization_changed"):
        worker = self._recording_worker
        if worker is not None and worker.is_alive():
            return
        ticket = self._recording_ticket
        if not isinstance(ticket, str):
            return
        controller = self.recording

        def run():
            result = None
            try:
                if action == "cancel":
                    result = controller.cancel(ticket, reason, now_ms=int(now))
                elif action == "stop":
                    result = controller.stop(ticket, now_ms=int(now))
                else:
                    result = controller.advance(int(now))
                if getattr(result, "state", None) == "ready":
                    result = controller.deliver(ticket)
            except Exception:
                try:
                    controller.close()
                except Exception:
                    pass
            self._recording_result = (live, result)

        thread = threading.Thread(target=run, name="edge-recording-finish", daemon=True)
        self._recording_worker = thread
        thread.start()

    def _drain_lan_recording(self, now):
        live = self.live
        if not isinstance(live, LanDemo):
            return
        self._sync_recording_status(live, now)
        request = live.take_recording_request()
        if not isinstance(request, dict):
            return
        action = request.get("action")
        if action == "start" and not self._recording_resources_active():
            duration = request.get("duration_ms")
            if duration in (15000, 30000, 60000):
                self._start_recording(live, duration, now)
        elif action in ("stop", "cancel") and self._recording_resources_active():
            worker = self._recording_worker
            if worker is None or not worker.is_alive():
                self._finish_recording(
                    live, action, now,
                    "cancelled" if action == "cancel" else "authorization_changed")

    def _step_recording(self, now):
        worker = self._recording_worker
        if worker is not None and not worker.is_alive():
            result_live = self._recording_live or self.live
            self._recording_worker = None
            self._recording_result = None
            self._recording_ticket = None
            self._recording_live = None
            self._recording_deadline = None
            self._sync_recording_status(result_live, now)
            return
        if worker is not None and worker.is_alive():
            self._sync_recording_status(self._recording_live or self.live, now)
            return
        if self.recording is None:
            return
        state = self.recording.view().get("state")
        live = self._recording_live or self.live
        if state == "recording":
            grant = self.policy_version
            permitted = self._recording_permitted(live, grant)
            if not permitted:
                self._finish_recording(live, "cancel", now)
            elif type(self._recording_deadline) is int and int(now) >= self._recording_deadline:
                self._finish_recording(live, "advance", self._recording_deadline)
        self._sync_recording_status(live, now)

    def local_privacy(self):
        if not self.access:
            return
        self.save_policy(replace(self.access.policy, privacy=not self.private))
        self.recent = ""

    def permissions(self):
        if not self.access or not self.menu:
            self.show_status()
            return
        policy = self.access.policy
        actions = []
        unified_audio = ("喊话" in policy.allowed and "现场回话" in policy.allowed)
        if not self.private:
            for name in policy.allowed:
                if unified_audio and name in ("喊话", "现场回话"):
                    continue
                actions.append(("暂停" if policy.enabled(name) else "恢复") + name)
            if unified_audio:
                paused = "喊话" in policy.paused or "现场回话" in policy.paused
                actions.append("恢复现场音频" if paused else "暂停现场音频")
                actions.append("关闭现场音频")
            else:
                actions.append("开启现场音频")
            if policy.standby:
                actions.append("暂停待机" if not policy.standby_paused else "恢复待机")
            if policy.web:
                actions.append("恢复网页" if policy.web_paused else "暂停网页")
            if self.auto_policy.outgoing_granted:
                paused = (self.auto_policy.feishu_paused or self.auto_policy.map_paused
                          or self.auto_policy.recapture_paused)
                actions.append("恢复自动外发" if paused else "暂停自动外发")
            if self.auto_policy.voice:
                actions.append("恢复播报" if self.auto_policy.voice_paused else "停止播报")
            if self.watch:
                actions.append("关闭值守")
        actions.append("状态")
        summary = self.status() + "\n" + self.grants()
        if not self.private:
            summary += "\n自动值守（长期有效） · " + self.auto_summary()
        if self.private:
            summary += "\n请在设备上解除隐私模式。"
        else:
            summary += "\n现场音频由已绑定的飞书操作者管理；关闭后同时停止两个方向。"
            summary += "\n其他首次授权仍在设备上设置，暂停和恢复会保存。"
            if not policy.standby:
                summary += "\n待机和等待校准期间使用，需在设备上允许「待机使用」。"
            if policy.legacy and "喊话" in policy.allowed:
                summary += "\n旧版喊话仅随视频使用。独立喊话需在设备上确认授权。"
            if not policy.web:
                summary += "\n网页入口未开启：需现场首次允许，并配置可信 HTTPS。"
            elif policy.web_paused:
                summary += "\n网页入口已暂停，请在「权限设置」恢复。"
        links = ()
        if self._web_allowed() and getattr(self.web, "url", None):
            links = (("打开网页", self.web.url),)
        self.menu(Menu(summary, tuple(actions), self.menu_epoch, "edge-v3", links=links,
                       patch=bool(getattr(self, "_card_origin", False))))

    def grants(self):
        if not self.access:
            return "回图" + ("开" if self.photos else "关") + " · 连线" + ("开" if self.video else "关")
        policy = self.access.policy

        def label(name):
            if name not in policy.allowed:
                return "未授权"
            if name in policy.paused:
                return "已暂停"
            if name == "喊话" and policy.legacy:
                return "仅随视频"
            return "可用" if self._effective(name) else "已授权"

        standby = ("待机已暂停" if policy.standby_paused else "待机可用") if policy.standby else "待机关闭"
        web = ("网页已暂停" if policy.web_paused else "网页可用") if policy.web else "网页关闭"
        return ("长期授权 · " + " · ".join(k + label(k) for k in FEATURES)
                + " · " + standby + " · " + web)

    # ----- menu and status ---------------------------------------------------

    @property
    def menu_epoch(self):
        return self.epoch + self.video_epoch + (self.inspection.revision if self.inspection else 0)

    def inspection_card(self, summary, actions, code="", deadline=0):
        self.menu(Menu(summary, actions, self.menu_epoch, "inspection-v1",
                       confirmation=code, deadline=deadline))

    def disconnect_view(self):
        pending_ok = self._request_pending_demo_stop()
        live, purpose, live_ok = self._request_live_close()
        cleanup_ok = bool(pending_ok and live_ok)
        if (self.watch is None and self.owner is not None
                and purpose == "video"):
            if not self._close_camera():
                cleanup_ok = False
        if not self._finish_pending_demo_stop():
            cleanup_ok = False
        if not self._finish_live_close(live, purpose):
            cleanup_ok = False
        if cleanup_ok:
            self._release_lease_if_idle()
        else:
            self._mark_cleanup_failed("现场会话释放异常，请到现场检查")

    def _show_direct_phase(self, phase):
        if self.menu and self._direct_view_key is not None:
            active = phase == "active"
            self.menu(Menu("正在查看现场" if active else "现场连接已结束",
                           ("结束查看",) if active else ("状态",),
                           self.menu_epoch, "edge-v3", patch=True,
                           view_key=self._direct_view_key, view_phase=phase))

    def _stop_pending_demo(self):
        requested = self._request_pending_demo_stop()
        finished = self._finish_pending_demo_stop()
        return bool(requested and finished)

    def _request_pending_demo_stop(self):
        pending = self._pending_demo
        if pending is not None:
            if (self._closing_pending_demo is not None
                    and self._closing_pending_demo is not pending):
                self._mark_cleanup_failed("现场演示释放异常，请到现场检查")
                return False
            self._pending_demo = None
            self._direct_view_key = None
            self._closing_pending_demo = pending
            self._closing_pending_requested = False
        target = self._closing_pending_demo
        if target is None:
            return True
        if not self._closing_pending_requested:
            self._closing_pending_requested = self._request_live_stop(target)
        if not self._closing_pending_requested:
            self._mark_cleanup_failed("现场演示释放异常，请到现场检查")
        return self._closing_pending_requested

    def _finish_pending_demo_stop(self):
        target = self._closing_pending_demo
        if target is None:
            return True
        ok = bool(
            self._closing_pending_requested
            and self._finish_live_resources(target)
        )
        if ok:
            self._closing_pending_demo = None
            self._closing_pending_requested = False
            return True
        self._mark_cleanup_failed("现场演示释放异常，请到现场检查")
        return False

    def _stop_probe(self):
        if self.probe is not None:
            self.probe.stop()
            self.probe = None

    def _start_probe(self):
        if (not self.access or self.access.error or self.fault
                or self._cleanup_in_progress()):
            self.send("请在设备上检查授权和设备状态。")
            return
        if self.watch is not None or self.live is not None or self.request is not None:
            self.send("请先结束取景、值守或通话，再发送「网页测试」。")
            return
        if self.probe is None or not self.probe.active():
            try:
                self.probe = LanProbe()
            except Exception:
                self.send("局域网测试页启动失败，请检查松果 CAM 的 Wi-Fi 连接。")
                return
        self.send(self.probe)

    def _request_official_stop(self, reason):
        self._official_requested = False
        voice = self.official_voice
        if voice is None:
            return True
        try:
            busy = bool(voice.busy())
        except Exception:
            busy = True
        if not busy:
            return True
        try:
            voice.stop(reason)
        except Exception:
            self.fault = True
            self.problem = "语音资源释放异常，请到现场检查"
            return False
        return True

    def _request_wake_stop(self):
        runtime = self.wake_runtime
        if runtime is None or not self._wake_started:
            return True
        request = getattr(runtime, "request_stop", None)
        if not callable(request):
            return True
        try:
            return bool(request())
        except Exception:
            return False

    @staticmethod
    def _optional_live_method(live, name):
        if any(name in getattr(base, "__dict__", {})
               for base in type(live).__mro__):
            return getattr(live, name, None)
        state = getattr(live, "__dict__", None)
        if isinstance(state, dict):
            return state.get(name)
        return None

    @classmethod
    def _request_live_stop(cls, live):
        request = cls._optional_live_method(live, "request_stop")
        try:
            if callable(request):
                return request() is not False
            return live.stop() is not False
        except Exception:
            return False

    @classmethod
    def _finish_live_resources(cls, live):
        ok = True
        finish = cls._optional_live_method(live, "finish_stop")
        if callable(finish):
            try:
                if finish() is False:
                    ok = False
            except Exception:
                ok = False
        thread = getattr(live, "thread", None)
        try:
            if thread is not None and thread.is_alive():
                thread.join(timeout=1)
                if thread.is_alive():
                    ok = False
        except Exception:
            ok = False
        audio = getattr(live, "audio", None)
        if audio is not None:
            try:
                stop = getattr(audio, "stop", None)
                if callable(stop) and stop() is False:
                    ok = False
            except Exception:
                ok = False
        return ok

    def _request_live_close(self):
        live = self.live
        if live is not None:
            if (self._closing_live is not None
                    and self._closing_live is not live):
                self._mark_cleanup_failed("现场会话释放异常，请到现场检查")
                return (
                    self._closing_live,
                    self._closing_live_purpose,
                    False,
                )
            self.live = None
            self._closing_live = live
            self._closing_live_purpose = self._live_purpose(live)
            self._closing_live_requested = False
            self._closing_live_ui_done = False
        target = self._closing_live
        if target is None:
            return None, None, True
        if not self._closing_live_requested:
            self._closing_live_requested = self._request_live_stop(target)
        if not self._closing_live_requested:
            self._mark_cleanup_failed("现场会话释放异常，请到现场检查")
        return target, self._closing_live_purpose, self._closing_live_requested

    def _settle_direct_view_ui(self):
        if self._direct_view_key is None:
            return
        try:
            self._show_direct_phase("ended")
        except Exception:
            pass
        finally:
            self._direct_view_key = None

    def _finish_live_close(self, live, purpose):
        managed = self._closing_live is not None
        target = self._closing_live if managed else live
        if target is None:
            return True
        requested = self._closing_live_requested if managed else True
        resources_ok = self._finish_live_resources(target)
        if managed and not self._closing_live_ui_done:
            self.video_epoch += 1
            self._settle_direct_view_ui()
            self._closing_live_ui_done = True
        elif not managed:
            self.video_epoch += 1
            self._settle_direct_view_ui()
        ok = bool(requested and resources_ok)
        if ok:
            if managed:
                self._closing_live = None
                self._closing_live_purpose = None
                self._closing_live_requested = False
                self._closing_live_ui_done = False
            return True
        self._mark_cleanup_failed("现场会话释放异常，请到现场检查")
        return False

    def close(self, *, web_reason="ended"):
        if web_reason == "privacy":
            self._private_latch = True
        if self.private:
            self._publish_tool_snapshot(force_privacy=True)
        else:
            self._tool_snapshot = {}

        # Latch fail-closed state and request every producer to stop before
        # doing any blocking hardware teardown.
        self._close_cleanup_pending = True
        cleanup_failed = False
        self._official_last_state = "idle"
        if not self._request_official_stop("manual"):
            cleanup_failed = True
        if self.announcer is not None:
            try:
                self.announcer.stop("closing")
            except Exception:
                cleanup_failed = True
        if self.inspection:
            self.inspection.cancel()
        self._cancel_auto_job()
        self._request_wake_stop()
        if not self._request_pending_demo_stop():
            cleanup_failed = True
        live, purpose, live_stopped = self._request_live_close()
        if not live_stopped:
            cleanup_failed = True
        if self._web_view:
            self._end_web_view(web_reason, from_server=True)
        self._stop_probe()
        self.epoch += 1
        self.request = self.request_id = None
        self.count = None
        self.watch = None
        self._recent_signals = ()
        self._clear_tool_detection()

        # Release the camera owner now.  Official voice, wake and recorder
        # teardown can take several seconds and must not keep the camera open.
        if not self._close_camera():
            cleanup_failed = True

        # Audio messages and manual warnings share the speaker with announcer
        # and official voice.  Stop requesting them first, then prove their
        # arbitration lock was released after the camera is already closed.
        if not self._stop_audio_message():
            cleanup_failed = True

        voice = self.official_voice
        if voice is not None:
            try:
                if not voice.close():
                    self.fault = True
                    self.problem = "语音资源释放异常，请到现场检查"
                    cleanup_failed = True
            except Exception:
                self.fault = True
                self.problem = "语音资源释放异常，请到现场检查"
                cleanup_failed = True
        if not self._stop_wake_for_input():
            cleanup_failed = True
        if self.recording is not None:
            try:
                # Stops both hardware workers and deletes a partial/unsent file.
                # This also invalidates an in-flight upload's pre-send check.
                self.recording.close()
            except Exception:
                self.fault = True
                self.problem = "录像释放异常，请到现场检查"
                cleanup_failed = True
            self._recording_deadline = None
        if self.announcer is not None:
            try:
                reset = getattr(self.announcer, "reset", None)
                if callable(reset):
                    reset()
                if not self._wait_announcer():
                    cleanup_failed = True
            except Exception:
                cleanup_failed = True
        if self.auto_grants is None:
            self.auto_policy = AutoPolicy()
        self._auto_recapture = None
        self._auto_codes.clear()
        self._auto_people = None
        self._auto_block_reason = ""
        self._auto_scores = {}
        self._notice_last_ms.clear()
        self._voice_repeats.clear()
        if self.auto_events is not None:
            try:
                self.auto_events.clear_pending("closed")
                self._archive_sync_all()
                self.auto_events.reset()
            except Exception:
                pass
        if self.archive is not None:
            try:
                self.archive.end_round(self._auto_wall_ms(), reason="closed")
            except Exception:
                pass
        if not self._finish_pending_demo_stop():
            cleanup_failed = True
        if not self._finish_live_close(live, purpose):
            cleanup_failed = True

        if cleanup_failed:
            self.fault = True
            if self._cleanup_retries < 2:
                self._cleanup_retry_at = time.monotonic() + (2, 10)[self._cleanup_retries]
        else:
            self._close_cleanup_pending = False
            self._cleanup_retry_at = None
            self._cleanup_retries = 0
            self._release_lease_if_idle()
        if self.private:
            self._publish_tool_snapshot(force_privacy=True)
        elif cleanup_failed:
            self._publish_tool_snapshot()
        self._push_web_state(force=True)

    def status(self):
        if self.fault:
            return self.problem or "资源释放异常，请到现场检查"
        if self.private:
            return self.access.error or "隐私模式 · 已禁止远程设防"
        if self.inspection and self.inspection.job:
            return "智能巡检 · " + ("正在取图" if self.inspection.job["phase"] == "capture"
                                   else "相机已释放 · 等待 MiniCPM")
        if self._auto_job is not None:
            what = "自动复查分析" if self._auto_job.get("recapture") else "自动分析"
            if self._auto_job.get("phase") != "analysis":
                return what + "准备中 · 取景暂停"
            return what + "中 · 取景暂停"
        if self.watch is None:
            if self._web_view_running():
                rem = self.web.view_remaining_ms() // 1000 if self.web is not None else 0
                return f"只看视频 · 网页查看中 · 剩余 {rem} 秒"
            if self.live is not None:
                purpose = self._live_purpose(self.live)
                rem = self._live_remaining(self.live)
                suffix = f" · 剩余 {rem} 秒" if rem is not None else ""
                if isinstance(self.live, LanDemo):
                    return "现场演示 · " + ("网页查看中" if self.live.active() else "等待网页确认") + suffix
                if purpose == "video":
                    return "只看视频 · " + ("已连接" if self._live_claimed(self.live) else "等待安卓连接") + suffix
                if purpose == "speak":
                    return "语音连接中 · 语音喊话" + suffix
                return "语音连接中 · 双向对讲" + suffix
            if self.request is not None:
                return "待机拍照中"
            return "未设防 · " + (self.problem or "相机关闭")
        text = self.watch.status
        if not getattr(self.watch, "reference", None) and getattr(self.watch, "last", None):
            text += "\n" + self.watch.measurement
            if getattr(self.watch, "exposure_note", ""):
                text += " · " + self.watch.exposure_note
        if self.detectors and self.detectors.errors:
            text += " · " + "、".join(self.detectors.errors) + "检测不可用"
        if self.live is not None:
            purpose = self._live_purpose(self.live)
            rem = self._live_remaining(self.live)
            suffix = f" · 剩余 {rem} 秒" if rem is not None else ""
            if purpose == "video":
                text += "\n实时查看" + suffix
            elif purpose == "speak":
                text += "\n语音连接中 · 语音喊话" + suffix
            else:
                text += "\n语音连接中 · 双向对讲" + suffix
        if self._web_view_running():
            rem = self.web.view_remaining_ms() // 1000 if self.web is not None else 0
            text += f"\n已设防并查看 · 网页 · 剩余 {rem} 秒"
        return text

    def _summary(self, notice=""):
        if not self.access:
            summary = notice + self.status() + "\n板端授权 · " + self.grants()
            if self.live and self._live_purpose(self.live) == "video":
                summary += "\n" + ("手机查看中" if self._live_claimed(self.live) else "等待安卓连接")
            if self.recent and not self.private:
                summary += "\n最近异常  " + self.recent
            return summary
        lines = [notice + self.status()] if notice else [self.status()]
        if self.count is not None and self.watch and " 人" not in self.status():
            if len(lines) == 1 and "\n" not in lines[0]:
                lines[0] += f" · 约 {self.count} 人"
            else:
                lines.append(f"约 {self.count} 人")
        lines.append(self._card_grants())
        if not self.private:
            lines.append(self._card_auto_summary())
            archive_line = self._archive_summary_line()
            if archive_line:
                lines.append(archive_line)
        if self.live is not None:
            purpose = self._live_purpose(self.live)
            rem = self._live_remaining(self.live)
            suffix = f" · 剩余 {rem} 秒" if rem is not None else ""
            if isinstance(self.live, LanDemo):
                lines.append("私网实时画面 · 未加密，请勿转发")
            elif purpose == "video":
                lines.append("实时查看 · " + ("已连接" if self._live_claimed(self.live) else "等待安卓连接") + suffix)
            elif purpose == "speak":
                lines.append("语音喊话中" + suffix)
            else:
                lines.append("双向对讲中" + suffix)
        if self._web_view_running():
            rem = self.web.view_remaining_ms() // 1000 if self.web is not None else 0
            lines.append(f"网页查看中 · 剩余 {rem} 秒")
        if self.request is not None and self.watch is None:
            lines.append("待机拍照中")
        if self.recent and not self.private:
            lines.append("最近　" + self.recent)
        if self.private:
            lines.append("请在设备上解除隐私模式。")
        lines.append("更新　" + time.strftime("%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600)) + "（北京时间）")
        return "\n".join(lines)

    def show_status(self, notice="", advanced=False, *, patch=None):
        if patch is None:
            patch = bool(getattr(self, "_card_origin", False))
        if not self.menu:
            self.send(self.status())
            return
        if not self.access:
            actions = []
            ready = self.watch and getattr(self.watch, "reference", None)
            if not self.watch and not self.fault and not self.private:
                actions.append("开启值守")
            if ready and self.photos and self.photo:
                actions.append("拍照")
            if ready and self.video and self.live_factory:
                actions.append("结束查看" if self.live else "查看现场")
            actions.extend(("异常", "状态"))
            if self.security_console is not None:
                actions.append("设备安全")
            if self.watch:
                actions.append("关闭值守")
            self.menu(Menu(self._summary(notice), tuple(actions), self.menu_epoch,
                           patch=patch))
            return
        actions = []
        if self._auto_job is not None and not self.private and not self.fault:
            if self.auto_policy.voice:
                actions.append("恢复播报" if self.auto_policy.voice_paused else "停止播报")
            actions.extend(("关闭值守", "全部停止"))
            if self.security_console is not None:
                actions.append("设备安全")
            links = ()
            if self._web_allowed() and getattr(self.web, "url", None):
                links = (("打开网页", self.web.url),)
            self.menu(Menu(self._summary(notice), tuple(actions), self.menu_epoch,
                           "edge-v3", links=links, patch=patch))
            return
        quick = ""
        direct_demo = None
        if not advanced and not self.private:
            self._promote_pending_demo()
            quick = self._quick_view_kind()
            if quick == "web":
                direct_demo = self._prepare_demo_link()
        if self.private:
            actions = ["状态"]
        elif not advanced:
            if not self.fault:
                busy_inspection = self.inspection and self.inspection.busy()
                if busy_inspection:
                    actions.append("取消巡检")
                if self._web_view_running():
                    actions.append("结束查看")
                elif self.live is not None:
                    actions.append("结束查看" if self._live_purpose(self.live) == "video" else "结束通话")
                elif quick == "android" or (quick == "web" and direct_demo is None):
                    actions.append("看现场")
                if self._photo_allowed():
                    actions.append("拍照")
                actions.append("权限设置")
                if self.watch:
                    actions.append("关闭值守")
                if self.watch or self.live is not None or self.request is not None or self._web_view:
                    actions.append("全部停止")
                if not self.watch:
                    actions.append("开启值守")
                if self.security_console is not None:
                    actions.append("设备安全")
                actions.append("更多")
            else:
                actions.extend(("权限设置", "更多"))
        else:
            if not self.fault:
                if self.inspection and self.inspection.busy():
                    actions.append("取消巡检")
                elif self.inspection and self.inspection.ready(self):
                    actions.append("智能巡检")
                    if self.inspection.last:
                        actions.append("重新巡检")
                actions.append("异常")
                if self.auto_policy.outgoing_granted:
                    paused = (self.auto_policy.feishu_paused or self.auto_policy.map_paused
                              or self.auto_policy.recapture_paused)
                    actions.append("恢复自动外发" if paused else "暂停自动外发")
                if self.auto_policy.voice:
                    actions.append("恢复播报" if self.auto_policy.voice_paused else "停止播报")
            else:
                actions.append("异常")
            if self.archive is not None and getattr(self.archive, "available", False):
                actions.append("查看留证")
            if self.security_console is not None:
                actions.append("设备安全")
            actions.append("收起")
        links = ()
        if not advanced and not self.private:
            if direct_demo is not None:
                links = (("看现场", direct_demo.view_url),)
            elif self._web_allowed() and getattr(self.web, "url", None):
                links = (("看现场", self.web.url),)
        self.menu(Menu(self._summary(notice), tuple(actions), self.menu_epoch,
                       "edge-v3", links=links, patch=patch,
                       view_key=self._direct_view_key if direct_demo is not None else None))

    # ----- photo capture -----------------------------------------------------

    def _cancel_photo(self, message=""):
        pending = self.request is not None
        self.request = self.request_id = None
        if message and pending:
            self._web_photo_state = "failed"
            self._web_photo_message = message
        if message and self.send:
            self.send(message)

    def _photo_reason(self, sample, requested, now, boxes, armed):
        if self.private or self.fault:
            return "当前不可拍照"
        if self.request_epoch != self.epoch or self.request_grant != self.policy_version:
            return "授权已变化"
        if armed != (self.watch is not None):
            return "值守状态已变化"
        if not self._photo_allowed():
            return "回图授权不可用"
        frame = getattr(sample, "frame", None)
        if frame is None or getattr(frame, "source_id", None) != self.source:
            return "无法确认画面来源"
        observed = getattr(frame, "observed_at_ms", 0)
        if observed <= requested:
            return "画面早于请求"
        if observed - requested > PHOTO_BUDGET_MS:
            return "拍照超时"
        if not (0 <= now - observed < PHOTO_FRESH_MS):
            return "画面过期或时钟不符"
        if boxes or getattr(sample, "boxes", ()) or getattr(sample, "person_candidate", False):
            return "画面中疑似有人"
        if not getattr(sample, "people_available", True) or not getattr(sample, "clear", False):
            return "无法确认现场无人或人员检测不可用"
        if armed and self.watch is not None:
            people = getattr(self.watch, "people", None)
            if getattr(people, "stable", 0):
                return "人员追踪仍显示有人"
        if not getattr(sample, "jpeg", None):
            return "没有可用图像"
        return None

    def _photo_permission(self, armed):
        epoch, grant, private = self.epoch, self.policy_version, self.private

        def permitted():
            if private or self.private or self.fault or self.epoch != epoch or self.policy_version != grant:
                return False
            return armed == (self.watch is not None) and self._photo_allowed()

        return permitted

    def _resolve_photo(self, sample, now, boxes, *, armed, temporary=False):
        if self.request is None:
            if temporary:
                self._close_camera()
            return
        requested = self.request
        reason = self._photo_reason(sample, requested, now, boxes, armed)
        if reason is not None:
            if temporary:
                self._close_camera()
            if reason == "拍照超时":
                self._cancel_photo("拍照超时，未发送图片。")
            else:
                self._cancel_photo("本次未发送图片：" + reason + "。")
            return
        jpeg = bytes(sample.jpeg)
        permitted = self._photo_permission(armed)
        if temporary:
            if not self._close_camera() or self.fault:
                self._cancel_photo("相机释放异常，本次未发送图片，请现场检查。")
                return
        observed = sample.frame.observed_at_ms
        timings = getattr(sample, "timings", {}) or {}
        self.last_photo = dict(request_id=self.request_id, requested_ms=requested,
                               captured_ms=observed, verified_ms=now,
                               request_to_frame_ms=observed - requested,
                               process_ms=now - observed,
                               open_ms=self._photo_open_ms,
                               detect_ms=timings.get("detect_ms"),
                               encode_ms=timings.get("encode_ms"))
        self.last_photo_metrics = dict(self.last_photo)
        self.request = self.request_id = None
        if self.photo is None:
            self._web_photo_state = "failed"
            self._web_photo_message = "当前版本未启用拍照。"
            self.send("当前版本未启用拍照。")
            return
        self._web_photo_state = "pending"
        self._web_photo_message = "正在发送至飞书"
        self.photo(jpeg, permitted)

    def _step_standby_photo(self, clock):
        if self.request is None:
            if self.owner is not None and not self._video_active():
                self._close_camera()
            return
        if self.fault:
            self._cancel_photo("相机释放异常，本次未发送图片。")
            return
        if clock() - self.request > PHOTO_BUDGET_MS:
            if self.owner is not None and not self._video_active():
                self._close_camera()
            self._cancel_photo("拍照超时，未发送图片。")
            return
        if self.owner is None or self.cam is None:
            started = time.monotonic()
            try:
                self._open_camera(PHOTO)
            except Exception as exc:
                self.problem = ("相机有占用标记，请现场核查" if isinstance(exc, FileExistsError)
                                else "相机启动失败，请检查设备")
                self._cancel_photo("相机启动失败，本次未发送图片，请现场检查。")
                return
            self._photo_open_ms = round((time.monotonic() - started) * 1000, 1)
        try:
            sample = self._read_camera(PHOTO)
        except Exception:
            if self.live is not None and self._live_purpose(self.live) == "video":
                self.disconnect_view()
            elif self.owner is not None:
                self._close_camera()
            self.problem = "取景中断，请检查设备"
            self._cancel_photo("取景中断，本次未发送图片。")
            return
        # Warmup, capture and inference may span seconds. Keep the original
        # observation timestamp and measure its age at the point of decision.
        now = clock()
        observed = getattr(getattr(sample, "frame", None), "observed_at_ms", 0)
        if observed <= self.request:
            # Keep the temporary camera for the next frame until the budget expires.
            if now - self.request > PHOTO_BUDGET_MS:
                if not self._video_active() and self.owner is not None:
                    self._close_camera()
                self._cancel_photo("拍照超时，未发送图片。")
            return
        self._resolve_photo(sample, now, getattr(sample, "boxes", ()), armed=False,
                            temporary=not self._video_active())

    # ----- live sessions -----------------------------------------------------

    def _start_demo(self, voice=False):
        if self._official_voice_busy() or self._official_requested:
            self.send("官方语音运行中，请先结束对话。")
            return False
        if self._cleanup_in_progress():
            self.send("设备正在释放资源，请稍后重试。")
            return False
        if self.live is not None or self.request is not None or self._web_view:
            self.send("请先结束查看、通话或拍照，再申请看现场。")
            return
        if not self.access or not self._video_allowed() or not self.access.policy.web_enabled:
            self.send("请在设备「授权设置」允许连线、待机使用和网页入口，并确认这三项未暂停。")
            return
        speak = bool(voice and self._voice_allowed("喊话"))
        listen = bool(voice and self._voice_allowed("现场回话"))
        if voice and (not self.signer or not (speak or listen)):
            self.send("请先在飞书「权限设置」开启现场音频。")
            return
        if not self._stop_wake_for_input():
            return
        try:
            live = LanDemo(self.signer if voice else None,
                           alarm=bool(self._voice_allowed("喊话")),
                           volume=self._audio_volume(), speak=speak, listen=listen,
                           watching=self.watch is not None)
            self.live = live
            live.thread.start()
        except FileNotFoundError:
            self.send("此版本未安装私网演示页。")
            return
        except Exception:
            self.disconnect_view()
            self.send("演示入口启动失败，请检查设备 Wi-Fi。")
            return
        self.video_epoch += 1
        self.send(live)

    def _prepare_demo_link(self):
        """Return one reusable pending direct-view page for the current menu card."""
        if (self.private or self.fault or not self.signer or not self.access
                or self._cleanup_in_progress()
                or self.access.error or not self.access.policy.web_enabled
                or not self._video_allowed() or self.live is not None
                or self._official_voice_busy() or self._official_requested
                or self.request is not None or self._web_view
                or self._auto_job is not None
                or (self.inspection is not None and self.inspection.busy())):
            return None
        pending = self._pending_demo
        if pending is not None:
            if (getattr(pending, "viewer", None) is not None
                    or getattr(pending, "used", False)):
                return None
            if pending.available():
                return pending
            if not self._stop_pending_demo():
                return None
        live = None
        try:
            audio = self._voice_allowed("喊话") or self._voice_allowed("现场回话")
            live = LanDemo(self.signer if audio else None,
                           alarm=bool(self._voice_allowed("喊话")),
                           volume=self._audio_volume(),
                           speak=bool(audio and self._voice_allowed("喊话")),
                           listen=bool(audio and self._voice_allowed("现场回话")),
                           watching=self.watch is not None)
            live.thread.start()
        except Exception:
            if live is not None:
                self._closing_pending_demo = live
                self._closing_pending_requested = False
                self._request_pending_demo_stop()
                self._finish_pending_demo_stop()
            return None
        self._pending_demo = live
        self._direct_view_key = object()
        return live

    def _promote_pending_demo(self):
        if self._cleanup_in_progress():
            return
        pending = self._pending_demo
        if pending is None:
            return
        claimed = getattr(pending, "viewer", None) is not None
        if not pending.available() or (not claimed and getattr(pending, "used", False)):
            if claimed or getattr(pending, "used", False):
                self._show_direct_phase("ended")
            self._stop_pending_demo()
            return
        if not claimed:
            return
        busy = (self.private or self.fault or self.live is not None
                or self._official_voice_busy() or self._official_requested
                or self.request is not None or self._web_view
                or self._auto_job is not None
                or (self.inspection is not None and self.inspection.busy())
                or not self.access or self.access.error
                or not self.access.policy.web_enabled or not self._video_allowed())
        if busy:
            self._stop_pending_demo()
            return
        self._pending_demo = None
        pending.set_watching(self.watch is not None)
        self.live = pending
        self.video_epoch += 1
        self._show_direct_phase("active")

    def _start_live(self, purpose):
        if self._cleanup_in_progress():
            self.send("设备正在释放资源，请稍后重试。")
            return False
        if self._official_voice_busy() or self._official_requested:
            self.send("官方语音运行中，请先结束对话。")
            return False
        if self.fault:
            self.send(self.status())
            return False
        if self._auto_job is not None:
            self.send("正在自动分析，取景暂停。请稍候，或发送「关闭值守」/「全部停止」。")
            return
        if self._web_view_running():
            self.send("已有网页查看会话，请先结束查看。")
            return
        if self.live is not None and not self._live_ended(self.live):
            self.send("已有现场会话，请先发送「结束查看」或「结束通话」。")
            return
        if self.live is not None:
            self._cleanup_live(notify=False)
        if not self._stop_wake_for_input():
            return
        if self.live_factory is None:
            self.send("当前版本未启用现场音视频。")
            return
        standby = self.watch is None
        if purpose == "video":
            if not self._video_allowed():
                self.send(self._denied("连线"))
                return
            flags = "V" + ("P" if self._effective("喊话") else "") + ("S" if self._effective("现场回话") else "")
        elif purpose == "speak":
            if not self._voice_allowed("喊话"):
                self.send(self._denied("喊话"))
                return
            flags = "P"
        else:
            if not self._voice_allowed("喊话"):
                self.send(self._denied("喊话"))
                return
            if not self._voice_allowed("现场回话"):
                self.send(self._denied("现场回话"))
                return
            flags = "PS"
        if standby:
            try:
                self._ensure_lease()
            except FileExistsError:
                self.problem = "相机有占用标记，请现场核查"
                self.send("设备有占用标记，请现场核查后重试。")
                return
            except Exception:
                self.send("现场会话启动失败，请检查设备。")
                return
        if self.announcer is not None:
            try:
                self.announcer.stop("manual")
                self._wait_announcer()
            except Exception:
                pass
        try:
            live = self.live_factory(self.send, purpose=purpose, flags=flags)
        except Exception:
            self._release_lease_if_idle()
            self.send("现场会话启动失败，请检查设备。")
            return
        self.live = live
        self.video_epoch += 1
        try:
            live.thread.start()
        except Exception:
            self.live = live
            live, purpose, requested = self._request_live_close()
            finished = self._finish_live_close(live, purpose)
            if not (requested and finished):
                self._mark_cleanup_failed("现场会话释放异常，请到现场检查")
            else:
                self._release_lease_if_idle()
            self.send("现场会话启动失败，请检查设备。")
            return
        if self.menu:
            self.show_status()

    def _cleanup_live(self, notify=False):
        if self.live is None:
            return
        purpose = self._live_purpose(self.live)
        direct = self._direct_view_key is not None and self._pending_demo is None
        self.disconnect_view()
        if notify and self.menu and not direct:
            self.show_status("现场连接已结束。\n" if purpose == "video" else "通话已结束。\n")

    def _auto_audio_busy(self):
        if (self._official_voice_busy() or self._official_requested
                or self._cleanup_in_progress()):
            return True
        live = self.live
        if live is None or self._live_ended(live):
            return False
        flags = getattr(live, "flags", "")
        return (self._live_purpose(live) in ("speak", "talk")
                or (isinstance(live, LanDemo) and getattr(live, "speaking", False))
                or self._manual_warning_active
                or (isinstance(flags, str) and "P" in flags))

    def _wait_announcer(self, timeout=0.5):
        if self.announcer is None:
            return True
        wait = getattr(self.announcer, "wait_idle", None)
        if callable(wait):
            try:
                return bool(wait(timeout))
            except Exception:
                return False
        return True

    def _stop_audio_message(self, timeout=None):
        wait = VOICE_MESSAGE_CLOSE_WAIT if timeout is None else timeout
        if not self._voice_message_lock.acquire(timeout=wait):
            self._mark_cleanup_failed("语音播放释放异常，请到现场检查")
            return False
        ok = True
        try:
            audio = (
                getattr(self.announcer, "audio", None)
                if self.announcer is not None else None
            )
            stop = getattr(audio, "stop", None)
            if callable(stop):
                try:
                    if stop() is False:
                        ok = False
                except Exception:
                    ok = False
        finally:
            self._manual_warning_active = False
            self._voice_message_lock.release()
        if not ok:
            self._mark_cleanup_failed("语音播放释放异常，请到现场检查")
        return ok

    @staticmethod
    def _stream_pcm(audio, pcm, keep):
        """Feed the asynchronous player in larger primed blocks to avoid underruns."""
        block = 4096
        data = bytes(block) + pcm + bytes(block)
        for offset in range(0, len(data), block):
            if not keep():
                return False
            chunk = data[offset:offset + block]
            audio.write(chunk)
            # Feed slightly faster than real time so Python scheduling jitter
            # cannot starve the audio queue between blocks.
            time.sleep(len(chunk) / 32000 * 0.9)
        time.sleep(0.45)
        return bool(keep())

    def play_voice_message(self, pcm, created, expires, *, current=lambda: True):
        """Play one bounded Feishu voice message through the shared speaker."""
        if not isinstance(pcm, bytes) or not 0 < len(pcm) <= 10 * 16000 * 2:
            return "unsupported"
        if self._cleanup_in_progress() or self._official_requested:
            return "busy"
        now = self._auto_wall_ms()
        if (type(created) is not int or type(expires) is not int
                or now >= expires or now < created):
            return "expired"
        if not self._voice_message_lock.acquire(False):
            return "busy"
        touched = False
        try:
            if (self._official_voice_busy() or self._official_requested
                    or self._cleanup_in_progress()):
                return "busy"
            if (self.private or self.fault or self.live is not None
                    or self._auto_job is not None
                    or not self._voice_allowed("喊话")):
                return "denied"
            if not self._stop_wake_for_input():
                return "failed"
            if (self._official_voice_busy() or self._official_requested
                    or self._cleanup_in_progress() or self.private or self.fault
                    or self.live is not None or self._auto_job is not None
                    or not self._voice_allowed("喊话")):
                return "denied"
            audio = (
                getattr(self.announcer, "audio", None)
                if self.announcer is not None else None
            )
            if not callable(getattr(audio, "write", None)):
                return "unsupported"
            if self.announcer is not None:
                try:
                    self.announcer.stop("manual")
                    if not self._wait_announcer():
                        return "failed"
                except Exception:
                    return "failed"
            touched = True
            if not self._stream_pcm(audio, pcm, lambda: current() and not (
                    self._official_voice_busy()
                    or self._official_requested or self._cleanup_in_progress()
                    or self.private or self.fault or self.live is not None
                    or self._auto_job is not None or not self._voice_allowed("喊话")
                    or self._auto_wall_ms() >= expires)):
                return "denied"
            return "played"
        except Exception:
            return "failed"
        finally:
            if touched:
                try:
                    audio.stop()
                except Exception:
                    pass
            self._voice_message_lock.release()

    def manual_warning(self):
        """Play the fixed manual-warning prompt for an authorized live viewer."""
        if (self._official_voice_busy() or self._official_requested
                or self._cleanup_in_progress() or self.private or self.fault
                or self._manual_warning_active
                or self._voice_message_lock.locked()
                or not self._voice_allowed("喊话")):
            return False
        audio = getattr(self.announcer, "audio", None) if self.announcer is not None else None
        if not callable(getattr(audio, "write", None)) or not callable(getattr(audio, "stop", None)):
            return False
        try:
            data = Path(__file__).with_name("manual_warning.pcm").read_bytes()
        except OSError:
            return False
        if not data or len(data) % 2:
            return False
        if not self._voice_message_lock.acquire(False):
            return False
        if (self._official_voice_busy() or self._official_requested
                or self._cleanup_in_progress() or self.private or self.fault
                or not self._voice_allowed("喊话")):
            self._voice_message_lock.release()
            return False
        # Audio playback happens off the camera loop so the live page keeps
        # receiving frames while the spoken warning is playing.
        self._manual_warning_active = True
        thread = threading.Thread(target=self._play_manual_warning, args=(data,),
                                  name="edge-manual-warning", daemon=True)
        self._manual_warning_thread = thread
        try:
            thread.start()
        except Exception:
            self._manual_warning_active = False
            self._manual_warning_thread = None
            self._voice_message_lock.release()
            return False
        return True

    def _play_manual_warning(self, data):
        audio = getattr(self.announcer, "audio", None) if self.announcer is not None else None
        touched = False
        try:
            if audio is None:
                return
            if (self._official_voice_busy() or self._official_requested
                    or self._cleanup_in_progress() or self.private or self.fault
                    or not self._voice_allowed("喊话")):
                return
            if self.announcer is not None:
                try:
                    self.announcer.stop("manual_warning")
                    if not self._wait_announcer():
                        return
                except Exception:
                    return
            if isinstance(self.live, LanDemo):
                try:
                    self.live.stop_speaker()
                except Exception:
                    pass
            if (self._official_voice_busy() or self._official_requested
                    or self._cleanup_in_progress() or self.private or self.fault
                    or not self._voice_allowed("喊话")):
                return
            touched = True
            self._stream_pcm(audio, data, lambda: not (
                self._official_voice_busy() or self._official_requested
                or self._cleanup_in_progress() or self.private or self.fault
                or not self._voice_allowed("喊话")))
        except Exception:
            pass
        finally:
            if touched:
                try:
                    audio.stop()
                except Exception:
                    pass
            self._manual_warning_active = False
            self._voice_message_lock.release()

    def _drain_manual_alarm(self):
        live = self.live
        if isinstance(live, LanDemo):
            value = live.take_volume()
            if value is not None:
                self.set_audio_volume(value, announce=False)
            if live.take_alarm():
                self.manual_warning()

    def _audio_volume(self):
        audio = getattr(self.announcer, "audio", None) if self.announcer is not None else None
        getter = getattr(audio, "volume_level", None)
        if callable(getter):
            try:
                value = getter()
                if type(value) is int and 20 <= value <= 100:
                    return value
            except Exception:
                pass
        return 45

    def set_audio_volume(self, level, *, announce=True):
        if type(level) is not int or not 20 <= level <= 100:
            return False
        audio = getattr(self.announcer, "audio", None) if self.announcer is not None else None
        setter = getattr(audio, "set_volume", None)
        if not callable(setter):
            return False
        try:
            setter(level)
        except Exception:
            return False
        live = self.live
        if isinstance(live, LanDemo):
            try:
                with live.lock:
                    live.volume = level
                    speaker = live.speaker
                speaker_audio = getattr(speaker, "audio", None)
                speaker_setter = getattr(speaker_audio, "set_volume", None)
                if callable(speaker_setter):
                    speaker_setter(level)
            except Exception:
                pass
        if announce:
            self.send(f"音量已调整为 {level}。")
        return True

    @staticmethod
    def is_builtin_command(text):
        if not isinstance(text, str):
            return False
        return (text in CONTROL or text in ACCESS_BUTTONS or is_inspection(text)
                or text in {"权限设置", "暂停自动外发", "恢复自动外发", "停止播报", "恢复播报",
                            "更多", "收起", "状态", "菜单", "帮助", "刷新状态", "异常", "最近异常",
                            "网页测试", "结束测试", "打开网页", "网页入口", "设备安全"}
                or text in HISTORY_COMMANDS or text in CLEAR_HISTORY_COMMANDS
                or text.startswith("留证详情") or text.startswith("查看留证 ")
                or text.startswith("小巡"))

    def assistant_facts(self):
        """Build a read-only snapshot for XiaoXun without opening any hardware."""
        now_ms = int(self.wall_clock())
        records = ()
        archive_available = False
        if self.archive is not None:
            archive_available = bool(getattr(self.archive, "available", False))
            if archive_available:
                try:
                    records = tuple(self.archive.list_records())
                except Exception:
                    archive_available = False
        events = ()
        events_available = False
        try:
            events = tuple(self.assistant_events.snapshot())
            events_available = True
        except Exception:
            pass
        active = []
        gates = getattr(self.watch, "gates", {}) if self.watch is not None else {}
        if isinstance(gates, dict):
            for kind in ("fire", "smoke"):
                gate = gates.get(kind)
                if getattr(gate, "active", False) and kind not in active:
                    active.append(kind)
        inspection = None
        last = getattr(self.inspection, "last", None) if self.inspection else None
        if last is not None:
            inspection = {
                "observed_ms": getattr(last, "observed", None),
                "finding": getattr(last, "finding", ""),
                "brightness": getattr(last, "light", None),
            }
        detected_at = getattr(self, "_assistant_detection_wall_ms", None)
        detection_fresh = (
            type(detected_at) is int
            and 0 <= now_ms - detected_at <= 5000)
        people_available = (
            not self.private and not self.fault and self.watch is not None
            and type(self.count) is int and self.detectors is not None
            and getattr(self.detectors, "people", None) is not None
            and getattr(self, "_assistant_people_available", False)
            and detection_fresh)
        hazards_available = bool(
            not self.private and not self.fault and self.watch is not None
            and self.detectors is not None
            and getattr(self.detectors, "world", None) is not None
            and getattr(self, "_assistant_hazards_available", False)
            and detection_fresh)
        return AssistantFacts(
            now_ms=now_ms, status_text=self.status(),
            people_available=people_available,
            people_count=self.count if people_available else None,
            hazards_available=hazards_available,
            active_hazards=tuple(dict.fromkeys(active)),
            archive_available=archive_available,
            events_available=events_available, records=records, events=events,
            inspection=inspection,
        )

    def answer_local_question(self, text):
        """Answer a recognized or typed XiaoXun query without changing state."""
        answer = self.local_assistant.answer(text, self.assistant_facts())
        self.send(answer)
        return answer

    def agent_context(self):
        return {"status": self.status(), "volume": self._audio_volume(),
                "watching": self.watch is not None, "live": self.live is not None,
                "private": self.private, "fault": self.fault}

    def run_agent_action(self, action, now, *, actor=None):
        name = getattr(action, "name", "")
        args = getattr(action, "args", {})
        if not isinstance(args, dict):
            args = {}
        command = AGENT_COMMAND_ACTIONS.get(name)
        if command is not None:
            self.command(command, now, actor=actor)
            return
        if name == "set_volume":
            if not self.set_audio_volume(args.get("level")):
                self.send("音量调整失败：数值无效或扬声器不可用。")
            return
        if name == "adjust_volume":
            direction = args.get("direction")
            current = self._audio_volume()
            level = max(20, min(100, current + (10 if direction == "up" else -10)))
            if direction not in ("up", "down") or not self.set_audio_volume(level):
                self.send("音量调整失败：数值无效或扬声器不可用。")
            return
        if name == "warning":
            if self.manual_warning():
                self.send("已发出手动警告。")
            else:
                self.send("当前无法发出警告：请确认已授权「喊话」，且未处于隐私、故障或播放中。")
            return
        self.send("没太理解。可以说「状态」「拍照」「看现场」「开启值守」「关闭值守」"
                  "「音量调到60」或「警告现场」。")

    # ----- commands ----------------------------------------------------------

    def command(self, text, now, *, actor=None, at=None, from_card=False):
        previous = self._card_origin
        self._card_origin = bool(from_card)
        try:
            return self._command(text, now, actor=actor, at=at)
        finally:
            self._card_origin = previous

    def _command(self, text, now, *, actor=None, at=None):
        at = now if at is None else at
        if self.web is not None:
            if text in ("全部停止", "关闭值守", "撤防", "结束查看", "结束通话"):
                self._last_stop_ms = max(self._last_stop_ms, int(at), int(now))
            elif text in CONTROL and int(at) < self._last_stop_ms:
                self._web_notice = "指令已过期，未执行。"
                if self.metrics is not None:
                    try:
                        self.metrics.count("stale_control")
                    except Exception:
                        pass
                return
        if text == "权限设置":
            self.permissions()
            return
        if self.private:
            self.show_status()
            return
        if text == "设备安全":
            if self.security_console is None:
                self.send("设备安全功能未启用。")
            else:
                self.security_console.open()
            return
        if isinstance(text, str) and text.startswith("小巡"):
            self.answer_local_question(text)
            return
        if (text in HISTORY_COMMANDS or text.startswith("留证详情")
                or text.startswith("查看留证 ")):
            self._show_history(text)
            return
        if text in CLEAR_HISTORY_COMMANDS:
            self._clear_history()
            return
        if text in ("暂停自动外发", "恢复自动外发", "停止播报", "恢复播报"):
            self._auto_remote(text)
            return
        if text == "更多":
            self.show_status(advanced=True)
            return
        if text == "收起":
            self.show_status()
            return
        if self._auto_job is not None and text not in STALE_OK and text not in (
                "状态", "菜单", "帮助", "刷新状态", "异常", "最近异常", "撤防"):
            self.send("正在自动分析，取景暂停。请稍候恢复，或发送「关闭值守」/「全部停止」。")
            return
        if self.inspection:
            if is_inspection(text):
                if (self._cleanup_in_progress()
                        or self._official_voice_busy()
                        or self._official_requested) and text != "取消巡检":
                    self.inspection.pending = None
                    self.send(
                        "官方语音运行中，请先结束对话。"
                        if self._official_voice_busy() or self._official_requested
                        else "设备正在释放资源，请稍后重试。"
                    )
                    return
                self._stop_probe()
                self.inspection.command(self, text, now, at)
                return
            if text in CONTROL:
                self.inspection.pending = None
                if self.inspection.busy() and text not in (
                        "全部停止", "关闭值守", "撤防", "结束通话", "结束查看", "结束测试"):
                    self.send("正在巡检，请稍候或发「取消巡检」。")
                    return
        if text == "网页测试":
            self._start_probe()
            return
        if text == "结束测试":
            self._stop_probe()
            self.send("网页测试已关闭。")
            return
        if text in ("打开网页", "网页入口"):
            if self._web_allowed():
                if self.menu:
                    self.show_status()
                else:
                    self.send(self.web.url)
            else:
                self.send("网页入口未开启：需要在设备上允许网页入口并配置可信 HTTPS。")
            return
        if text in CONTROL:
            self._stop_probe()
        if text in ("现场演示", "网页喊话"):
            self._start_demo(text == "网页喊话")
            return
        if text in ("开启现场音频", "关闭现场音频", "暂停现场音频", "恢复现场音频"):
            if text in ("开启现场音频", "恢复现场音频") and not self._card_origin:
                self.permissions()
                return
            if self.access:
                try:
                    if text == "开启现场音频":
                        policy = self.access.policy.operator_audio(True)
                    elif text == "关闭现场音频":
                        policy = self.access.policy.operator_audio(False)
                    else:
                        policy = self.access.policy.remote_audio(text.startswith("暂停"))
                    self.save_policy(policy)
                except PermissionError:
                    self.send("当前处于现场隐私模式，不能远程开启音频。")
                    return
            self.permissions()
            return
        if text in ACCESS_BUTTONS:
            if self.access:
                name = text[2:]
                try:
                    if name == "待机":
                        self.save_policy(self.access.policy.remote_standby(text.startswith("暂停")))
                    elif name == "网页":
                        self.save_policy(self.access.policy.remote_web(text.startswith("暂停")))
                    elif name in FEATURES:
                        self.save_policy(self.access.policy.remote(name, text.startswith("暂停")))
                except PermissionError:
                    pass
            self.permissions()
            return
        if text in ("状态", "菜单", "帮助", "刷新状态"):
            self.show_status()
            return
        if text in ("异常", "最近异常"):
            self.send(self.recent or "本次运行暂无异常记录")
            return
        if text == "全部停止":
            self.close()
            if not self.fault:
                self.problem = ""
            if self.menu:
                self.show_status("已全部停止。\n")
            else:
                self.send("已全部停止。")
            return
        if text == "结束查看":
            if self._web_view_running():
                self._end_web_view("ended", from_server=True)
                self._after_stop("网页查看已结束。")
            elif self.live is not None and self._live_purpose(self.live) == "video":
                direct = self._direct_view_key is not None and self._pending_demo is None
                self.disconnect_view()
                if not direct:
                    self._after_stop("现场查看已结束。")
            elif self.live is not None:
                self.send("当前是语音会话，请发送「结束通话」或「全部停止」。")
            else:
                self._after_stop("当前没有进行中的查看。")
            return
        if text == "结束通话":
            if self.live is not None and self._live_purpose(self.live) in ("speak", "talk"):
                self.disconnect_view()
                self._after_stop("通话已结束。")
            elif self.live is not None:
                self.send("当前是视频查看，请发送「结束查看」或「全部停止」。")
            else:
                self._after_stop("当前没有进行中的通话。")
            return
        if text in ("开启值守", "设防"):
            self._arm(now)
            return
        if text in ("关闭值守", "撤防"):
            self.close()
            if not self.fault:
                self.problem = ""
            self.show_status()
            return
        if text in ("拍照", "获取新图", "立即拍照"):
            self._request_photo(now, actor=actor)
            return
        if text == "看现场":
            kind = self._quick_view_kind()
            if kind == "end":
                self.send("正在看现场，发送「结束查看」可关闭。")
            elif kind == "link":
                self.show_status()
            elif kind == "web":
                self._start_demo(voice=bool(self._voice_allowed("喊话")
                                            or self._voice_allowed("现场回话")))
            elif kind == "android":
                self._start_live("video")
            else:
                self.send("看现场需要先在设备「授权设置」允许连线、待机使用和网页入口。")
            return
        if text in ("查看现场", "实时查看", "安卓直连"):
            self._start_live("video")
            return
        if text in ("语音喊话", "喊话"):
            self._start_live("speak")
            return
        if text in ("双向对讲", "对讲"):
            self._start_live("talk")
            return
        self.send("发送「状态」打开菜单。常用：「看现场」「拍照」「开启值守」「关闭值守」"
                  "「全部停止」「更多」。说话可直接在输入框发送语音消息。")

    def _after_stop(self, message):
        if self.menu:
            self.show_status(message + "\n")
        else:
            self.send(message)

    def _arm(self, now):
        if self._cleanup_in_progress():
            self.send("设备正在释放资源，请稍后重试。")
            return
        if self._official_voice_busy() or self._official_requested:
            self.send("官方语音运行中，请先结束对话。")
            return
        if isinstance(self.live, LanDemo):
            self.send("请先结束现场演示。")
            return
        if self.watch is not None:
            if not getattr(self.watch, "reference", None):
                self.send(self.status())
            else:
                self.show_status()
            return
        if self.fault:
            self.show_status()
            return
        if self.live is not None and self._live_purpose(self.live) in ("speak", "talk") and self.owner is None:
            self.send("请先结束当前通话，再开启值守。")
            return
        self.request = self.request_id = None
        self._clear_tool_detection()
        self._tool_snapshot = {}
        try:
            self._open_camera(WATCH)
        except Exception as exc:
            self.close()
            self.problem = ("相机有占用标记，请现场核查" if isinstance(exc, FileExistsError)
                            else "相机启动失败，请检查设备")
            self.send("相机启动失败，未设防。请现场检查占用标记，勿重复设防。"
                      if isinstance(exc, FileExistsError) else self.status())
            return
        self.watch = EdgeWatch(self.source, self.cam)
        self._recent_signals = ()
        self._auto_codes.clear()
        self._auto_people = None
        self._auto_block_reason = ""
        self._auto_scores = {}
        self._notice_last_ms.clear()
        self._voice_repeats.clear()
        if self.auto_events is not None:
            try:
                self.auto_events.start_round()
            except Exception:
                pass
        if self.announcer is not None:
            try:
                self.announcer.reset()
            except Exception:
                pass
        self.pending_notice = False
        self.epoch += 1
        self.started = now
        self.problem = ""
        if self.menu and self.access:
            self.show_status()
        else:
            self.send(self.status())

    def _request_photo(self, now, *, actor=None):
        if self._cleanup_in_progress():
            self._photo_refused("设备正在释放资源，请稍后重试。")
            return
        if isinstance(self.live, LanDemo):
            self._photo_refused("请先结束现场演示。")
            return
        if self._official_voice_busy() or self._official_requested:
            self._photo_refused("官方语音运行中，请先结束对话。")
            return
        if self.fault:
            self._photo_refused(self.status())
            return
        if not self._photo_allowed():
            if self.private:
                self.show_status()
            elif self.access:
                self._photo_refused(self._denied("回图"))
            elif self.watch is None:
                self._photo_refused("请先发送「开启值守」，等校准完成。")
            elif not getattr(self.watch, "reference", None):
                self._photo_refused(self.status() + "\n环境校准完成前不回图、不连线。")
            else:
                self._photo_refused("请在「权限设置」核对回图授权。首次授权需在松果 CAM 上完成。")
            return
        if self.photo is None:
            self._photo_refused("当前版本未启用拍照。")
            return
        if self.request is not None or now < self.next_photo:
            self._photo_refused("请稍后再申请新图。")
            return
        for summary in self.auto_events.snapshot():
            event = self.auto_events.get(summary["id"])
            if event is not None and event.recapture.status in ("waiting", "requested"):
                self.auto_events.cancel_recapture(event.id, reason="manual_photo",
                                                  now_ms=self._auto_wall_ms(),
                                                  round_id=self.auto_events.round_id)
                self._queue_auto_update(event.id)
        self.request = now
        self.request_id = uuid4().hex
        self.request_epoch = self.epoch
        self.request_grant = self.policy_version
        self.request_actor = actor or (self.access.binding[:12] if self.access else "")
        self.next_photo = now + PHOTO_INTERVAL_MS
        self._photo_open_ms = None
        self.last_photo = {}
        self._web_photo_state = "pending"
        self._web_photo_message = "正在采集新画面"
        self._web_notice = ""

    def toggle_photos(self):
        if self.access:
            raise PermissionError("use local policy")
        self.photos = not self.photos
        self.request = self.request_id = None
        self.epoch += 1

    def toggle_video(self):
        if self.access:
            raise PermissionError("use local policy")
        self.video = not self.video
        self.video_epoch += 1
        if self.live is not None and self._live_purpose(self.live) == "video":
            self.disconnect_view()

    # ----- main-loop stepping ------------------------------------------------

    def step(self, clock):
        now = clock()
        if self._close_cleanup_pending and self.fault:
            # Retry only teardown. Never clear a fault, restart hardware, or
            # take ownership of a replaced marker on a timer.
            if (self._cleanup_retry_at is not None
                    and time.monotonic() >= self._cleanup_retry_at
                    and self._lease_identity_valid()):
                self._cleanup_retry_at = None
                self._cleanup_retries += 1
                if self.metrics is not None:
                    self.metrics.count("resource_cleanup_retry")
                self.close()
            return
        if not self._enforce_lease_identity():
            return
        if self.security_console is not None:
            try:
                if self.private:
                    self.security_console.disconnect()
                else:
                    self.security_console.step(now)
            except Exception:
                pass
        self._poll_web(now)
        self._publish_tool_snapshot()
        self._sync_official_voice()
        self._sync_wake(now)
        try:
            self._sync_auto_voice()
            self._step_voice_repeats(now)
            self._drain_lan_recording(now)
            if self._recording_resources_active():
                self._step_recording(now)
                return
            if self.fault:
                return
            if self.private:
                return
            if self._auto_job is not None:
                self._step_auto_job(clock, now)
                return
            if self.inspection and self.inspection.job:
                self.inspection.step(self, clock)
                return
            if self.live is not None and self._live_ended(self.live):
                self._cleanup_live(notify=True)
            self._promote_pending_demo()
            if self.watch is not None:
                self._step_watch(clock)
                return
            purpose = self._live_purpose(self.live) if self.live is not None else None
            if purpose == "video":
                self._step_standby_video(clock)
                return
            if self._web_view:
                self._step_web_video(clock)
                return
            if purpose in ("speak", "talk") or self.request is not None:
                if self.request is not None:
                    self._step_standby_photo(clock)
                else:
                    self._release_lease_if_idle()
                return
            if self.owner is not None:
                self._close_camera()
            else:
                self._release_lease_if_idle()
        finally:
            self._publish_tool_snapshot()
            self._push_web_state(now)

    # ----- automatic MAP analysis: release, infer once, resume ----------------

    def _start_auto_job(self, event, jpeg, attempt, *, recapture=False,
                        safe_recapture=False):
        if (self._auto_job is not None or self.watch is None
                or self._official_voice_busy()
                or self._official_requested or self._cleanup_in_progress()
                or (self.inspection is not None and self.inspection.busy())):
            return False
        if not isinstance(jpeg, (bytes, bytearray)) or not jpeg:
            return False
        observed = event.recapture_observed_ms if recapture else event.observed_ms
        if safe_recapture:
            observed = event.safe_recapture_observed_ms
        job = {
            "event": event.id, "jpeg": bytes(jpeg), "attempt": attempt,
            "recapture": recapture, "safe_recapture": safe_recapture,
            "round": self.auto_events.round_id,
            "grant": self.policy_version, "epoch": self.epoch,
            "observed_ms": observed, "phase": "release",
            "deadline": time.monotonic() + 17.0, "cancelled": False,
            "result": None, "error": None, "worker": None, "done": False,
        }
        self._auto_job = job
        event.analysis_pending = True
        self._auto_paused = False
        if self.metrics is not None:
            try:
                self.metrics.count("auto_map_jobs")
            except Exception:
                pass
        return True

    def _release_for_auto_pause(self):
        ok = self._close_camera()
        if not ok:
            return False
        if not self._release_lease_force():
            return False
        return (self.owner is None and self.cam is None and self.lease_owner is None
                and not self.fault)

    @staticmethod
    def _auto_job_error(exc):
        name = type(exc).__name__
        if isinstance(exc, TimeoutError):
            return "模型超时", "failed", "timeout"
        if isinstance(exc, PermissionError):
            return "结果未知", "failed", "permission"
        if name == "VisualReplyError":
            return "输出超出约定范围", "failed", "invalid_response"
        if isinstance(exc, ValueError):
            return "结果无效", "failed", "invalid_response"
        return "结果未知", "unknown", "unknown"

    def _mark_auto_analysis_failure(self, job, uncertainty, status, detail):
        event = self.auto_events.get(job["event"])
        if event is None:
            return
        event.analysis_pending = False
        channel = self._auto_job_channel(job)
        fallback = {"candidate": "无法判断", "evidence": (),
                    "uncertainty": "", "extra_uncertainty": (uncertainty,)}
        try:
            if job.get("recapture"):
                self.auto_events.record_recapture_analysis(
                    event.id, fallback, round_id=job["round"],
                    attempt=job.get("attempt"), now_ms=self._auto_wall_ms())
            else:
                self.auto_events.record_analysis(
                    event.id, fallback, round_id=job["round"],
                    attempt=job.get("attempt"), now_ms=self._auto_wall_ms())
        except Exception:
            pass
        try:
            self.auto_events.mark_delivery(
                event.id, channel, status, detail, attempt=job.get("attempt"),
                round_id=job["round"])
        except Exception:
            pass
        self._archive_sync_event(event.id)

    def _mark_auto_delivery_skipped(self, job, detail):
        event = self.auto_events.get(job["event"]) if isinstance(job, dict) else None
        if event is None:
            return
        channel = self._auto_job_channel(job)
        try:
            self.auto_events.mark_delivery(
                event.id, channel, "skipped", detail,
                attempt=job.get("attempt"), round_id=job.get("round"))
        except Exception:
            pass
        self._archive_sync_event(event.id)

    def _auto_recovery_failed(self, job, reason="recovery_failed"):
        if self.owner is not None or self.cam is not None:
            self._close_camera()
        if self.lease_owner is not None:
            self._release_lease_force()
        self.watch = None
        self._auto_job = None
        self._auto_paused = False
        self._auto_recapture = None
        self.epoch += 1
        self.video_epoch += 1
        self.problem = "值守中断，请检查相机"
        if self.auto_grants is None:
            self.auto_policy = AutoPolicy()
        if self.announcer is not None:
            try:
                self.announcer.reset()
                self._wait_announcer()
            except Exception:
                pass
        if job is not None and job.get("voice_deferred"):
            event = self.auto_events.get(job["event"])
            if event is not None:
                self._auto_fire_voice(event, job.get("voice_allowed", True),
                                      job.get("voice_reason", ""))
        if job is not None:
            event = self.auto_events.get(job["event"])
            if event is not None:
                event.analysis_pending = False
                channel = self._auto_job_channel(job)
                if job.get("phase") == "analysis" and job.get("result") is None:
                    self._mark_auto_analysis_failure(job, "结果无效", "failed", reason)
                elif job.get("attempt") and event.deliveries.get(channel) is not None \
                        and event.deliveries[channel].status == "pending":
                    self._mark_auto_analysis_failure(job, "结果无效", "failed", reason)
                self._queue_auto_update(event.id)
        if self.metrics is not None:
            try:
                self.metrics.count("auto_recovery_failed")
            except Exception:
                pass
        if self.menu:
            self.show_status("值守中断，请检查相机。\n", patch=True)
        else:
            self.send("值守中断，请检查相机。")

    def _resume_auto_camera(self, now=None, job=None):
        if self.watch is None or self.private or self.fault:
            self._auto_job = None
            self._auto_paused = False
            return False
        if self.owner is not None and self.cam is not None:
            self._auto_paused = False
            return True
        try:
            self._open_camera(WATCH)
        except Exception:
            self._auto_recovery_failed(job, "camera_open_failed")
            return False
        try:
            sample = self._read_camera(WATCH)
        except Exception:
            self._auto_recovery_failed(job, "frame_read_failed")
            return False
        frame = getattr(sample, "frame", None)
        observed = getattr(frame, "observed_at_ms", None)
        now_ms = int(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else self._auto_wall_ms()
        # Camera open/read can take seconds on the board; validate the frame
        # against the wall clock after reading, not the clock from before the
        # release. Otherwise a fresh frame looks "from the future".
        check_ms = self._auto_wall_ms()
        if not isinstance(check_ms, int) or check_ms <= 0:
            check_ms = now_ms
        old_observed = int(job.get("observed_ms")) if job and isinstance(job.get("observed_ms"), int) else None
        if (frame is None or getattr(frame, "source_id", None) != self.source
                or type(observed) is not int or observed > check_ms
                or not (0 <= check_ms - observed < 2000)
                or (old_observed is not None and observed <= old_observed)):
            self._auto_recovery_failed(job, "frame_invalid")
            return False
        try:
            watch = EdgeWatch(self.source, self.cam)
            watch.feed(sample, getattr(sample, "boxes", ()), check_ms,
                       hazards=getattr(sample, "hazards", ()),
                       hazards_available=getattr(sample, "hazards_available", True))
        except Exception:
            self._auto_recovery_failed(job, "watch_start_failed")
            return False
        self.watch = watch
        self.started = check_ms
        self.pending_notice = False
        self._auto_paused = False
        self._auto_job = None
        self.video_epoch += 1
        if old_observed is not None:
            self.last_auto_gap_ms = max(0, observed - old_observed)
        if job is not None:
            if self.metrics is not None:
                try:
                    self.metrics.count("auto_recovery_ok")
                except Exception:
                    pass
            self._queue_auto_update(job["event"])
        return True

    def _step_auto_job(self, clock, now):
        job = self._auto_job
        if job is None:
            return
        if (job.get("cancelled") or self.auto_events.round_id != job["round"]
                or self.policy_version != job["grant"] or self.epoch != job["epoch"]
                or self.watch is None or self.private or self.fault
                or not (self.auto_policy.safe_recapture_enabled
                        if job.get("safe_recapture")
                        else self.auto_policy.recapture_map_enabled
                        if job.get("recapture")
                        else self.auto_policy.map_enabled)):
            self._auto_job = None
            self._auto_paused = False
            return
        if job["phase"] == "release":
            observed = job["observed_ms"]

            def fresh():
                return (type(observed) is int
                        and 0 <= self._auto_wall_ms() - observed <= self.auto_events.max_photo_age_ms)

            if not fresh():
                self._mark_auto_delivery_skipped(job, "frame_stale")
                self._auto_job = None
                self._auto_paused = False
                event = self.auto_events.get(job["event"])
                if event is not None:
                    event.analysis_pending = False
                    if job.get("voice_deferred"):
                        self._auto_fire_voice(event, job.get("voice_allowed", True),
                                              job.get("voice_reason", ""))
                    self._queue_auto_update(event.id)
                return
            if not self._release_for_auto_pause():
                self._auto_recovery_failed(job, "release_failed")
                return
            self._auto_paused = True
            job["phase"] = "analysis"
            job["paused_at"] = time.monotonic()
            job["deadline"] = time.monotonic() + 17.0

            def valid():
                return (self._auto_job is job and not job.get("cancelled")
                        and not self.private and not self.fault and self.watch is not None
                        and self.auto_events.round_id == job["round"]
                        and self.policy_version == job["grant"]
                        and self.epoch == job["epoch"]
                        and time.monotonic() < job["deadline"]
                        and 0 <= self._auto_wall_ms() - observed <= 17000
                        and (self.auto_policy.safe_recapture_enabled
                             if job.get("safe_recapture")
                             else self.auto_policy.recapture_map_enabled
                             if job.get("recapture")
                             else self.auto_policy.map_enabled))

            def analyze():
                try:
                    if not fresh() or not valid():
                        raise TimeoutError
                    result = self.auto_model.inspect_anomaly(job["jpeg"], valid)
                    if not valid():
                        raise TimeoutError
                    job["result"] = result
                except Exception as exc:
                    job["error"] = self._auto_job_error(exc)
                finally:
                    job["done"] = True

            worker = threading.Thread(target=analyze, name="edge-auto-map", daemon=True)
            job["worker"] = worker
            worker.start()
            return
        worker = job.get("worker")
        if worker is not None and worker.is_alive():
            if time.monotonic() >= job["deadline"]:
                job["cancelled"] = True
                self._mark_auto_analysis_failure(job, "模型超时", "failed", "timeout")
                self._auto_recovery_failed(job, "analysis_timeout")
            return
        self._finish_auto_analysis(job, clock, now)

    def _finish_auto_analysis(self, job, clock, now):
        if self._auto_job is not job:
            return
        event = self.auto_events.get(job["event"])
        if event is None:
            self._auto_job = None
            self._auto_paused = False
            self._resume_auto_camera(now, None)
            return
        event.analysis_pending = False
        result = job.get("result")
        error = job.get("error")
        now_ms = int(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else self._auto_wall_ms()
        observed = job.get("observed_ms")
        fresh = type(observed) is int and 0 <= now_ms - observed <= 17000
        channel = self._auto_job_channel(job)
        attempt = job.get("attempt")
        recorded = False
        if result is not None and fresh:
            try:
                if job.get("recapture"):
                    recorded = self.auto_events.record_recapture_analysis(
                        event.id, result, round_id=job["round"], attempt=attempt, now_ms=now_ms)
                else:
                    recorded = self.auto_events.record_analysis(
                        event.id, result, round_id=job["round"], attempt=attempt, now_ms=now_ms)
            except Exception:
                recorded = False
            if recorded:
                self.auto_events.mark_delivery(event.id, channel, "accepted", "observed",
                                               at=now_ms, attempt=attempt, round_id=job["round"])
            else:
                self._mark_auto_analysis_failure(job, "结果无效", "failed", "invalid_response")
        elif result is not None and not fresh:
            self._mark_auto_analysis_failure(job, "结果过期", "failed", "expired")
        elif error:
            uncertainty, status, detail = error
            self._mark_auto_analysis_failure(job, uncertainty, status, detail)
        else:
            self._mark_auto_analysis_failure(job, "结果无效", "failed", "invalid_response")
        if recorded and self.metrics is not None:
            try:
                self.metrics.count("auto_map_ok")
            except Exception:
                pass
        if job.get("voice_deferred"):
            self._auto_fire_voice(event, job.get("voice_allowed", True),
                                  job.get("voice_reason", ""))
        self._resume_auto_camera(now_ms, job)

    def _on_auto_recaptured(self, event_id, sample, now):
        event = self.auto_events.get(event_id)
        if event is None:
            return
        now_ms = self._auto_wall_ms()
        people = self._auto_people or self._auto_people_state(sample, getattr(sample, "boxes", ()))
        people_ok = bool(people.get("clear") and people.get("available")
                         and not people.get("person_candidate") and not people.get("boxes")
                         and not people.get("stable") and not people.get("obstructed"))
        other_task = bool(self.live is not None or self._web_view
                          or self.request is not None
                          or (self.inspection is not None and self.inspection.busy()))
        allowed = bool(
            people_ok and not other_task and self._recapture_to_feishu() and self._web_online()
            and event.recapture.status == "observed")
        if allowed:
            notice = self.auto_events.notice_recapture(
                event.id, now_ms,
                permitted=lambda eid=event.id: self._auto_event_permitted(eid, "recapture"),
                for_map=False, round_id=self.auto_events.round_id)
            if notice is not None:
                self._send_auto_notice(notice)
            else:
                self.auto_events.mark_delivery(event.id, "recapture", "skipped",
                                               "not_claimed", round_id=event.round_id)
        else:
            self.auto_events.mark_delivery(event.id, "recapture", "skipped", "denied",
                                           round_id=event.round_id)
        allowed = bool(
            people_ok and not other_task and self.auto_policy.recapture_map_enabled
            and self._auto_map_key_available() and self._web_online()
            and event.recapture.status == "observed")
        started = False
        if allowed and self.auto_model is not None:
            notice = self.auto_events.notice_recapture(
                event.id, now_ms,
                permitted=lambda eid=event.id: self._auto_event_permitted(eid, "recapture_map"),
                for_map=True, round_id=self.auto_events.round_id)
            if notice is not None:
                started = self._start_auto_job(event, notice.payload,
                                               notice.options.get("attempt"), recapture=True)
            if not started:
                self.auto_events.mark_delivery(event.id, "recapture_map", "skipped",
                                               "not_started", round_id=event.round_id)
        else:
            self.auto_events.mark_delivery(event.id, "recapture_map", "skipped",
                                           "denied", round_id=event.round_id)
        self._queue_auto_update(event.id)

    def _measure_voice_watch(self, detected):
        metrics = getattr(self, "metrics", None)
        phase = getattr(self, "_official_last_state", "idle")
        if metrics is None or phase not in ("starting", "active", "stopping"):
            return
        try:
            if phase == "active":
                metrics.count("o5_active_watch_samples")
            previous = self._assistant_detection_monotonic
            if previous is not None and detected > previous:
                metrics.observe("o5_watch_gap", (detected - previous) * 1000)
        except Exception:
            pass

    def _measure_watch_frame(self, sample):
        timings = getattr(sample, "timings", None)
        if self.metrics is None or not isinstance(timings, dict):
            return
        for key in ("read_ms", "detect_ms", "encode_ms", "stats_ms", "color_ms"):
            value = timings.get(key)
            if type(value) in (int, float) and 0 <= value < math.inf:
                self.metrics.observe("watch_" + key, value)

    def _step_watch(self, clock):
        try:
            sample = self._read_camera(WATCH)
        except Exception:
            self.close()
            self.problem = "取景中断，请检查设备"
            self.send("取景中断，已撤防。请检查设备。")
            return
        try:
            now = clock()
            ready = self.watch.reference is not None
            boxes = getattr(sample, "boxes", ())
            events = self.watch.feed(
                sample, boxes, now, hazards=getattr(sample, "hazards", ()),
                hazards_available=getattr(sample, "hazards_available", True))
        except Exception:
            self.close()
            self.problem = "取景中断，请检查设备"
            self.send("取景中断，已撤防。请检查设备。")
            return
        detection_monotonic = time.monotonic()
        self._measure_voice_watch(detection_monotonic)
        self._measure_watch_frame(sample)
        detection_wall_ms = int(self.wall_clock())
        self.count = (len(boxes) if self.detectors and self.detectors.people is not None
                      and getattr(sample, "people_available", True)
                      and "遮挡" not in self.watch.status
                      and (boxes or not getattr(sample, "person_candidate", False)) else None)
        self._assistant_people_available = self.count is not None
        self._assistant_hazards_available = (
            self.detectors is not None
            and getattr(self.detectors, "world", None) is not None
            and "遮挡" not in self.watch.status
            and getattr(sample, "hazards_available", True) is True)
        self._assistant_detection_wall_ms = detection_wall_ms
        self._assistant_detection_monotonic = detection_monotonic
        trigger_hint = ""
        if events:
            self.assistant_events.record(events, detection_wall_ms)
            observed = getattr(getattr(sample, "frame", None), "observed_at_ms", None)
            if type(observed) is int and 0 <= now - observed < 2000:
                self._recent_signals = studio_analysis.observe(
                    self._recent_signals, events, detection_monotonic - (now - observed) / 1000)
                trigger_hint = studio_analysis.assessment(self._recent_signals)
        scores = getattr(self.detectors, "last", None) if self.detectors else None
        self._auto_scores = dict(scores) if isinstance(scores, dict) else {}
        if hasattr(sample, "warm_fraction"):
            self._auto_scores["color"] = (sample.warm_fraction, sample.core_fraction, sample.warm_spread)
        if self.live is not None and not self._live_ended(self.live) and self._live_purpose(self.live) == "video":
            self.live.publish(sample.jpeg)
            self._drain_manual_alarm()
        if self._web_view_running():
            try:
                if self.web.offer_frame(sample.jpeg, getattr(getattr(sample, "frame", None), "observed_at_ms", 0)):
                    self._web_notice = ""
                    if self.metrics is not None:
                        self.metrics.count("web_frames_offered")
            except Exception:
                pass
        if self.request is not None:
            observed = getattr(getattr(sample, "frame", None), "observed_at_ms", 0)
            if observed > self.request:
                self._resolve_photo(sample, clock(), boxes, armed=True)
            elif now - self.request > PHOTO_BUDGET_MS:
                self._cancel_photo("拍照超时，未发送图片。")
        auto_event = None
        duplicate_fire = False
        if events and "fire" in events:
            if self.auto_policy.capture_enabled:
                auto_event = self._open_auto_fire(sample, now, boxes, trigger_hint=trigger_hint)
                if auto_event is None and self.auto_events.active("fire"):
                    duplicate_fire = True
            else:
                self._set_auto_block("capture_disabled")
                if self.auto_policy.voice_enabled:
                    frame_obs = getattr(getattr(sample, "frame", None), "observed_at_ms", 0)
                    self._auto_voice_offer(
                        f"{self.auto_events.round_id}:fire:{frame_obs}", "fire")
        self._archive_observe(sample, now, boxes, auto_event)
        self._advance_auto_events(sample, now, boxes)
        if events:
            stamp = time.strftime("%m-%d %H:%M:%S", time.gmtime(now / 1000 + 8 * 3600))
            names = "、".join(NAMES[e] for e in events)
            self.recent = stamp + "（北京时间） · " + names
            # Ordinary events are coalesced by group and limited by a cooldown
            # so low-confidence person flicker cannot flood text reminders.
            # Fire/smoke are never delayed; a queued fire card avoids a
            # duplicate text while still allowing a simultaneous other event.
            groups = {"person": "person", "more": "person", "less": "person",
                      "up": "light", "down": "light", "cover": "cover"}
            notify = []
            for kind in events:
                if kind in ("fire", "smoke"):
                    notify.append(kind)
                    continue
                group = groups.get(kind, kind)
                last = self._notice_last_ms.get(group)
                if last is not None and now - last < 15000:
                    continue
                self._notice_last_ms[group] = now
                notify.append(kind)
            if (auto_event is not None and auto_event.id in self._auto_codes) or duplicate_fire:
                notify = [kind for kind in notify if kind not in ("fire", "smoke")]
            if notify:
                stamp = time.strftime("%m-%d %H:%M:%S", time.gmtime(now / 1000 + 8 * 3600))
                names = "、".join(NAMES[e] for e in notify)
                detail = f"\n近两分钟 · {trigger_hint}。" if trigger_hint else ""
                self.send(f"{stamp}（北京时间） · {names}，请核实现场。{detail}")
            if self.announcer is not None and self.auto_policy.voice_enabled:
                frame_obs = getattr(getattr(sample, "frame", None), "observed_at_ms", 0)
                for kind in events:
                    if kind in ("smoke", "cover", "person", "more"):
                        key = f"{self.auto_events.round_id}:{kind}:{frame_obs}"
                        if self._auto_voice_offer(key, kind) and kind == "smoke":
                            self._voice_repeats["smoke:" + key] = {
                                "kind": "smoke", "base": key, "seq": 1,
                                "remaining": VOICE_REPEAT_COUNT,
                                "next_ms": now + VOICE_REPEAT_INTERVAL_MS,
                            }
        if not ready and self.watch.reference:
            self.show_status(patch=True)
        elif (not ready and not self.pending_notice
              and (events or now - self.started >= 30000)
              and self._auto_job is None
              and not self.auto_events.active("fire")):
            self.pending_notice = True
            self.show_status("环境待校准，光线变化检测暂未启用。\n", patch=True)

    def _step_standby_video(self, clock):
        live = self.live
        if live is None:
            return
        if isinstance(live, LanDemo) and (not live.available() or not self.access
                or not self.access.policy.web_enabled or not self._video_allowed()
                or (live.signer and not self._voice_allowed("喊话"))):
            self.disconnect_view()
            return
        if not self._live_claimed(live):
            if self.request is not None:
                self._step_standby_photo(clock)
            return
        if self.fault:
            return
        # A concurrent photo uses the next live frame. Reopening the sensor
        # twice can interrupt the stream and exceed the Android frame limit.
        profile = self._live_profile()
        try:
            self._open_camera(profile)
        except Exception as exc:
            self.disconnect_view()
            self.problem = ("相机有占用标记，请现场核查" if isinstance(exc, FileExistsError)
                            else "相机启动失败，请检查设备")
            self.send(self.problem + "。")
            return
        if not self._video_allowed():
            self._cleanup_live(notify=True)
            return
        try:
            sample = self._read_camera(profile)
        except Exception:
            self.disconnect_view()
            self.problem = "取景中断，请检查设备"
            self.send("取景中断，已结束查看。请检查设备。")
            return
        if isinstance(live, LanDemo):
            live.publish(sample.jpeg, profile.key)
        else:
            live.publish(sample.jpeg)
        self._drain_manual_alarm()
        if self.request is not None:
            now = clock()
            observed = getattr(getattr(sample, "frame", None), "observed_at_ms", 0)
            if observed > self.request:
                self._resolve_photo(sample, now, getattr(sample, "boxes", ()), armed=False)
            elif now - self.request > PHOTO_BUDGET_MS:
                self._cancel_photo("拍照超时，未发送图片。")

    def _step_web_video(self, clock):
        if not self._web_view_running():
            self._end_web_view("ended", from_server=True)
            return
        if not self._web_video_allowed():
            self._end_web_view("revoked", from_server=True)
            return
        profile = LIVE_HD
        try:
            self._open_camera(profile)
        except Exception as exc:
            self.problem = ("相机有占用标记，请现场核查" if isinstance(exc, FileExistsError)
                            else "相机启动失败，请检查设备")
            self._web_notice = self.problem
            self._end_web_view("revoked", from_server=True)
            return
        try:
            sample = self._read_camera(profile)
        except Exception:
            self.problem = "取景中断，请检查设备"
            self._web_notice = self.problem
            self._end_web_view("ended", from_server=True)
            if self.menu:
                self.send("取景中断，已结束查看。请检查设备。")
            return
        try:
            if self.web.offer_frame(sample.jpeg, getattr(getattr(sample, "frame", None), "observed_at_ms", 0)):
                self._web_notice = ""
                if self.metrics is not None:
                    self.metrics.count("web_frames_offered")
        except Exception:
            pass
        if self.request is not None:
            now = clock()
            observed = getattr(getattr(sample, "frame", None), "observed_at_ms", 0)
            if observed > self.request:
                self._resolve_photo(sample, now, getattr(sample, "boxes", ()), armed=False, temporary=False)
            elif now - self.request > PHOTO_BUDGET_MS:
                self._cancel_photo("拍照超时，未发送图片。")


def _uses_wifi(conn):
    # A USB, Ethernet or unidentifiable socket stays under SDK supervision.
    try:
        return conn.local_address[0] == wifi_address()
    except (AttributeError, IndexError, TypeError, OSError, ValueError, ImportError):
        return False


def _wifi_state(path=Path("/sys/class/net/wlan0/operstate")):
    try:
        state = path.read_bytes().strip()
    except OSError:
        return None
    return {b"up": "up", b"down": "down"}.get(state)


class Link:
    """Keep network work off the camera loop. Never replay across a disconnect."""
    def __init__(self, chat, agent=None, security_console=None, *, metrics=None):
        self.chat = chat
        self.metrics = metrics
        self._state_lock = threading.RLock()
        self._overloaded = False
        self._offline_since = None
        self._next_card_sweep = 0
        self.agent = agent
        self.security_console = security_console
        self.agent_results = Queue(8)
        self._agent_busy = False
        self._agent_lock = threading.Lock()
        self.output = None
        self.failed = False
        self.inbox = Queue(24)
        self.outbox = Queue(24)
        self.generation = 0
        self.last_send = ""
        self.phase = "正在加载飞书组件"
        self.reason = "loading"
        self._offline_cleaned = False
        self._failed_notices = []
        self.started = time.monotonic()
        self.sdk_ms = self.online_ms = None
        self.sent_menu = None
        self.sent_history = None
        self.status_message_id = None
        self.last_photo = {}
        self.event_cards = {}
        self._audio_lock = threading.Lock()
        self._audio_busy = False
        self._video_lock = threading.Lock()

    def connected(self):
        return bool(self.output and not self.failed and not self._overloaded
                    and self.output.is_connected())

    def _count(self, key):
        if self.metrics is not None:
            self.metrics.count(key)

    async def _watch_wifi(self, ws, conn, sleep):
        """Run on the SDK loop. Only the SDK may open the replacement socket."""
        if not _uses_wifi(conn):
            return
        first = previous = None
        while True:
            await sleep(1)
            if ws._conn is not conn or self.output.reconnecting or self.failed:
                return
            now = time.monotonic()
            if _wifi_state() != "down":
                first = previous = None
                continue
            if previous is None or now - previous > 2:
                first = now
            previous = now
            if now - first < 3:
                continue
            # Invalidate queued work before recv() wakes up. The SDK's
            # subsequent disconnect callback is idempotent for this epoch.
            self._disconnected()
            self._count("feishu_wifi_loss")
            ws.wifi_lost = True
            try:
                conn.transport.abort()
            except (AttributeError, RuntimeError, OSError):
                self._count("feishu_wifi_close_fallback")
                await conn.close()
            return

    def _disconnected(self):
        # The SDK first closes its socket, then announces reconnect. Mark
        # offline before awaiting that close, and invalidate only once.
        with self._state_lock:
            if self.output.reconnecting:
                return
            self.output.reconnecting = True
            self.output.disconnects += 1
            self._failed_notices.extend(self._discard_pending())
            self._offline_since = time.monotonic()
            self._count("feishu_outages")
            if self.reason == "online":
                self.reason, self.phase = "disconnected", "飞书掉线，正在重连"

    def _reconnected(self, at=None):
        with self._state_lock:
            self.output.reconnected_at = time.time_ns() // 1_000_000 if at is None else at
            if self._offline_since is not None and self.metrics is not None:
                self.metrics.observe("feishu_outage", (time.monotonic() - self._offline_since) * 1000)
            self._offline_since = None
            self._count("feishu_recoveries")
            self.output.reconnecting = False

    async def _recover_transport(self, retry, exhausted, sleep):
        # Keep the SDK's own retry policy. A finite retry budget can expire
        # inside its receive task while the foreground loop still runs.
        delay = 5
        while True:
            try:
                await retry()
                return
            except exhausted:
                self._count("feishu_retry_exhausted")
                self.phase, self.reason = "飞书掉线，正在重连", "retry_wait"
                await sleep(delay)
                delay = min(60, delay * 2)
            except Exception:
                self.failed = True
                self.reason, self.phase = "connect_failed", "飞书连接失败，请检查配置"
                raise

    def _overflow(self):
        # A lost message might have been a stop request. Fail closed for
        # this generation, without permanently disabling a healthy socket.
        self._overloaded = True
        self._count("feishu_queue_full")

    def _sweep_cards(self, now):
        with self._state_lock:
            for key, item in tuple(self.event_cards.items()):
                if item["expires"] <= now:
                    self.event_cards.pop(key, None)
            self._next_card_sweep = now + 30

    def receive(self, payload):
        with self._state_lock:
            if not self.connected():
                return False
            try:
                self.inbox.put_nowait((self.output.disconnects, payload))
                return True
            except Full:
                self._overflow()
        return False

    def receive_button(self, payload):
        # Fast UI hint only. The main loop still validates the complete event.
        event = payload["event"]
        value = event["action"].get("value")
        sent = self.sent_menu
        if isinstance(value, dict) and value.get("version") == DEVICE_VERSION:
            if not self.connected():
                return {"type": "warning", "content": "连接中断，请重新查询状态"}
            console = self.security_console
            if (console is None
                    or not console.quick_valid(payload, self.output.disconnects)):
                return {"type": "warning", "content": "设备卡片已失效，请在原私聊发送「设备安全」"}
            if not self.receive(payload):
                return {"type": "warning", "content": "连接中断，请重新查询状态"}
            return {"type": "info", "content": "请求已收到，请以私聊卡片更新为准"}
        if isinstance(value, dict) and value.get("version") == EVENT_VERSION:
            if not self.connected():
                return {"type": "warning", "content": "连接中断，请重新查询状态"}
            code = value.get("code")
            entry = self.event_cards.get(code) if isinstance(code, str) else None
            if (not isinstance(entry, dict) or entry.get("expires", 0) <= time.monotonic()
                    or value.get("event") != entry.get("event")
                    or event.get("context", {}).get("open_message_id") != entry.get("message_id")
                    or value.get("command") not in EVENT_ACTIONS):
                return {"type": "warning", "content": "事件卡片已失效，请查看最新卡片或发送「状态」"}
            if not self.receive(payload):
                return {"type": "warning", "content": "连接中断，请重新查询状态"}
            return {"type": "info", "content": "请求已收到，请以私聊回复为准"}
        if isinstance(value, dict) and value.get("version") == HISTORY_VERSION:
            if not self.connected():
                return {"type": "warning", "content": "连接中断，请重新查询状态"}
            history = self.sent_history
            command = value.get("command")
            record = value.get("record")
            if (not isinstance(history, SentHistory)
                    or history.generation != self.output.disconnects
                    or history.expires <= time.monotonic()
                    or command not in HISTORY_ACTIONS
                    or value.get("code") != history.code
                    or event.get("context", {}).get("open_message_id") != history.message_id
                    or (record not in history.records if command in ("查看", "上一条", "下一条")
                        else record != "")):
                return {"type": "warning", "content": "留证卡片已失效，请重新发送「查看留证」"}
            if not self.receive(payload):
                return {"type": "warning", "content": "连接中断，请重新查询状态"}
            return {"type": "info", "content": "请求已收到，请以私聊回复为准"}
        if (not self.connected() or not sent or sent.generation != self.output.disconnects
                or not isinstance(value, dict) or value.get("version") != sent.menu.version
                or not sent.matches(event["context"].get("open_message_id"),
                                    value.get("code"), value.get("command"))):
            return {"type": "warning", "content": "菜单已失效，请在原私聊发送「状态」"}
        if not self.receive(payload):
            return {"type": "warning", "content": "连接中断，请重新查询状态"}
        return {"type": "info", "content": "请求已收到，请以私聊回复为准"}

    def send(self, text):
        with self._state_lock:
            if not self.connected():
                return False
            try:
                self.outbox.put_nowait((self.output.disconnects, time.monotonic(), text))
                return True
            except Full:
                self._overflow()
        return False

    def notice(self, item):
        with self._state_lock:
            # Bound deferred notice settlement by the existing outbox capacity.
            if (isinstance(item, AutoNotice) and self._failed_notices
                    and len(self._failed_notices) + self.outbox.qsize()
                    >= self.outbox.maxsize):
                return False
            return self._enqueue_notice(item)

    def _enqueue_notice(self, item):
        if not self.connected():
            return False
        try:
            self.outbox.put_nowait((self.output.disconnects, time.monotonic(), item))
            return True
        except Full:
            pass
        if isinstance(item, AutoNotice) and item.kind == "photo":
            return False
        kept, dropped = [], []
        while True:
            try:
                entry = self.outbox.get_nowait()
            except Empty:
                break
            if not dropped and isinstance(entry[2], AutoNotice) and entry[2].kind == "photo":
                dropped.append(entry[2])
            else:
                kept.append(entry)
        for entry in kept:
            self.outbox.put_nowait(entry)
        for photo in dropped:
            options = photo.options if isinstance(photo.options, dict) else {}
            events = options.get("_events")
            if events is not None and options.get("channel"):
                try:
                    events.mark_delivery(
                        photo.event_id, options["channel"], "skipped", "queue_full",
                        attempt=options.get("attempt"), round_id=options.get("round_id"))
                except Exception:
                    pass
                _notice_archive_sync(options)
        try:
            self.outbox.put_nowait((self.output.disconnects, time.monotonic(), item))
            return True
        except Full:
            self._overflow()
            return False

    def photo(self, jpeg, permitted):
        if not self.connected():
            self.last_photo = {"status": "failed", "reason": "disconnected"}
            return
        self.last_photo = {"status": "pending"}
        if not self.send((jpeg, permitted)):
            self.last_photo = {"status": "failed", "reason": "queue_unavailable"}

    def video(self, chat_id, artifact, *, still_fresh):
        """Upload one already validated recording to the bound private chat.

        The controller invokes this from its own worker and never retries.
        Dynamic authorization is checked before reading, before upload and
        before sending the media message through the Feishu adapter.
        """
        generation = getattr(self.output, "disconnects", None)

        def fresh():
            try:
                return bool(self.connected() and still_fresh() is True
                            and generation == self.output.disconnects)
            except Exception:
                return False

        if chat_id != self.chat or not fresh() or getattr(artifact, "path", None) is None:
            return Receipt("failed")
        duration_ms = getattr(artifact, "duration_ms", None)
        size_bytes = getattr(artifact, "size_bytes", None)
        if (type(duration_ms) is not int or not 500 <= duration_ms <= 61000
                or type(size_bytes) is not int or not 0 < size_bytes <= 30 * 1024 * 1024):
            return Receipt("failed")
        try:
            path = Path(artifact.path)
            info = path.lstat()
            if path.is_symlink() or not path.is_file() or info.st_size != size_bytes:
                return Receipt("failed")
            data = path.read_bytes()
        except (OSError, ValueError):
            return Receipt("failed")
        if len(data) != size_bytes:
            del data
            return Receipt("failed")
        duration_seconds = max(1, min(60, (duration_ms + 999) // 1000))
        try:
            with self._video_lock:
                if not fresh():
                    return Receipt("failed")
                receipt = self.output.send_video(
                    self.chat, data, duration_seconds=duration_seconds,
                    still_fresh=fresh)
        except Exception:
            return Receipt("unknown")
        finally:
            del data
        status = getattr(receipt, "status", None)
        if status not in ("accepted", "failed", "unknown"):
            return Receipt("unknown")
        return receipt

    def _deliver_auto_notice(self, generation, valid, item):
        options = item.options if isinstance(item.options, dict) else {}
        events = options.get("_events")
        channel = options.get("channel")
        attempt = options.get("attempt")
        round_id = options.get("round_id")
        update = bool(options.get("update"))
        code = options.get("code")

        def mark(status, detail):
            if events is not None and channel and not update:
                try:
                    events.mark_delivery(item.event_id, channel, status, detail,
                                         attempt=attempt, round_id=round_id)
                except Exception:
                    pass
                _notice_archive_sync(options)

        if not valid() or not item.permitted():
            mark("skipped", "expired_or_revoked")
            return
        if item.kind == "text":
            receipt = self.output.send_text(self.chat, str(item.payload))
            mark(receipt.status, "platform_" + receipt.status)
            return
        if item.kind == "card":
            if update:
                entry = self.event_cards.get(code)
                if entry is not None:
                    if (entry["event"] != item.event_id or entry["generation"] != generation
                            or entry["expires"] <= time.monotonic()):
                        return
                    patch = getattr(self.output, "update_card", None)
                    if patch is not None:
                        receipt = patch(entry["message_id"], item.payload)
                        if receipt.status == "accepted":
                            return
                        if not valid() or not item.permitted():
                            return
                        if receipt.status == "unknown":
                            # The platform may already have applied the edit. Leave the
                            # original controls intact instead of creating duplicates.
                            self.output.send_text(self.chat, Monitor._card_plain(item.payload))
                            return
            receipt = self.output.send_card(self.chat, item.payload)
            if not valid() or not item.permitted():
                return
            if receipt.status == "accepted":
                if isinstance(code, str) and code and item.event_id:
                    with self._state_lock:
                        if not valid():
                            return
                        self.event_cards.pop(code, None)
                        if len(self.event_cards) >= 128:
                            self.event_cards.pop(next(iter(self.event_cards)))
                        self.event_cards[code] = {
                            "message_id": receipt.message_id, "event": item.event_id,
                            "generation": generation, "expires": time.monotonic() + 900,
                        }
                if events is not None and not update:
                    try:
                        events.mark_delivery(item.event_id, "feishu_text", "skipped",
                                             "card_preferred", round_id=round_id)
                    except Exception:
                        pass
                    _notice_archive_sync(options)
            else:
                fallback = Monitor._card_plain(item.payload) or "疑似火焰 · 待核实"
                fallback_receipt = self.output.send_text(self.chat, fallback)
                if events is not None and not update:
                    try:
                        events.mark_delivery(item.event_id, "feishu_text",
                                             fallback_receipt.status, "card_fallback",
                                             round_id=round_id)
                    except Exception:
                        pass
                    _notice_archive_sync(options)
            mark(receipt.status, "platform_" + receipt.status)
            return
        if item.kind == "photo":
            def still_fresh():
                return valid() and item.permitted()
            receipt = self.output.send_photo(self.chat, item.payload, still_fresh=still_fresh)
            if receipt.status == "accepted":
                mark("accepted", "platform_accepted")
            elif not still_fresh():
                mark("skipped", "expired_or_revoked")
            else:
                mark(receipt.status, "platform_" + receipt.status)

    def deliver(self):
        while True:
            generation, start, text = self.outbox.get()
            try:
                self.deliver_one(generation, start, text)
            except Exception:
                # A failed delivery may already have reached Feishu. Do not
                # retry it or let it silence later status requests.
                self.last_send = "unknown"
            finally:
                del text

    def deliver_one(self, generation, start, item):
        def valid():
            return (self.connected() and generation == self.output.disconnects
                    and time.monotonic() - start < 30)
        if (isinstance(item, DeviceCard)
                and self.security_console is not None
                and not self.security_console.card_is_current(item)):
            return
        if isinstance(item, AutoNotice):
            self._deliver_auto_notice(generation, valid, item)
            return
        if not valid():
            if isinstance(item, tuple):
                self.last_photo = {"status": "failed", "reason": "expired_or_disconnected"}
            elif (isinstance(item, DeviceCard)
                  and self.security_console is not None):
                self.security_console.mark_delivery(
                    item, generation, "unknown")
            return
        if isinstance(item, LanDemo):
            if not item.available() or not item.pin:
                return
            receipt = self.output.send_card(self.chat, item.card())
            if receipt.status != "accepted":
                item.stop()
        elif isinstance(item, LanProbe):
            if not item.active():
                return
            receipt = self.output.send_card(self.chat, item.card())
            if receipt.status == "failed" and valid() and item.active():
                receipt = self.output.send_text(self.chat, "【局域网测试】卡片发送失败。"
                                                "同一 Wi-Fi 下可点开测试页，核对编号 " + item.number
                                                + "。请勿转发。\n" + item.url)
        elif isinstance(item, Menu):
            code = secrets.token_urlsafe(16)
            card = item.card(code)
            receipt = None
            if item.view_phase:
                # Browser claim and close arrive asynchronously. Only patch a
                # menu that still owns this invitation on this connection.
                previous = self.sent_menu
                if (not previous or previous.generation != generation
                        or not previous.message_id or previous.message_id != self.status_message_id
                        or item.view_key is None or previous.menu.view_key is not item.view_key
                        or previous.menu.view_phase == "ended"):
                    return
                try:
                    updated = self.output.update_card(previous.message_id, card)
                except Exception:
                    self.last_send = "unknown"
                    return
                self.last_send = getattr(updated, "status", "unknown")
                if (getattr(updated, "status", None) == "accepted" and valid()
                        and self.sent_menu is previous):
                    self.sent_menu = SentMenu(item, previous.message_id, code, generation,
                                              time.monotonic() + 900)
                return
            if (item.patch and item.version in ("edge-v2", "edge-v3")
                    and self.status_message_id
                    and callable(getattr(self.output, "update_card", None))):
                updated = self.output.update_card(self.status_message_id, card)
                if not valid():
                    return
                if getattr(updated, "status", None) == "accepted":
                    receipt = updated
            if receipt is None:
                receipt = self.output.send_card(self.chat, card)
                if not valid():
                    return
                if (receipt.status == "accepted" and item.version in ("edge-v2", "edge-v3")
                        and isinstance(receipt.message_id, str) and receipt.message_id):
                    self.status_message_id = receipt.message_id
            if receipt.status == "accepted" and valid():
                if item.version in ("edge-v2", "edge-v3") and self.security_console is not None:
                    self.security_console.dismiss()
                self.sent_menu = SentMenu(item, receipt.message_id or self.status_message_id, code, generation,
                                          item.deadline or time.monotonic()+900)
                self.sent_history = None
            elif receipt.status == "failed" and valid():
                fallback = ("\n卡片未送达，同意请发「确认巡检 " + item.confirmation + "」"
                            if item.confirmation else "\n可发送「" + "」「".join(item.actions) + "」")
                receipt = self.output.send_text(self.chat, "【松果独立值守】" + item.summary + fallback)
        elif isinstance(item, HistoryCard):
            code = secrets.token_urlsafe(16)
            card = item.card(code)
            receipt = None
            if (item.patch and self.status_message_id
                    and callable(getattr(self.output, "update_card", None))):
                updated = self.output.update_card(self.status_message_id, card)
                if not valid():
                    return
                if getattr(updated, "status", None) == "accepted":
                    receipt = updated
                elif getattr(updated, "status", None) == "unknown":
                    self.output.send_text(
                        self.chat,
                        "【松果独立值守】留证卡片刷新未确认，请重新发送「查看留证」。")
                    return
            if receipt is None:
                receipt = self.output.send_card(self.chat, card)
                if not valid():
                    return
                if (receipt.status == "accepted" and isinstance(receipt.message_id, str)
                        and receipt.message_id):
                    self.status_message_id = receipt.message_id
            if receipt.status == "accepted" and valid():
                message_id = receipt.message_id or self.status_message_id
                if isinstance(message_id, str) and message_id:
                    if self.security_console is not None:
                        self.security_console.dismiss()
                    self.sent_history = SentHistory(
                        item, message_id, code, generation,
                        item.deadline or time.monotonic() + 900)
                    self.sent_menu = None
            elif receipt.status == "failed" and valid():
                receipt = self.output.send_text(self.chat, "【松果独立值守】" + item.summary)
        elif isinstance(item, DeviceCard):
            card = device_card(item.view, code=item.code, revision=item.revision)
            console = self.security_console
            if item.view.kind == "expired":
                # Passive cleanup must never create another message, even on
                # a failed or indeterminate PATCH. Do not recall the shared menu.
                if console is None:
                    return
                status = "failed"
                try:
                    update = getattr(self.output, "update_card", None)
                    if item.patch and item.message_id and callable(update) and console.card_is_current(item):
                        status = getattr(update(item.message_id, card), "status", "unknown")
                except Exception:
                    status = "unknown"
                finally:
                    console.mark_delivery(item, generation, status)
                return
            receipt = None
            patched = False
            if (item.patch and item.message_id
                    and callable(getattr(self.output, "update_card", None))):
                updated = self.output.update_card(item.message_id, card)
                if not valid():
                    return
                if getattr(updated, "status", None) == "accepted":
                    receipt = updated
                    patched = True
                elif getattr(updated, "status", None) == "unknown":
                    self.output.send_text(
                        self.chat,
                        "【设备安全】卡片刷新未确认，请重新发送「设备安全」。")
                    if console is not None:
                        console.mark_delivery(item, generation, "unknown")
                    return
            if receipt is None:
                receipt = self.output.send_card(self.chat, card)
                if not valid():
                    return
            resolved_id = (receipt.message_id
                           or (item.message_id if patched else ""))
            if (receipt.status == "accepted" and valid()
                    and isinstance(resolved_id, str) and resolved_id):
                if console is not None and console.card_is_current(item):
                    self.sent_menu = self.sent_history = None
                    self.status_message_id = resolved_id
                    console.mark_delivery(
                        item, generation, "accepted", resolved_id)
            else:
                status = ("unknown" if receipt.status == "accepted"
                          else receipt.status)
                if console is not None:
                    console.mark_delivery(item, generation, status)
                if status in ("failed", "unknown") and valid():
                    self.output.send_text(
                        self.chat,
                        "【设备安全】卡片发送或刷新未确认，"
                        "请重新发送「设备安全」。")
        elif isinstance(item, tuple):
            jpeg, permitted = item
            began = time.monotonic()
            receipt = self.output.send_photo(self.chat, jpeg, still_fresh=lambda: valid() and permitted())
            self.last_photo = dict(status=receipt.status, delivery_ms=round((time.monotonic() - began) * 1000, 1))
            del jpeg
            if receipt.status != "accepted" and valid():
                self.send("图片发送未确认，请检查权限。未重发。")
        else:
            receipt = self.output.send_text(self.chat, "【松果独立值守】" + item)
        self.last_send = receipt.status

    def _connect(self, config):
        # The 1.9.0 SDK retries silently. Surface only a stage and error class,
        # never connection URLs, request headers, payloads or exception text.
        import lark_oapi as lark
        import asyncio
        from lark_oapi.api.im import v1 as im
        from lark_oapi.ws.exception import ServerUnreachableException
        from spiderman.notifications.feishu_sdk import _event_handler, _output

        self.sdk_ms = round((time.monotonic() - self.started) * 1000)

        logging.getLogger("Lark").disabled = True
        link = self

        class Socket(lark.ws.Client):
            wifi_task = None
            wifi_lost = False

            async def _disconnect(self):
                link._disconnected()
                if self.wifi_task is not None:
                    self.wifi_task.cancel()
                    self.wifi_task = None
                await super()._disconnect()

            async def _try_connect(self, cnt):
                # Give Wi-Fi a chance to return before consuming an SDK
                # retry. Never block the camera loop or change SDK backoff.
                if self.wifi_lost:
                    self.wifi_lost = False
                    for _ in range(30):
                        if _wifi_state() != "down":
                            break
                        await asyncio.sleep(1)
                return await super()._try_connect(cnt)

            async def _reconnect(self):
                if self._reconnect_count == 0:
                    link.failed = True
                    link.phase, link.reason = "飞书重连已禁用", "reconnect_disabled"
                    return
                await link._recover_transport(
                    super()._reconnect, ServerUnreachableException, asyncio.sleep)

            def _get_conn_url(self):
                link.stage = "auth"
                url = super()._get_conn_url()
                link.stage = "socket"
                return url

            async def _connect(self):
                link.phase, link.reason = "正在连接飞书", "connecting"
                link.stage = "init"
                try:
                    await super()._connect()
                except Exception as exc:
                    link.reason = failure_code(link.stage, exc)
                    link.phase = {"init": "飞书初始化异常", "auth": "飞书接入请求失败",
                                  "socket": "飞书长连接失败"}[link.stage] + "，正在重试"
                    raise
                if link.online_ms is None:
                    link.online_ms = round((time.monotonic() - link.started) * 1000)
                link.reason = "online"
                link.phase = "正在恢复飞书连接"
                self.wifi_task = asyncio.create_task(link._watch_wifi(self, self._conn, asyncio.sleep))

        handler = _event_handler(lark, self.receive, on_button=self.receive_button)
        client = (lark.Client.builder().app_id(config["app_id"]).app_secret(config["secret"])
                  .domain(lark.FEISHU_DOMAIN).timeout(15).log_level(lark.LogLevel.CRITICAL).build())
        socket = Socket(config["app_id"], config["secret"], domain=lark.FEISHU_DOMAIN,
                        log_level=lark.LogLevel.CRITICAL, event_handler=handler)
        self.output = _output(client, im)
        self.output.is_connected = lambda: not self.output.reconnecting and socket._conn is not None
        socket.on_reconnecting, socket.on_reconnected = self._disconnected, self._reconnected
        socket.start()

    def start(self, config):
        self.started = time.monotonic()

        def connect():
            try:
                self._connect(config)
            except Exception as exc:
                if self.reason in ("loading", "connecting"):
                    self.reason = failure_code(self.reason, exc)
            finally:
                self.failed = True

        for target in (connect, self.deliver):
            threading.Thread(target=target, daemon=True).start()

    def _discard_pending(self):
        # Called under the producer lock. No network retries or old media
        # references should survive until the next successful connection.
        notices = []
        for queue in (self.inbox, self.outbox, self.agent_results):
            while True:
                try:
                    entry = queue.get_nowait()
                    if queue is self.outbox and isinstance(entry[2], AutoNotice):
                        notices.append(entry)
                except Empty:
                    break
        return notices

    def _sync_connection(self, monitor, now):
        with self._state_lock:
            discarded, self._failed_notices = self._failed_notices, []
            overflow = self._overloaded
            if overflow:
                self.output.disconnects += 1
                self.output.reconnected_at = max(self.output.reconnected_at, now)
            online = self.connected()
            changed = self.output and self.generation != self.output.disconnects
            if changed:
                self.generation = self.output.disconnects
            cleanup = overflow or (changed and online) or (not online and not self._offline_cleaned)
            if changed or cleanup:
                self.event_cards.clear()
                self.sent_menu = self.sent_history = self.status_message_id = None
                if not online:
                    discarded.extend(self._discard_pending())
                if self.last_photo.get("status") == "pending":
                    self.last_photo = {"status": "failed", "reason": "disconnected"}
            self._offline_cleaned = not online
        # Never hold the producer lock during resource teardown.
        for generation, _, item in discarded:
            self._deliver_auto_notice(generation, lambda: False, item)
        if cleanup:
            if self.security_console is not None:
                try:
                    self.security_console.disconnect()
                except Exception:
                    self._count("feishu_console_cleanup_failed")
            monitor.close()
        if overflow:
            with self._state_lock:
                self._overloaded = False
        return online

    def poll(self, commands, monitor, now):
        online = self._sync_connection(monitor, now)
        if isinstance(commands, Commands) and not commands._audio_updates.empty():
            commands.flush_audio()
        if not online:
            return
        if time.monotonic() >= self._next_card_sweep:
            self._sweep_cards(time.monotonic())
        if self.security_console is not None:
            self.security_console.connect_generation(self.generation)
        self._drain_agent(monitor, now, commands)
        try:
            generation, payload = self.inbox.get_nowait()
        except Empty:
            return
        try:
            self._process_command(commands, monitor, now, generation, payload)
        except sqlite3.Error:
            # Lost ordering/deduplication can conceal an emergency stop.
            # Invalidate the entire backlog before accepting fresh commands.
            self._count("feishu_store_failed")
            with self._state_lock:
                self._overloaded = True
            self._sync_connection(monitor, now)
            self.send("指令记录异常，已请求停止。请核对设备状态。")

    def _process_command(self, commands, monitor, now, generation, payload):
        if self.connected() and self.generation == generation == self.output.disconnects:
            commands.started = max(commands.started, self.output.reconnected_at)
            sent = self.sent_menu
            audio = commands.take_audio(payload, now)
            if audio is not None:
                with self._audio_lock:
                    if self._audio_busy:
                        commands.mark_audio(audio[0], "busy")
                        self.send("上一条语音还在播放，请稍后再发。")
                    else:
                        self._audio_busy = True
                        try:
                            threading.Thread(
                                target=self._deliver_audio,
                                args=(monitor, commands, audio, generation),
                                name="edge-feishu-voice", daemon=True).start()
                        except (RuntimeError, OSError):
                            self._audio_busy = False
                            commands.mark_audio(audio[0], "failed")
                            self._count("feishu_worker_failed")
                            self.send("设备忙，语音未播放。")
                return
            text = commands.take(payload, now, epoch=monitor.menu_epoch,
                                 sent=sent if sent and sent.generation == generation else None,
                                 event_cards=self.event_cards,
                                 history=(self.sent_history
                                          if self.sent_history
                                          and self.sent_history.generation == generation
                                          else None),
                                 device_binding=(
                                     self.security_console.binding_for_generation(generation)
                                     if self.security_console is not None else None))
            if not self.connected() or self.output.disconnects != generation:
                return
            header = payload.get("header") if isinstance(payload, dict) else None
            from_card = (isinstance(header, dict)
                         and header.get("event_type") == "card.action.trigger")
            if isinstance(text, EventCommand):
                monitor.handle_event_command(text.command, text.event_id,
                                             commands.scope.actor, now)
            elif isinstance(text, HistoryCommand):
                monitor.handle_history_command(text.command, text.record_id, now)
            elif text == "设备安全" and self.security_console is not None and not monitor.private:
                self.security_console.open(sent.message_id if from_card and sent else self.status_message_id)
            elif isinstance(text, SecurityCommand):
                if monitor.private:
                    if self.security_console is not None:
                        self.security_console.disconnect()
                    return
                if self.security_console is not None and text.command == "返回菜单":
                    self.security_console.dismiss()
                    monitor.show_status(patch=True)
                elif self.security_console is not None:
                    self.security_console.handle(
                        text.command, text.device_id, now=now)
            elif text is REFRESH_MENU:
                monitor.show_status("状态或授权已变化，未执行原操作。\n", patch=from_card)
            elif text:
                if monitor.is_builtin_command(text):
                    monitor.command(text, now, actor=commands.scope.actor,
                                    at=commands.last_at, from_card=from_card)
                elif self.agent is not None:
                    self._submit_natural_language(text, monitor, commands, now)
                else:
                    monitor.command(text, now, actor=commands.scope.actor,
                                    at=commands.last_at, from_card=from_card)

    def _drain_agent(self, monitor, now, commands):
        while True:
            try:
                generation, action = self.agent_results.get_nowait()
            except Empty:
                break
            if (not self.connected() or generation != self.generation
                    or generation != self.output.disconnects):
                continue
            monitor.run_agent_action(action, now, actor=commands.scope.actor)

    def _submit_natural_language(self, text, monitor, commands, now):
        if monitor.private or monitor.fault:
            monitor.command(text, now, actor=commands.scope.actor, at=commands.last_at)
            return
        with self._agent_lock:
            if self._agent_busy:
                self.send("上一条自然语言指令还在处理，请稍等。")
                return
            self._agent_busy = True
        generation = self.generation
        try:
            context = monitor.agent_context()
            threading.Thread(target=self._plan_agent, args=(text, context, generation),
                             name="edge-natural-language", daemon=True).start()
        except (RuntimeError, OSError):
            with self._agent_lock:
                self._agent_busy = False
            self._count("feishu_worker_failed")
            self.send("设备忙，自然语言指令未执行。")

    def _plan_agent(self, text, context, generation):
        try:
            action = self.agent.plan(text, context)
        except Exception:
            action = AgentAction("unknown", {})
        try:
            self.agent_results.put_nowait((generation, action))
        except Full:
            pass
        finally:
            with self._agent_lock:
                self._agent_busy = False

    def _deliver_audio(self, monitor, commands, item, generation):
        key, mid, created, file_key, duration, expires = item
        status = "failed"
        def current():
            return self.connected() and self.output.disconnects == generation

        try:
            if not current() or not callable(getattr(self.output, "download_audio", None)):
                status = "offline"
            else:
                data = self.output.download_audio(mid, file_key)
                if not current():
                    status = "offline"
                    return
                pcm = decode_voice(data, duration)
                if not current():
                    status = "offline"
                    return
                status = monitor.play_voice_message(pcm, created, expires, current=current)
                if status not in ("played", "denied", "expired", "busy", "unsupported"):
                    status = "failed"
        except Exception:
            status = "failed"
        finally:
            commands.mark_audio(key, status)
            with self._audio_lock:
                self._audio_busy = False
            if not current():
                pass
            elif status == "played":
                self.send("语音消息已播放。")
            elif status in ("denied", "busy"):
                self.send("语音消息未播放：请先授权喊话、结束现场查看/自动分析后再试。")
            elif status == "expired":
                self.send("语音消息已过期，未播放。")
            elif status == "unsupported":
                self.send("当前设备未启用语音播放。")

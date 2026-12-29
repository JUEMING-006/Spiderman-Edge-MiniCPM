"""Compact touch UI for the native 640x480 PineaCAM screen.

The legacy Panel remains the compatibility and test fallback. This panel
keeps the same command zones and authorization semantics while giving the
idle screen a low-clutter pet view and grouped settings pages.
"""
from pathlib import Path
import time

from PIL import Image, ImageDraw, ImageFont

if __package__:
    from .auto_policy import AutoPolicy
    from .panel import Panel
else:
    from auto_policy import AutoPolicy
    from panel import Panel


W, H = 640, 480
BG = "#06101f"
CARD = "#10263d"
CARD_DIM = "#0b1b2e"
CYAN = "#73e9ff"
GREEN = "#5be7c1"
MUTED = "#9bb6cd"
WHITE = "#eff8ff"
AMBER = "#ffc878"
RED = "#ff9e91"
ANIMATION_INTERVAL = 0.30
ANIMATION_DEGRADED_INTERVAL = 0.85
ANIMATION_SLOW_BUDGET = 0.14
ANIMATION_HARD_BUDGET = 0.55
ANIMATION_RESUME_DELAY = 1.2
MOTION_BOXES = ((58, 78, 92, 112), (386, 66, 420, 100),
                (560, 288, 590, 318), (474, 196, 538, 274),
                (490, 270, 622, 398))

CATEGORIES = (
    ("cat_wake", "小巡与显示", "唤醒与提示", "sound", "#73e9ff"),
    ("cat_remote", "远程访问", "回图 · 视频 · 网页", "video", "#9eb8ff"),
    ("cat_voice", "远程语音", "喊话 · 现场回话", "mic", "#c5a6ff"),
    ("cat_auto", "自动巡检", "抓拍 · 分析 · 复拍", "shield", "#5be7c1"),
    ("cat_alert", "提醒与留证", "补采 · 警告 · 记录", "clip", "#ffc878"),
    ("cat_preset", "复拍与预设", "复拍分析 · 标准预设", "gear", "#73e9ff"),
)


class PetPanel(Panel):
    """Native-size pet interface with the existing Panel command protocol."""

    logical_w, logical_h = W, H

    def __init__(self, screen, image, *, asset_dir=None, animation_enabled=False,
                 save_animation=None):
        super().__init__(screen, image, legacy_fonts=False)
        self.logical_w, self.logical_h = W, H
        self.page = 0
        self._pet_fonts = {}
        self._asset_dir = Path(asset_dir) if asset_dir is not None else None
        self._background = self._load_background()
        self._canvas = None
        self._motion_patches = tuple(
            (box, self._background.crop(box)) for box in MOTION_BOXES)
        self._animation_frame = 0
        self._animation_at = None
        self.animation_enabled = bool(animation_enabled)
        self.animation_draft = self.animation_enabled
        self._save_animation = save_animation
        self._animation_slow = 0
        self._animation_hard_slow = 0
        self._animation_degraded = False
        self._animation_suspended = False
        self._animation_error = False
        self._link = None
        self._resume = 0
        self._notice = ""
        self._preset_loaded = False

    def _close_settings(self):
        super()._close_settings()
        self.page = 0
        self.animation_draft = self.animation_enabled

    def _font(self, size):
        font = self._pet_fonts.get(size)
        if font is None:
            for path in ("/maixapp/share/font/sans.ttf",
                         "C:/Windows/Fonts/msyh.ttc",
                         "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except OSError:
                    continue
            else:
                font = ImageFont.load_default()
            self._pet_fonts[size] = font
        return font

    def _load_background(self):
        if self._asset_dir is not None:
            path = self._asset_dir / "pet_bg.jpg"
            try:
                if not path.is_symlink() and path.stat().st_size <= 32768:
                    with Image.open(path, formats=("JPEG",)) as photo:
                        if photo.size == (W, H) and photo.mode == "RGB":
                            return photo.copy()
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
        frame = Image.new("RGB", (W, H), BG)
        draw = ImageDraw.Draw(frame)
        for y in range(0, H, 8):
            depth = int(18 + 28 * (1 - abs(y - 235) / 300))
            draw.rectangle((0, y, W, y + 8), fill=(4, 12 + depth // 5, 22 + depth))
        for x in range(0, W, 64):
            draw.line((x, 72, x + 120, H), fill="#0b2035", width=1)
        draw.ellipse((92, 108, 548, 382), fill="#0a2440", outline="#174b70", width=2)
        draw.polygon(((120, 226), (52, 158), (86, 242), (42, 294), (126, 270)),
                     fill="#0c3555")
        draw.ellipse((410, 136, 566, 284), fill="#0c2d4b", outline="#236783", width=2)
        draw.polygon(((256, 282), (190, 370), (294, 312)), fill="#103e5e")
        draw.ellipse((488, 196, 508, 216), fill=CYAN)
        draw.arc((154, 144, 510, 360), 195, 342, fill="#3fc7ed", width=5)
        draw.arc((188, 170, 468, 336), 20, 152, fill="#247da8", width=3)
        draw.ellipse((530, 324, 616, 410), outline="#1a6687", width=2)
        draw.ellipse((548, 342, 598, 392), outline="#2ca5c7", width=2)
        return frame

    def _round(self, draw, box, radius, fill, outline=None, width=1):
        try:
            draw.rounded_rectangle(box, radius=radius, fill=fill,
                                   outline=outline, width=width)
        except (AttributeError, TypeError):
            draw.rectangle(box, fill=fill, outline=outline, width=width)

    def _label(self, draw, xy, text, size, fill=WHITE, anchor="mm"):
        draw.text(xy, text, font=self._font(size), fill=fill, anchor=anchor)

    @staticmethod
    def _fault_mode(monitor):
        if getattr(monitor, "_wake_resource_fault", False):
            return "语音资源异常"
        problem = getattr(monitor, "problem", "")
        if isinstance(problem, str):
            if problem.startswith("语音资源释放异常"):
                return "语音资源异常"
            if problem.startswith("运行占用标记"):
                return "运行占用异常"
            if problem.startswith("相机释放异常"):
                return "相机释放异常"
        return "设备资源异常"

    def _status(self, link, monitor):
        online = link.connected()
        phase = getattr(link, "phase", "") or ""
        if "加载" in phase:
            state = "加载飞书"
        elif "连接" in phase or "启动" in phase:
            state = "连接中"
        else:
            state = "正在准备"
        if online:
            state = "飞书在线"
        if getattr(link, "failed", False):
            state = "连接失败"
        if online and getattr(link, "last_send", "") in ("failed", "unknown"):
            state = "飞书发送异常"
        mode = "未设防"
        live = getattr(monitor, "live", None)
        watching = bool(live and getattr(live, "grant", None) and live.grant.active())
        purpose = getattr(live, "purpose", "video") if live is not None else None
        if not isinstance(purpose, str):
            purpose = "video"
        if getattr(monitor, "fault", None):
            mode = self._fault_mode(monitor)
        elif getattr(monitor, "private", False):
            mode = "隐私模式"
        elif getattr(monitor, "watch", None):
            ready = getattr(getattr(monitor, "watch", None), "reference", None) is not None
            mode = "已设防" if ready else "值守中 · 待校准"
            if getattr(monitor, "_auto_job", None) is not None:
                mode = "自动分析中"
            if watching:
                mode = "已设防" if ready else "待校准"
                mode += " · 查看中" if purpose == "video" else " · 通话中"
        elif live is not None:
            mode = "视频查看" if purpose == "video" else "语音通话"
        elif getattr(monitor, "request", None) is not None:
            mode = "待机拍照中"
        count = "人数 —" if getattr(monitor, "count", None) is None else f"约 {monitor.count} 人"
        can_talk = False
        flags = getattr(live, "flags", "") if live is not None else ""
        if (live is not None and watching and isinstance(flags, str) and "S" in flags
                and purpose in ("video", "talk")):
            can_talk = True
        auto_policy = getattr(monitor, "auto_policy", None)
        auto_voice = bool(auto_policy and getattr(auto_policy, "voice", False))
        auto_voice_paused = bool(auto_policy and getattr(auto_policy, "voice_paused", False))
        wake = {}
        if callable(getattr(monitor, "wake_view", None)):
            try:
                wake = monitor.wake_view() or {}
            except Exception:
                wake = {}
        return dict(online=online, state=state, mode=mode, count=count, live=live,
                    watching=watching, purpose=purpose, can_talk=can_talk,
                    auto_voice=auto_voice, auto_voice_paused=auto_voice_paused,
                    wake=wake, policy=getattr(getattr(monitor, "access", None), "policy", None))

    def _draw_top(self, draw, status):
        accent = GREEN if status["online"] else AMBER
        draw.ellipse((24, 27, 38, 41), fill=accent)
        self._label(draw, (48, 34), status["state"], 18, WHITE, "lm")
        self._label(draw, (188, 34), status["mode"], 18, MUTED, "lm")
        if status.get("settings"):
            self._round(draw, (536, 8, 628, 64), 18, "#132d46", "#31516a")
            self._label(draw, (582, 36), "设置", 21, CYAN)

    def _draw_pet_home(self, draw, monitor, status):
        self._draw_top(draw, status)
        wake = status["wake"]
        state = wake.get("state")
        label = {"recording": "请说话 · 6 秒内", "speaking": "正在播音",
                 "answering": "正在查询", "recognizing": "正在识别",
                 "error": "语音异常", "paused": "唤醒暂停", "disabled": "唤醒已关闭",
                 "unavailable": "语音不可用", "failed": "语音异常"}.get(state, "语音准备中")
        if status["ask"]:
            label = "轻点小巡提问"
        elif not status["online"]:
            label = "等待飞书连接"
        official = status.get("official")
        if official is not None:
            if status["ask"]:
                label = "点按对话"
            elif official.get("state") in ("unavailable", "fault"):
                label = "语音暂不可用"
        if status["note"]:
            self._round(draw, (18, 74, 622, 120), 15, CARD_DIM)
            self._label(draw, (320, 97), status["note"], 19, AMBER)
        self._round(draw, (191, 374, 449, 436), 31, "#102b44", "#2d7894")
        self._label(draw, (320, 405), label, 24, CYAN if status["ask"] else WHITE)
        self._draw_privacy_button(draw)
        self._label(draw, (320, 458), "长按顶部 1 秒退出", 16, MUTED)

    def _draw_idle_motion(self, draw, phase):
        """Small pre-bounded overlays; the 30 KiB still image is decoded once."""
        colors = ("#1f7796", "#37b7d8", "#72e9ff", "#37b7d8")
        highlight = "#d6fbff" if phase in (1, 2) else "#9af3ff"
        for index, (x, y) in enumerate(((74, 94), (404, 82), (574, 302))):
            glow = colors[(phase + index) % len(colors)]
            radius = 2 if (phase + index) % 4 else 4
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=glow)
        radius = 12 + phase * 3
        draw.ellipse((502 - radius, 233 - radius, 502 + radius, 233 + radius),
                     outline=colors[phase], width=2)
        inner = 4 + (phase % 2)
        draw.ellipse((502 - inner, 233 - inner, 502 + inner, 233 + inner), fill=highlight)
        draw.line((514, 240, 530 + phase * 4, 292 + phase * 4),
                  fill=colors[phase], width=2)
        draw.line((516, 238, 548 + phase * 3, 304 + phase * 4),
                  fill=colors[(phase + 1) % 4], width=1)
        for offset in (0, 12):
            ring = 12 + phase * 9 + offset
            draw.ellipse((555 - ring, 337 - ring // 2, 555 + ring, 337 + ring // 2),
                         outline=colors[(phase + offset // 12) % 4], width=2)
        x, y = ((555, 303), (589, 337), (555, 371), (521, 337))[phase]
        draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=highlight)

    def _draw_privacy_button(self, draw, monitor=None):
        private = bool(monitor and getattr(monitor, "private", False))
        self._round(draw, (18, 356, 92, 432), 37, "#10263d", "#2d526d")
        self._label(draw, (55, 394), "解除" if private else "隐私", 18, MUTED)

    def _draw_busy(self, draw, monitor, status):
        self._draw_top(draw, status)
        self._round(draw, (20, 76, 620, 158), 20, CARD_DIM, "#25425a")
        self._label(draw, (40, 102), status["activity"], 23, WHITE, "lm")
        if monitor.watch:
            self._label(draw, (596, 102), status["count"], 20, CYAN, "rm")
        self._label(draw, (40, 136), status["note"] or "长按顶部 1 秒退出", 18, MUTED, "lm")
        official = status.get("official")
        if official is not None and (status.get("ask") or monitor.watch
                                     or official.get("state") != "idle"):
            state = official.get("state")
            label = {
                "starting": "取消启动",
                "active": "结束对话",
                "stopping": "正在结束",
                "idle": "点按对话" if status.get("ask") else "对话暂不可用",
            }.get(state, "语音暂不可用")
            active = state in ("starting", "active") or status.get("ask")
            self._round(draw, (188, 202, 452, 252), 25,
                        "#17384e" if active else CARD_DIM,
                        "#2b718a" if active else "#31516a")
            self._label(draw, (320, 227), label, 21,
                        CYAN if active else MUTED)
        self._draw_privacy_button(draw)
        for zone, box, label in status["actions"]:
            x, y, right, bottom = box
            stop = zone in ("end", "disarm")
            self._round(draw, box, 24, "#512631" if stop else "#17384e", "#884957" if stop else "#2b718a")
            self._label(draw, ((x+right)//2, (y+bottom)//2), label, 21, "#ffd0c8" if stop else WHITE)

    def _draw_private(self, draw, status):
        self._draw_top(draw, status)
        self._round(draw, (186, 112, 454, 330), 40, CARD_DIM, "#31516a")
        self._label(draw, (320, 184), "隐私模式", 36, WHITE)
        self._label(draw, (320, 240), status["note"][:12] or "相机与语音已暂停", 18, MUTED)
        self._round(draw, (160, 372, 480, 440), 34, "#4d2a32", "#8a3c4b")
        self._label(draw, (320, 406), "长按 2 秒解除", 24, "#ffd0c8")

    def _snapshot(self, monitor):
        status = self._status(self._link, monitor)
        official = self._official_voice(monitor)
        official_state = (official.get("state") if official is not None
                          else "idle")
        live = status["live"]
        web = getattr(monitor, "_web_view", False)
        recording = getattr(monitor, "_recording_resources_active", lambda: False)()
        checking = getattr(monitor, "inspection", None)
        processing = (getattr(monitor, "_auto_job", None) is not None
                      or (checking is not None and checking.busy()))
        occupied = bool(monitor.watch or live is not None or monitor.request is not None
                        or web or recording or processing or getattr(monitor, "cam", None) is not None)
        note = (getattr(monitor.access, "error", "") or getattr(monitor, "problem", "")
                or getattr(getattr(monitor, "auto_grants", None), "error", ""))
        if not note and getattr(getattr(monitor, "detectors", None), "errors", None):
            note = "部分检测不可用，请检查模型"
        if not note and monitor.watch and getattr(monitor.watch, "reference", None) is None:
            note = getattr(monitor.watch, "reason", "")
        if not note and official is not None and official.get("notice"):
            note = official["notice"]
        if self.down and self.down[0] == "exit":
            note = "松手取消退出"
        activity = "正在处理"
        actions = []
        if monitor.watch:
            activity = "现场值守"
            actions.append(("disarm", "撤防"))
        if live is not None:
            direction = getattr(getattr(live, "talk", None), "direction", "")
            video = status["purpose"] == "video"
            activity = "正在查看" if video else "语音通话"
            if not status["watching"]:
                activity = "等待手机连接"
            elif getattr(live, "listening", False) or direction == "site":
                activity = "麦克风采音中"
            elif getattr(live, "speaking", False) or direction == "phone":
                activity = "正在播放手机语音"
            actions.append(("end", "结束查看" if video else "结束通话"))
            if status["can_talk"] and not recording:
                actions.append(("talk", "按住回话"))
        elif web or monitor.request is not None or processing and not monitor.watch:
            activity = "网页查看中" if web else "正在采集" if monitor.request is not None else "巡检中"
            actions.append(("end", "全部停止"))
        if monitor.watch and status["auto_voice"]:
            actions.append(("mute_auto", "恢复播报" if status["auto_voice_paused"] else "静音"))
        if recording:
            activity = "录像处理中" if getattr(monitor, "_recording_worker", None) else "录像中 · 含声音"
            if live is None:
                actions = [("end", "全部停止")]
        if monitor.fault:
            activity = "资源释放异常，请退出检查"
        elif official_state in ("starting", "active", "stopping"):
            activity = ("值守 · 对话中" if monitor.watch and official_state == "active"
                        else "官方语音连接中" if official_state == "starting"
                        else "官方语音对话中" if official_state == "active"
                        else "正在结束官方语音")
        width = min(270, 510 // max(1, len(actions)))
        start = 365 - len(actions) * width // 2
        zones = tuple((zone, (start+i*width+3, 368, start+(i+1)*width-3, 440), label)
                      for i, (zone, label) in enumerate(actions))
        ready = not (occupied or monitor.private or monitor.fault)
        legacy_ask = (
            ready and status["online"] and status["wake"].get("enabled")
            and status["wake"].get("state") == "idle"
            and not getattr(monitor, "_wake_input_blocked", lambda: False)()
        )
        if official is None:
            ask = legacy_ask
        elif official.get("can_toggle"):
            ask = True
        else:
            ask = bool(official.get("fallback") and legacy_ask)
        busy = (occupied or bool(monitor.fault)
                or official_state in ("starting", "active", "stopping"))
        status.update(
            busy=busy, activity=activity, note=str(note)[:28],
            actions=zones, ask=bool(ask), official=official,
            official_state=official_state,
            settings=bool(
                ready and official_state not in ("starting", "active", "stopping")
            ),
        )
        return status

    @staticmethod
    def _official_voice(monitor):
        view = getattr(monitor, "pet_voice_view", None)
        if not callable(view):
            return None
        try:
            raw = view()
        except Exception:
            return {
                "configured": True, "available": False, "fallback": False,
                "state": "unavailable", "can_toggle": False,
                "notice_code": "unavailable", "notice": "官方语音暂不可用",
            }
        if not isinstance(raw, dict) or raw.get("configured") is not True:
            return None
        state = raw.get("state")
        if state not in ("idle", "starting", "active", "stopping", "fault",
                         "failed", "timeout", "unavailable"):
            state = "unavailable"
        return {
            "configured": True,
            "available": bool(raw.get("available")),
            "fallback": bool(raw.get("fallback", False)),
            "state": state,
            "can_toggle": bool(raw.get("can_toggle")),
            "notice_code": str(raw.get("notice_code", ""))[:32],
            "notice": str(raw.get("notice", ""))[:32],
        }

    def show(self, link, monitor, now=None):
        self._link = link
        status = self._snapshot(monitor)
        if self.draft is not None:
            if status["settings"]:
                self._resume = None
                started = time.monotonic()
                changed = self.settings()
                if changed and getattr(monitor, "metrics", None):
                    monitor.metrics.observe("pet_settings_frame", (time.monotonic() - started) * 1000)
                return
            self._close_settings()
            self.down = (None, now)
        key = ("pet", status["state"], status["online"], status["mode"], status["activity"],
               status["count"] if monitor.watch else None, status["note"], status["actions"],
               status["busy"], monitor.private, status["ask"], status["wake"].get("state"),
               status.get("official_state"), (
                   status["official"].get("can_toggle")
                   if status.get("official") is not None else None
               ), (
                   status["official"].get("notice_code")
                   if status.get("official") is not None else None
               ))
        idle = (self.animation_enabled and not self._animation_suspended and now is not None
                and status["settings"] and status["online"] and not status["note"]
                and status["wake"].get("state") in ("idle", "disabled")
                and status.get("official_state", "idle") == "idle"
                and not getattr(monitor, "_wake_input_blocked", lambda: False)()
                and not getattr(link, "_audio_busy", False))
        if not idle:
            self._resume = None
        elif self._resume is None:
            self._resume = now + ANIMATION_RESUME_DELAY
        animate = idle and now >= self._resume
        same_state = self.last == key
        interval = (ANIMATION_DEGRADED_INTERVAL if self._animation_degraded
                    else ANIMATION_INTERVAL)
        if same_state:
            if not animate or (self._animation_at is not None
                               and now - self._animation_at < interval):
                return
            self._animation_frame = (self._animation_frame + 1) % 4
        else:
            self._animation_frame = 0
        self._animation_at = now if animate else None
        started = time.monotonic() if animate else None
        if self._canvas is None:
            self._canvas = self._background.copy()
        frame = self._canvas
        draw = ImageDraw.Draw(frame)
        if same_state:
            for box, patch in self._motion_patches:
                frame.paste(patch, box[:2])
        else:
            frame.paste(self._background)
            if monitor.private:
                self._draw_private(draw, status)
            elif status["busy"]:
                self._draw_busy(draw, monitor, status)
            else:
                self._draw_pet_home(draw, monitor, status)
        if animate:
            self._draw_idle_motion(draw, self._animation_frame)
        self.display(frame)
        self.last = key
        if started is not None:
            elapsed = time.monotonic() - started
            if elapsed > ANIMATION_HARD_BUDGET:
                self._animation_hard_slow += 1
                self._animation_slow = 0
                if self._animation_hard_slow >= 2:
                    self._animation_suspended = True
            else:
                self._animation_hard_slow = 0
                if elapsed > ANIMATION_SLOW_BUDGET:
                    self._animation_slow += 1
                    if self._animation_slow >= 2:
                        self._animation_degraded = True
                        self._animation_slow = 0
                else:
                    self._animation_slow = 0
            if getattr(monitor, "metrics", None):
                monitor.metrics.observe("pet_frame", elapsed * 1000)

    def touch(self, monitor, point, now):
        # A tap must begin and end on the pet. Moving out cancels until release.
        if self.draft is not None and self._link is not None and not self._snapshot(monitor)["settings"]:
            self._close_settings()
            self.down = (None, now)
        pending = self.down and self.down[0] == "ask"
        result = super().touch(monitor, point, now)
        if not point[2] and pending and self.draft is None:
            snapshot = self._snapshot(monitor)
            if snapshot["ask"]:
                if snapshot.get("official") is not None:
                    toggle = getattr(monitor, "pet_voice_toggle", None)
                    if callable(toggle):
                        toggle()
                else:
                    monitor.ask_local()
        return result

    def _category_hit(self, x, y):
        for index, (zone, _title, _sub, _icon, _color) in enumerate(CATEGORIES):
            col, row = index % 2, index // 2
            left = 28 + col * 304
            top = 88 + row * 120
            if left <= x <= left + 276 and top <= y <= top + 108:
                return zone
        return None

    def hit(self, monitor, x, y):
        if self.draft is not None:
            if 18 <= x <= 116 and 14 <= y <= 62:
                return "back"
            if not self.page:
                return self._category_hit(x, y)
            if 420 <= y <= 470:
                if 24 <= x <= 300:
                    return "cancel"
                if 340 <= x <= 616 and (self.page != 6 or self._preset_loaded):
                    return "save"
            if self.page == 6:
                if 24 <= x <= 616 and 282 <= y <= 344:
                    return "recapture_map"
                if 24 <= x <= 320 and 190 <= y <= 250:
                    return "auto_preset"
            elif 24 <= x <= 616:
                index, offset = divmod(int(y) - 88, 72)
                rows = self._rows()
                if 0 <= index < len(rows) and offset <= 62:
                    return rows[index][0]
            return None
        if y < 72 and x < 530:
            return "exit"
        if monitor.private:
            return "unlock" if 160 <= x <= 480 and 372 <= y <= 440 else None
        if 18 <= x <= 92 and 356 <= y <= 432:
            return "privacy"
        if self._link is None:
            return None
        status = self._snapshot(monitor)
        if status["settings"] and 536 <= x <= 628 and 8 <= y <= 64:
            return "settings"
        for zone, (l, t, r, b), _ in status["actions"]:
            if l <= x <= r and t <= y <= b:
                return zone
        if status["busy"]:
            if status["ask"] and 188 <= x <= 452 and 202 <= y <= 252:
                return "ask"
            return None
        if status["ask"] and (35 <= x <= 520 and 82 <= y <= 349
                              or 191 <= x <= 449 and 374 <= y <= 436):
            return "ask"
        return None

    def tap(self, monitor, zone):
        if zone == "ask":
            return  # committed on release
        if zone in ("back", "cancel"):
            if zone == "back" and self.page:
                self.tap(monitor, "settings")
            else:
                self._close_settings()
            return
        if zone == "settings":
            self._notice = ""
            self._animation_error = False
            self._preset_loaded = False
            self.page = 0
            self.animation_draft = self.animation_enabled
            return super().tap(monitor, zone)
        if zone and zone.startswith("cat_") and self.draft is not None:
            self.tap(monitor, "settings")
            self.page = {"cat_wake": 5, "cat_remote": 1, "cat_voice": 2,
                         "cat_auto": 3, "cat_alert": 4, "cat_preset": 6}[zone]
            self.auto_page = self.page in (3, 4, 6)
            if self.auto_page:
                self.auto_draft = monitor.auto_policy
            self._original = monitor.access.policy, monitor.auto_policy
            return
        if zone == "动态效果" and self.page == 5:
            self.animation_draft = not self.animation_draft
            self._animation_error = False
            return
        if zone == "auto_preset" and self.page == 6:
            self._notice = "已载入，保存后长期生效"
        if zone in ("auto_preset", "recapture_map") and self.page == 6:
            self._preset_loaded = True
        if zone == "save":
            if self.draft is None or not self.page or (self.page == 6 and not self._preset_loaded):
                return
            if ((self._link is not None and not self._snapshot(monitor)["settings"])
                    or monitor.private or monitor.watch or monitor.live is not None
                    or monitor.request is not None or monitor.fault
                    or self._original != (monitor.access.policy, monitor.auto_policy)):
                self._close_settings()
                return
            if self.page == 5:
                if self.animation_draft != self.animation_enabled:
                    if self._save_animation and not self._save_animation(self.animation_draft):
                        self._animation_error = True
                        return
                    self.animation_enabled = self.animation_draft
                    self._animation_suspended = False
                    self._animation_degraded = False
                    self._animation_slow = 0
                    self._animation_hard_slow = 0
                    self._animation_at = None
                elif self.animation_enabled and (self._animation_degraded
                                                or self._animation_suspended):
                    # Saving the same enabled choice retries the measured budget.
                    self._animation_suspended = False
                    self._animation_degraded = False
                    self._animation_slow = 0
                    self._animation_hard_slow = 0
                    self._animation_at = None
                if self.wake != bool(getattr(monitor.wake_access, "enabled", False)):
                    if not monitor.save_wake_access(self.wake):
                        self._notice = "唤醒授权未保存，请检查设备"
                        return
                self._close_settings()
                return
            if not self.auto_page:
                policy = monitor.access.policy.local(
                    tuple(k for k in ("回图", "连线", "喊话", "现场回话") if k in self.draft),
                    self.standby, self.web)
                if policy != monitor.access.policy:
                    monitor.save_policy(policy)
                self._close_settings()
                return
        super().tap(monitor, zone)

    def settings(self):
        if self.draft is None:
            return
        key = ("pet-settings", self.page, frozenset(self.draft), self.standby,
               self.web, self.wake, self.auto_draft, self.animation_draft,
               self._notice, self._animation_error, self._preset_loaded,
               self._animation_degraded, self._animation_suspended)
        if self.last == key:
            return False
        self.last = key
        if self._canvas is None:
            self._canvas = Image.new("RGB", (W, H), BG)
        frame = self._canvas
        draw = ImageDraw.Draw(frame)
        draw.rectangle((0, 0, W, H), fill=BG)
        if self.page == 0:
            self._draw_settings_home(draw)
        else:
            self._draw_settings_page(draw)
        self.display(frame)
        return True

    def _draw_settings_home(self, draw):
        self._round(draw, (18, 14, 116, 62), 18, "#17384e", "#31516a")
        self._label(draw, (67, 38), "返回", 19, WHITE)
        self._label(draw, (320, 38), "设置", 29, WHITE)
        self._label(draw, (320, 74), "按使用场景分组，修改后点保存", 16, MUTED)
        for index, (zone, title, sub, _icon, color) in enumerate(CATEGORIES):
            col, row = index % 2, index // 2
            left, top = 28 + col * 304, 88 + row * 120
            self._round(draw, (left, top, left + 276, top + 108), 22, "#102a42", "#2d526d")
            self._round(draw, (left + 18, top + 18, left + 54, top + 54), 18, "#173c58")
            self._label(draw, (left + 36, top + 36), title[:1], 20, color)
            self._label(draw, (left + 70, top + 34), title, 23, WHITE, "lm")
            self._label(draw, (left + 70, top + 70), sub, 16, MUTED, "lm")
        self._label(draw, (320, 460), "返回放弃修改 · 保存后重启仍有效", 14, MUTED)

    def _row(self, draw, top, title, sub, active, blocked=False, height=62):
        fill = CARD if not blocked else CARD_DIM
        self._round(draw, (24, top, 616, top + height - 8), 17, fill, "#203b52")
        self._label(draw, (44, top + 21), title, 21, WHITE if not blocked else "#71879a", "lm")
        if sub:
            self._label(draw, (44, top + 44), sub, 14, MUTED if not blocked else "#71879a", "lm")
        state = "已关闭" if blocked else ("开启" if active else "关闭")
        self._label(draw, (500, top + 27), state, 17,
                    GREEN if active and not blocked else MUTED, "rm")
        self._round(draw, (520, top + 12, 580, top + 44), 16,
                    "#1a7d96" if active and not blocked else "#263d53")
        knob = 558 if active and not blocked else 530
        draw.ellipse((knob, top + 16, knob + 24, top + 40), fill=WHITE if active and not blocked else "#9bb6cd")

    def _draw_settings_page(self, draw):
        title = {1: "远程访问", 2: "远程语音", 3: "自动巡检", 4: "提醒与留证",
                 5: "小巡与显示", 6: "复拍与预设"}.get(self.page, "设置")
        self._round(draw, (18, 14, 116, 62), 18, "#17384e", "#31516a")
        self._label(draw, (67, 38), "返回", 19, WHITE)
        self._label(draw, (320, 38), title, 28, WHITE)
        if self.page == 6:
            for i, line in enumerate(("抓拍、飞书发图、复拍与安全补采",
                                      "首图与复拍图上传 MAP，可能计费",
                                      "开启本地留证和留图，关闭语音警告")):
                self._label(draw, (36, 92+i*32), line, 20, AMBER if i == 1 else WHITE, "lm")
            self._round(draw, (24, 190, 320, 250), 22, "#1b5960", "#3c9ca8")
            self._label(draw, (172, 220), "载入标准预设", 21, CYAN)
            self._row(draw, 282, "复拍再分析", "需复拍和自动分析 · 上传 MAP 可能计费",
                      self._auto("recapture_map"), height=70)
        else:
            for i, (key, name, sub) in enumerate(self._rows()):
                active = (self._auto(key) if self.auto_page else
                          {"待机使用": self.standby, "网页入口": self.web,
                           "小巡唤醒": self.wake, "动态效果": self.animation_draft}.get(key, key in self.draft))
                blocked = key == "现场回话" and "喊话" not in self.draft
                self._row(draw, 88+i*72, name, sub, active, blocked, height=70)
        notice = self._notice
        if self._animation_error:
            notice = "显示偏好保存失败，请检查设备"
        elif not notice and self._animation_suspended:
            notice = "设备较慢，动态效果已暂停"
        elif not notice and self._animation_degraded:
            notice = "设备较慢，动态效果已自动降速"
        if self.auto_page and self._original[1].retain_images_enabled and not self.auto_draft.retain_images_enabled:
            notice = "保存将清除已有留证预览"
        self._label(draw, (320, 391), notice or "保存后重启仍有效", 18, AMBER if notice else MUTED)
        self._round(draw, (24, 420, 300, 470), 18, "#17384e", "#31516a")
        enabled = self.page != 6 or self._preset_loaded
        self._round(draw, (340, 420, 616, 470), 18, "#1b5960" if enabled else CARD_DIM)
        self._label(draw, (162, 445), "取消", 20, MUTED)
        self._label(draw, (478, 445), "保存", 20, CYAN if enabled else MUTED)

    def _rows(self):
        return {
            1: (("回图", "拍照回图", "无人静物发至绑定私聊"),
                ("连线", "视频连线", "允许手机查看现场"),
                ("待机使用", "待机使用", "未设防和等待校准期间可用"),
                ("网页入口", "网页入口", "通过飞书网页查看和控制")),
            2: (("喊话", "喊话", "播放手机语音"),
                ("现场回话", "现场回话", "需喊话授权 · 允许手机收听和带声录像")),
            3: (("capture", "事件抓拍", "异常时采集画面"),
                ("feishu", "自动发图", "抓拍图发至绑定飞书私聊"),
                ("map", "自动分析", "抓拍图上传 MAP，可能计费"),
                ("recapture", "自动复拍", "复拍图按已有授权发送")),
            4: (("safe_recapture", "安全补采", "满足条件后补采，上传 MAP 可能计费"),
                ("voice", "语音警告", "在设备上播报警告"),
                ("record", "事件留证", "在本地记录事件信息"),
                ("retain_images", "本地留图", "需开启留证 · 关闭会清除预览")),
            5: (("小巡唤醒", "小巡唤醒和播音", "开启麦克风，部分问句可能送 MAP 计费"),
                ("动态效果", "动态效果", self._animation_subtitle())),
        }[self.page]

    def _animation_subtitle(self):
        if self._animation_suspended:
            return "设备较慢 · 已暂停"
        if self._animation_degraded:
            return "设备较慢 · 已自动降速"
        return "空闲时显示呼吸光效和水波"

    def _auto(self, name):
        draft = self.auto_draft if self.auto_draft is not None else AutoPolicy()
        return bool(getattr(draft, name, False))

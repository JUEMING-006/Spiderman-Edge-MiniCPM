"""Local authorizations and status. No private chat or camera content on the display."""
import time
from PIL import Image, ImageDraw, ImageFont
if __package__:
    from .auto_policy import AutoPolicy
else:
    from auto_policy import AutoPolicy


MINT, MUTED, BG, CARD = "#61dfbe", "#b5c5d5", "#0d1620", "#192939"
FEATURES = ("回图", "连线", "喊话", "现场回话")
ROWS = (
    ("回图   无人静物照片", "回图"),
    ("连线   实时视频", "连线"),
    ("喊话   含独立语音喊话", "喊话"),
    ("现场回话 现场按住才采音", "现场回话"),
    ("待机使用 含等待校准期间", "待机使用"),
    ("网页入口 飞书内网页查看/控制", "网页入口"),
    ("小巡唤醒和播音 · 文本可能送 MAP 计费", "小巡唤醒"),
)
ROW_TOP, ROW_STEP, ROW_HEIGHT = 48, 25, 23
AUTO_ROWS = (
    ("事件抓拍", "capture"),
    ("自动发飞书", "feishu"),
    ("自动传 MAP", "map"),
    ("自动复拍", "recapture"),
    ("复拍再传 MAP", "recapture_map"),
    ("安全补采", "safe_recapture"),
    ("语音警告", "voice"),
    ("事件留证", "record"),
    ("本地留图", "retain_images"),
)
AUTO_ROW_TOP, AUTO_ROW_STEP, AUTO_ROW_HEIGHT = 40, 21, 20
AUTO_FIELDS = tuple(name for _, name in AUTO_ROWS)
AUTO_SCOPE = "保存后长期有效，重启仍保留"
AUTO_BUTTON = (344, 10, 464, 46)
PRESET_BUTTON = (324, 8, 468, 42)
BACK_BUTTON = (12, 8, 96, 44)


class Panel:
    def __init__(self, screen, image, *, legacy_fonts=True):
        self.screen, self.image = screen, image
        self.w, self.h = screen.width(), screen.height()
        self.logical_w, self.logical_h = 480, 320
        self.down = self.last = self.draft = None
        self.auto_page = False
        self.auto_draft = None
        self.standby = False
        self.web = False
        self.wake = False
        self.fonts = {}
        for size in ((12, 16, 20, 24, 34) if legacy_fonts else ()):
            try:
                font = ImageFont.truetype("/maixapp/share/font/sans.ttf", size)
            except OSError:
                font = ImageFont.load_default()
            self.fonts[size] = font

    def _close_settings(self):
        self.draft = None
        self.auto_page = False
        self.auto_draft = None

    def hit(self, monitor, x, y):
        if self.draft is not None:
            if self.auto_page:
                if (BACK_BUTTON[0] <= x <= BACK_BUTTON[2]
                        and BACK_BUTTON[1] <= y <= BACK_BUTTON[3]):
                    return "back"
                if (PRESET_BUTTON[0] <= x <= PRESET_BUTTON[2]
                        and PRESET_BUTTON[1] <= y <= PRESET_BUTTON[3]):
                    return "auto_preset"
                if (AUTO_ROW_TOP <= y < AUTO_ROW_TOP + len(AUTO_ROWS) * AUTO_ROW_STEP
                        and 16 <= x <= 464):
                    index = int((y - AUTO_ROW_TOP) // AUTO_ROW_STEP)
                    if 0 <= index < len(AUTO_ROWS):
                        return AUTO_ROWS[index][1]
                    return None
            else:
                if (AUTO_BUTTON[0] <= x <= AUTO_BUTTON[2]
                        and AUTO_BUTTON[1] <= y <= AUTO_BUTTON[3]):
                    return "auto"
                if ROW_TOP <= y < ROW_TOP + len(ROWS) * ROW_STEP and 16 <= x <= 464:
                    index = int((y - ROW_TOP) // ROW_STEP)
                    if 0 <= index < len(ROWS):
                        return ROWS[index][1]
                    return None
            if 239 <= y <= 306:
                return "cancel" if x < 222 else "save" if x > 246 else None
        elif y < 90:
            return "exit"
        elif 213 <= y <= 291:
            if 18 <= x <= 156:
                if monitor.watch:
                    return "disarm"
                if monitor.live is not None or monitor.request is not None:
                    return "end"
                return "settings"
            if 169 <= x <= 307:
                return "unlock" if monitor.private else "privacy"
            if 320 <= x <= 458:
                if monitor.live:
                    return "talk"
                ap = getattr(monitor, "auto_policy", None)
                if monitor.watch and ap is not None and getattr(ap, "voice", False):
                    return "mute_auto"
                if self.can_ask(monitor):
                    return "ask"

    @staticmethod
    def can_ask(monitor):
        if (monitor.private or monitor.watch or monitor.live or monitor.request is not None
                or not callable(getattr(monitor, "wake_view", None))):
            return False
        return monitor.wake_view().get("state") == "idle"

    def tap(self, monitor, zone):
        if zone == "privacy":
            monitor.local_privacy()
        elif zone == "ask":
            monitor.ask_local()
        elif zone == "disarm":
            monitor.close()
        elif zone == "end":
            now = int(time.time() * 1000)
            if monitor.live is not None:
                monitor.command("结束查看" if getattr(monitor.live, "purpose", "video") == "video"
                                else "结束通话", now)
            else:
                monitor.command("全部停止", now)
        elif zone == "settings":
            policy = monitor.access.policy if monitor.access else None
            self.draft = set(policy.allowed) if policy else set()
            self.standby = bool(policy.standby) if policy else False
            self.web = bool(policy.web) if policy else False
            wake_access = getattr(monitor, "wake_access", None)
            self.wake = bool(getattr(wake_access, "enabled", False))
            self.auto_page = False
            self.auto_draft = None
        elif zone == "auto":
            if self.draft is not None and not self.auto_page:
                if self.auto_draft is None:
                    self.auto_draft = monitor.auto_policy
                self.auto_page = True
        elif zone == "mute_auto":
            toggle = getattr(monitor, "local_toggle_auto_voice", None)
            if callable(toggle):
                toggle()
        elif zone == "back":
            if self.draft is not None and self.auto_page:
                self.auto_page = False
        elif zone == "auto_preset":
            if self.draft is not None and self.auto_page:
                self.auto_draft = AutoPolicy.standard()
        elif zone == "cancel":
            if self.auto_page:
                self.auto_draft = None
                self.auto_page = False
            else:
                self._close_settings()
        elif zone == "save":
            if self.auto_page:
                if self.draft is not None and not monitor.watch:
                    draft = self.auto_draft if self.auto_draft is not None else AutoPolicy()
                    monitor.save_auto_policy(monitor.auto_policy.local(
                        capture=draft.capture, feishu=draft.feishu, map=draft.map,
                        recapture=draft.recapture, recapture_map=draft.recapture_map,
                        safe_recapture=draft.safe_recapture, voice=draft.voice,
                        record=draft.record, retain_images=draft.retain_images))
                self._close_settings()
            elif not monitor.watch:
                allowed = tuple(k for k in FEATURES if k in self.draft)
                save_wake = getattr(monitor, "save_wake_access", None)
                if (getattr(monitor, "wake_access", None) is not None
                        and callable(save_wake) and not save_wake(self.wake)):
                    return
                monitor.save_policy(monitor.access.policy.local(allowed, self.standby, self.web))
                self._close_settings()
            else:
                self._close_settings()
        elif zone == "待机使用":
            self.standby = not self.standby
        elif zone == "网页入口":
            self.web = not self.web
        elif zone == "小巡唤醒":
            self.wake = not self.wake
        elif self.auto_page and self.draft is not None and zone in AUTO_FIELDS:
            draft = self.auto_draft if self.auto_draft is not None else AutoPolicy()
            self.auto_draft = draft.local(**{zone: not getattr(draft, zone)})
        elif zone in FEATURES:
            if zone == "现场回话" and "喊话" not in self.draft:
                return
            if zone in self.draft:
                self.draft.discard(zone)
                if zone == "喊话":
                    self.draft.discard("现场回话")
            else:
                self.draft.add(zone)

    def touch(self, monitor, point, now):
        x, y, pressed = point
        if monitor.watch:
            self._close_settings()
        zone = (self.hit(monitor, x * self.logical_w / self.w,
                         y * self.logical_h / self.h) if pressed else None)
        if monitor.live is not None:
            live = monitor.live
            purpose = getattr(live, "purpose", "video")
            flags = getattr(live, "flags", "VPS")
            allow = (isinstance(purpose, str) and isinstance(flags, str)
                     and purpose in ("video", "talk") and "S" in flags
                     and bool(getattr(live, "grant", None) and live.grant.active()))
            live.pressed = bool(zone == "talk" and self.down and self.down[0] == "talk"
                                and allow and now - self.down[1] >= .25)
        if not pressed:
            self.down = None
        elif self.down is None:
            self.down = (zone, now)
            self.tap(monitor, zone)
        elif zone != self.down[0]:
            self.down = (None, now)
        elif zone == "unlock" and now - self.down[1] >= 2:
            monitor.local_privacy()
            self.down = (None, now)
        return bool(zone == "exit" and self.down[0] == zone and now - self.down[1] >= 1)

    def display(self, frame):
        if frame.size != (self.w, self.h):
            frame = frame.resize((self.w, self.h))
        self.screen.show(self.image.from_bytes(self.w, self.h, self.image.Format.FMT_RGB888,
                                               frame.tobytes(), copy=True))

    def settings(self):
        if self.auto_page:
            return self.auto_settings()
        key = ("settings", frozenset(self.draft), self.standby, self.web, self.wake)
        if self.last == key:
            return
        self.last = key
        frame = Image.new("RGB", (480, 320), BG)
        draw = ImageDraw.Draw(frame)
        draw.text((19, 14), "授权设置 · 仅限绑定私聊", font=self.fonts[24], fill="white")
        for i, (label, name) in enumerate(ROWS):
            top = ROW_TOP + i * ROW_STEP
            if name == "网页入口":
                active = self.web
            elif name == "待机使用":
                active = self.standby
            elif name == "小巡唤醒":
                active = self.wake
            else:
                active = name in self.draft
            blocked = name == "现场回话" and "喊话" not in self.draft
            draw.rectangle((16, top, 464, top + ROW_HEIGHT - 1), fill=CARD)
            draw.text((28, top + 3), label, font=self.fonts[16], fill="white")
            state = "关闭" if blocked else ("允许" if active else "关闭")
            draw.text((390, top + 3), state, font=self.fonts[16],
                      fill=MINT if active and not blocked else MUTED)
        draw.rectangle((AUTO_BUTTON[0], AUTO_BUTTON[1], AUTO_BUTTON[2], AUTO_BUTTON[3]),
                       fill="#246658")
        draw.text(((AUTO_BUTTON[0] + AUTO_BUTTON[2]) // 2,
                   (AUTO_BUTTON[1] + AUTO_BUTTON[3]) // 2),
                  "自动设置", anchor="mm", font=self.fonts[20], fill="white")
        for x, title, color in ((16, "取消", "#243849"), (246, "保存授权", "#246658")):
            draw.rectangle((x, 239, x + 205, 306), fill=color)
            draw.text((x + 103, 271), title, anchor="mm", font=self.fonts[24], fill="white")
        self.display(frame)

    def auto_settings(self):
        key = ("auto", self.auto_draft)
        if self.last == key:
            return
        self.last = key
        draft = self.auto_draft if self.auto_draft is not None else AutoPolicy()
        frame = Image.new("RGB", (480, 320), BG)
        draw = ImageDraw.Draw(frame)
        draw.rectangle((BACK_BUTTON[0], BACK_BUTTON[1], BACK_BUTTON[2], BACK_BUTTON[3]),
                       fill="#243849")
        draw.text(((BACK_BUTTON[0] + BACK_BUTTON[2]) // 2,
                   (BACK_BUTTON[1] + BACK_BUTTON[3]) // 2),
                  "返回", anchor="mm", font=self.fonts[20], fill="white")
        draw.text((108, 12), "自动值守", font=self.fonts[24], fill="white")
        draw.rectangle((PRESET_BUTTON[0], PRESET_BUTTON[1], PRESET_BUTTON[2], PRESET_BUTTON[3]),
                       fill="#246658")
        draw.text(((PRESET_BUTTON[0] + PRESET_BUTTON[2]) // 2,
                   (PRESET_BUTTON[1] + PRESET_BUTTON[3]) // 2),
                  "标准值守", anchor="mm", font=self.fonts[16], fill="white")
        for i, (label, name) in enumerate(AUTO_ROWS):
            top = AUTO_ROW_TOP + i * AUTO_ROW_STEP
            active = getattr(draft, name)
            draw.rectangle((16, top, 464, top + AUTO_ROW_HEIGHT - 1), fill=CARD)
            draw.text((28, top), label, font=self.fonts[12], fill="white")
            draw.text((28, top + 10), AUTO_SCOPE, font=self.fonts[12], fill=MUTED)
            draw.text((452, top + 4), "开启" if active else "关闭", anchor="ra",
                      font=self.fonts[12], fill=MINT if active else MUTED)
        for x, title, color in ((16, "取消", "#243849"), (246, "保存自动", "#246658")):
            draw.rectangle((x, 239, x + 205, 306), fill=color)
            draw.text((x + 103, 271), title, anchor="mm", font=self.fonts[24], fill="white")
        self.display(frame)

    def show(self, link, monitor, now=None):
        # ``now`` lets the pet panel schedule local animation. The legacy
        # panel keeps its original event-driven redraw behaviour.
        if self.draft is not None and not monitor.watch:
            return self.settings()
        self._close_settings()
        online = link.connected()
        state = "飞书已连接" if online else link.phase
        if not online and link.reason in ("loading", "connecting"):
            state += f" · {int(time.monotonic() - link.started)} 秒"
        if online and link.last_send in ("failed", "unknown"):
            state = "飞书发送异常"
        if link.failed:
            state = "连接失败，请退出重试"
        pressed = bool(self.down and self.down[0] == "exit")
        live = monitor.live
        watching = bool(live and getattr(live, "grant", None) and live.grant.active())
        direction = getattr(getattr(live, "talk", None), "direction", None) if watching else None
        purpose = getattr(live, "purpose", "video") if live is not None else None
        if not isinstance(purpose, str):
            purpose = "video"
        flags = getattr(live, "flags", "VPS") if live is not None else ""
        if not isinstance(flags, str):
            flags = "VPS"
        mode = "未设防"
        if monitor.fault:
            mode = ("语音资源异常" if getattr(monitor, "_wake_resource_fault", False)
                    else "相机释放异常")
        elif monitor.private:
            mode = "隐私模式"
        elif monitor.watch:
            ready = getattr(monitor.watch, "reference", None) is not None
            mode = "已设防" if ready else "值守中 · 待校准"
            if getattr(monitor, "_auto_job", None) is not None:
                mode = "自动分析中 · 取景暂停"
            if watching:
                mode = "已设防" if ready else "待校准"
                mode += " · 查看中" if purpose == "video" else " · 通话中"
        elif live is not None:
            if purpose == "video":
                mode = "只看视频" if watching else "等待连接"
            elif purpose == "speak":
                mode = "语音喊话"
            else:
                mode = "双向对讲"
        elif monitor.request is not None:
            mode = "待机拍照中"
        note = "私聊发「状态」 · 长按顶部退出"
        if pressed:
            note = "松手取消退出"
        elif monitor.access and monitor.access.error:
            note = monitor.access.error
        elif monitor.private:
            note = "长按中间按钮 2 秒解除隐私模式"
        elif monitor.problem:
            note = monitor.problem
        elif monitor.watch and not getattr(monitor.watch, "reference", None) and not watching:
            note = monitor.watch.reason
        elif watching:
            if direction == "site":
                note = "正在采音 · 松手停止"
            elif direction == "phone":
                note = "正在播放手机语音"
            elif purpose == "video":
                note = "手机查看中 · 按住回话" if "S" in flags else "手机查看中"
            else:
                note = "语音连接中 · 等待手机讲话"
        elif live is not None:
            note = "等待手机连接"
        elif monitor.request is not None:
            note = "正在采集新画面"
        elif monitor.detectors and monitor.detectors.errors:
            note = "、".join(monitor.detectors.errors) + "检测不可用"
        elif online and not monitor.watch and callable(getattr(monitor, "wake_view", None)):
            wake = monitor.wake_view()
            if wake["enabled"]:
                note = {
                    "idle": "说「小巡」或点右下角提问",
                    "speaking": "小巡 · 正在播音",
                    "answering": "小巡 · 正在查询",
                    "recording": "小巡 · 请说话（最多 6 秒）",
                    "recognizing": "小巡 · 正在识别",
                    "error": "小巡 · 暂不可用",
                    "paused": "小巡 · 已暂停",
                }.get(wake["state"], "小巡 · 准备中")
        count = "人数 —" if monitor.count is None else f"约 {monitor.count} 人"
        policy = monitor.access.policy if monitor.access else None
        badges = [k for k in FEATURES if policy and policy.enabled(k)]
        if policy and policy.standby and not policy.standby_paused:
            badges.append("待机")
        if policy and policy.web_enabled:
            badges.append("网页")
        grants = " ".join(badges)
        auto_policy = getattr(monitor, "auto_policy", None)
        auto_voice = bool(auto_policy and getattr(auto_policy, "voice", False))
        auto_voice_paused = bool(auto_policy and getattr(auto_policy, "voice_paused", False))
        key = (state, mode, note, count, policy, watching, direction,
               auto_voice, auto_voice_paused, getattr(monitor, "_auto_job", None) is not None,
               grants)
        if self.last == key:
            return
        self.last = key
        frame = Image.new("RGB", (480, 320), BG)
        draw = ImageDraw.Draw(frame)
        draw.text((24, 19), "工作室巡隙智检", font=self.fonts[24], fill="white")
        draw.text((456, 23), grants or "远程媒体关", anchor="ra", font=self.fonts[20], fill=MUTED)
        draw.text((24, 64), state, font=self.fonts[20],
                  fill=MINT if state == "飞书已连接" else "#ffc271")
        draw.rectangle((20, 103, 460, 198), fill=CARD)
        draw.text((34, 108), mode, font=self.fonts[34], fill="white")
        draw.text((344, 119), count, font=self.fonts[20], fill=MUTED)
        draw.text((34, 159), note, font=self.fonts[20], fill=MINT if watching else MUTED)
        can_talk = (purpose in ("video", "talk") and isinstance(flags, str) and "S" in flags
                    and watching and live is not None and live.grant.active())
        if monitor.watch:
            left_title = "撤防"
        elif live is not None:
            left_title = "结束查看" if purpose == "video" else "结束通话"
        elif monitor.request is not None:
            left_title = "停止拍照"
        else:
            left_title = "授权设置"
        controls = ((left_title, False),
                    ("长按解除" if monitor.private else "隐私模式", monitor.private),
                    (("恢复播报" if auto_voice_paused else "立即静音")
                     if (monitor.watch and getattr(monitor, "announcer", None) is not None and auto_voice)
                     else ("按住回话" if can_talk else
                           "点按提问" if online and self.can_ask(monitor) else "未通话"),
                     direction == "site" or (monitor.watch and auto_voice and auto_voice_paused)))
        for i, (title, active) in enumerate(controls):
            left = 18 + i * 151
            draw.rectangle((left, 214, left + 138, 289), fill=MINT if active else "#243849")
            draw.text((left + 69, 250), title, anchor="mm", font=self.fonts[24],
                      fill=BG if active else "white" if i != 2 or can_talk else MUTED)
        self.display(frame)

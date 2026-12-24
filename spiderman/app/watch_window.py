"""Opt-in local monitoring and side-by-side review on the host."""
from datetime import datetime
from io import BytesIO
import queue
import sqlite3
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog

from PIL import Image, ImageDraw, ImageTk

from .camera_debug import Session, Viewfinder, BG, CARD, CANVAS, MUTED, ACCENT, WARN, FG, FONT
from .controller import now_ms
from .local_view import LocalView
from . import watch_photo
from ..device_adapter.pineacam import Frame
from .watch import GUIDANCE, History, Watch, WatchError, NAMES, PEOPLE_EVENTS, REVIEWS, guidance, validate_time
from .watch_exposure import HighlightGuard, fixed_settings, highlights, saved_exposure
from ..agent.minicpm import MiniCPM
from ..agent.hazards import Hazards
from ..agent.people import local_detector
from ..device_adapter import preview as pv


label, button = Viewfinder.label, Viewfinder.button
MODEL = "MiniCPM-V-4.7-1B"


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d  %H:%M:%S")


def thumbnail(widget, data):
    if data:
        with Image.open(BytesIO(data), formats=["JPEG"]) as im:
            im.thumbnail((185, 137))
            widget.photo = ImageTk.PhotoImage(im)
    else:
        widget.photo = None
    widget.configure(image=widget.photo or "")


class Window:
    def __init__(self, root, history, detector):
        self.root, self.history, self.detector = root, history, detector
        self.replay = history.replay
        self.video = None
        self.viewer = None
        self.hazards = None
        self.remote = None
        self.photo_dialog = self.photo_job = None
        self.exposure_before = None
        self.guard = HighlightGuard()
        self.preview_settings = pv.DEFAULTS.copy()
        self.session = self.watch = self.sample = self.pending = None
        self.selected = self.row = None
        self.closing = self.busy = False
        self.released = False
        self.replies = queue.Queue()
        self.problem = ""
        root.title("Spiderman Edge    /    " + ("模拟回放" if self.replay else "工作室值守"))
        width = min(1220, root.winfo_screenwidth()-50)
        height = min(810, root.winfo_screenheight()-95)
        root.geometry(f"{width}x{height}+{max(0,(root.winfo_screenwidth()-width)//2)}+10")
        root.minsize(1010, 660)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda e: self.stop())
        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=20, pady=14)
        label(top, "模拟回放" if self.replay else "松果 CAM", 16,
              WARN if self.replay else FG, True).pack(side="left")
        label(top, "    /    工作室值守", 12, MUTED).pack(side="left")
        self.risk_button = button(top, "烟火检测  关", self.toggle_hazards)
        self.risk_button.pack(side="left", padx=12)
        if not self.replay:
            self.view_button = button(top, "浏览器查看", self.toggle_view)
            self.view_button.pack(side="left")
        self.arm = button(top, "设防", self.toggle_arm, True)
        self.arm.pack(side="right")
        self.connect = button(top, "开始预览", self.toggle)
        self.connect.pack(side="right", padx=12)
        self.state = label(top, "●  未连接", 11, MUTED, True)
        self.state.pack(side="right", padx=8)
        self.note = label(root, "先开始预览，再设防。设防后事件照片保存在本机，按 Esc 停止。", 10, MUTED)
        self.note.pack(side="bottom", anchor="w", padx=20, pady=12)
        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=20)
        rail = tk.Frame(body, bg=CARD, width=454, padx=14, pady=12)
        rail.pack(side="right", fill="y", padx=(14, 0))
        rail.pack_propagate(False)
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="both", expand=True)
        tuning = tk.Frame(left, bg=CARD, padx=10, pady=8)
        tuning.pack(side="bottom", fill="x", pady=(10, 0))
        self.tuning = []
        modes = (("调暗", .7), ("调亮", 1.4), ("自动优化", "auto"), ("载入调试", "saved"))
        if self.replay:
            modes = ()
            self.state.config(text="●  待播放")
            self.demo = button(tuning, "内置演练", lambda: self.choose(True))
            self.browse = button(tuning, "选择本地视频", lambda: self.choose(False))
            self.demo.pack(side="left", padx=4)
            self.browse.pack(side="left", padx=4)
            self.notice("播放即开始模拟设防，事件帧仅保存在回放库。按 Esc 停止。", WARN)
        for title, mode in modes:
            b = button(tuning, title, lambda m=mode: self.adjust(m))
            b.pack(side="left", padx=(0, 6))
            self.tuning.append(b)
        self.backend = label(tuning, detector.name, 9, MUTED)
        self.backend.pack(side="right")
        self.readout = label(left, "", 10, MUTED)
        self.readout.pack(side="bottom", anchor="w", pady=(4, 0))
        self.metrics = label(left, "", 11, FG)
        self.metrics.pack(side="bottom", anchor="w", pady=(12, 0))
        self.live = tk.Canvas(left, bg=CANVAS, highlightthickness=0)
        self.live.pack(fill="both", expand=True)
        self.live.bind("<Configure>", lambda e: self.blank() if not self.sample else None)

        label(rail, "事件记录   /   最近 100 条", 12, FG, True).pack(anchor="w")
        actions = tk.Frame(rail, bg=CARD)
        actions.pack(side="bottom", fill="x", pady=(8, 0))
        self.compare = button(actions, "现场复拍", self.request)
        self.compare.pack(side="left")
        self.analyze = button(actions, "MiniCPM 分析", self.ask)
        self.analyze.pack(side="left", padx=7)
        self.remove = button(actions, "删除", self.delete)
        self.remove.pack(side="right")
        reviews = tk.Frame(rail, bg=CARD)
        reviews.pack(side="bottom", fill="x", pady=(8, 0))
        self.buttons = []
        for value in REVIEWS:
            b = button(reviews, value, lambda v=value: self.review(v))
            b.pack(side="left", padx=(0, 7))
            self.buttons.append(b)
        self.opinion = label(rail, "", 9, WARN)
        self.opinion.configure(wraplength=415)
        self.opinion.pack(side="bottom", anchor="w", pady=(7, 0))
        self.detail = label(rail, "", 9, MUTED)
        self.detail.config(wraplength=413)
        self.detail.pack(side="bottom", anchor="w", pady=(7, 0))
        photos = tk.Frame(rail, bg=CARD, height=170)
        photos.pack(side="bottom", fill="x", pady=(12, 0))
        photos.pack_propagate(False)
        self.images = []
        for text, field in (("事件抓拍", "jpeg"), ("复拍对照", "new_jpeg")):
            panel = tk.Frame(photos, bg=CANVAS)
            panel.pack(side="left", fill="both", expand=True, padx=2)
            caption = label(panel, text, 9, MUTED)
            caption.pack(pady=(2, 0))
            photo = label(panel, "", 10, FG)
            photo.config(cursor="hand2")
            photo.bind("<Button-1>", lambda e, key=field: self.enlarge(key))
            photo.pack(expand=True)
            self.images.append((caption, photo))
        scroll = tk.Scrollbar(rail)
        scroll.pack(side="right", fill="y", pady=(10, 0))
        self.listing = tk.Listbox(rail, font=(FONT, 10), bg=CANVAS, fg=FG, bd=0,
                                  highlightthickness=0, selectbackground="#26564f",
                                  selectforeground=FG, activestyle="none", exportselection=False,
                                  yscrollcommand=scroll.set)
        self.listing.pack(fill="both", expand=True, pady=(10, 0))
        scroll.configure(command=self.listing.yview)
        self.listing.bind("<<ListboxSelect>>", self.select)
        if self.replay:
            self.compare.config(text="取后续帧")
        self.blank()
        self.refresh(show_latest=False)
        self.root.after(30, self.poll)

    def blank(self):
        self.live.delete("all")
        self.live.photo = None
        x, y = self.live.winfo_width() / 2, self.live.winfo_height() / 2
        title = "光线变化    /    人员出现    /    疑似遮挡"
        hint = "固定机位，等曝光稳定后在无人画面设防"
        if self.replay:
            title = "本地视频" if self.video else "内置演练    /    60 秒"
            hint = ("前几秒请保留稳定、无人的基准画面" if self.video else
                    "5 秒变亮    ·    15 秒遮挡    ·    25 秒变暗")
        if self.problem:
            title, hint = "预览已中断", self.problem
        elif not self.replay and self.session and not self.session.stop.is_set():
            title = "正在连接松果 CAM…"
            hint = "如弹出 SSH 登录窗口，请在本机输入开发板登录密码。"
        self.live.create_text(x, y-24, text=title,
                              fill=WARN if self.problem else FG, font=(FONT, 14, "bold"))
        self.live.create_text(x, y+24, text=hint, width=max(1, 2*x-40), justify="center",
                              fill=FG if self.problem else MUTED, font=(FONT, 10))
        self.metrics.config(text="实时画面    ·    本地检测    ·    不录制视频")
        self.readout.config(text="预览时可调曝光，设防后锁定参数", fg=MUTED)
        if self.replay:
            self.metrics.config(text="模拟回放    ·    本机检测    ·    无需开发板")
            self.readout.config(text="时间为回放发生时间，结果不能作为现场证据。")

    def notice(self, msg, color=MUTED):
        self.note.config(text=msg, fg=color)

    def controls(self):
        streaming = self.session and not self.session.stop.is_set()
        ready = streaming and self.sample and not self.pending
        chosen = self.row and not self.busy and not self.pending
        def enable(widget, test):
            widget.config(state="normal" if test else "disabled")
        enable(self.connect, not self.busy and (not self.session or streaming))
        enable(self.risk_button, not self.session and not self.busy)
        self.connect.config(text="停止预览" if self.session else ("重试预览" if self.problem else "开始预览"))
        if self.replay:
            self.connect.config(text="停止回放" if self.session else "开始回放")
            for b in (self.browse, self.demo):
                enable(b, not self.session and not self.busy)
        else:
            enable(self.view_button, self.viewer or (ready and not self.watch))
            self.view_button.config(text="结束查看" if self.viewer else "浏览器查看")
        enable(self.arm, (ready or self.watch) and not self.pending)
        for b in self.tuning:
            enable(b, ready and not self.watch)
        self.arm.config(text="撤防" if self.watch else "设防")
        enable(self.compare, chosen and ready and not self.row["new_at"]
               and self.row["source"] == self.sample.frame.source_id)
        enable(self.analyze, chosen and self.released and not self.session
               and not self.row["private_frame"] and not self.row["people"]
               and self.row["kind"] not in PEOPLE_EVENTS)
        for widget in self.buttons + [self.remove]:
            enable(widget, chosen)

    def refresh(self, select=None, *, show_latest=True):
        self.rows = self.history.recent()
        self.listing.delete(0, "end")
        index = 0
        for i, row in enumerate(self.rows):
            if row["id"] == select:
                index = i
            name = NAMES[row["kind"]]
            if row["kind"] in PEOPLE_EVENTS:
                name += f' · {row["people"]} 人'
            stage = "已取对照" if row["new_at"] else ("已登记" if row["handled"] else row["review"])
            self.listing.insert("end", f' {stamp(row["at"])[-8:]}   {row["code"] or "历史"}   {name}   {stage}')
            if row["review"] == REVIEWS[0]:
                self.listing.itemconfig(i, fg=WARN)
        if self.rows and (show_latest or select is not None):
            self.listing.selection_set(index)
            self.listing.see(index)
        self.select()

    def select(self, event=None):
        selection = self.listing.curselection()
        self.selected = self.rows[selection[0]]["id"] if selection else None
        self.row = r = self.history.get(self.selected)
        titles = ("原帧", "对照") if self.replay else ("抓拍", "复拍")
        for (caption, image), title, prefix in zip(self.images, titles, ("", "new_")):
            at = r and r[prefix + "at"]
            caption.config(text=title + ("   " + stamp(at) if at else ""))
            thumbnail(image, r and r[prefix + "jpeg"])
        self.detail.config(text=(r["detail"] + "  " + r["review"]) if r else "选择一条本机记录可查看抓拍。")
        hint = "点击照片放大。停止预览后可提交无人静物抓拍。"
        if r and (r["private_frame"] or r["people"] or r["kind"] in PEOPLE_EVENTS):
            hint = "人员相关事件仅限本机查看。点击照片放大。"
        opinion = (r and r["opinion"]) or ""
        if r and r["finding"] in GUIDANCE:
            # Older records contain the generic action. Preserve their original
            # model, duration and observation without changing the database.
            finding = r["finding"]
            suffix = finding + "，" + GUIDANCE[finding]
            if opinion.endswith(suffix):
                opinion = opinion.removesuffix(suffix) + finding + "，" + guidance(r["kind"], finding)
        self.opinion.config(text=opinion or hint)
        self.controls()

    def enlarge(self, field):
        if not self.row or not self.row[field]:
            return
        viewer = tk.Toplevel(self.root)
        if self.replay:
            viewer.title("模拟回放 · " + ("原帧" if field == "jpeg" else "后续帧"))
        else:
            viewer.title("事件抓拍" if field == "jpeg" else "现场复拍")
        with Image.open(BytesIO(self.row[field]), formats=["JPEG"]) as im:
            viewer.photo = ImageTk.PhotoImage(im)
        tk.Label(viewer, image=viewer.photo, bd=0).pack()
        viewer.bind("<Escape>", lambda e: viewer.destroy())

    def review(self, value):
        self.history.review(self.selected, value)
        self.refresh(self.selected)
        self.notice("已保存人工标记，仅针对历史记录，不代表现场已恢复。")

    def delete(self):
        key = self.selected
        if messagebox.askyesno("删除本机记录", "删除选中的事件及其对照照片？", parent=self.root):
            self.history.delete(key)
            self.refresh()

    def request(self):
        if self.row["source"] != self.sample.frame.source_id:
            self.notice("请连接事件发生时的松果 CAM 复拍。", WARN)
            return
        self.pending = (self.selected, time.monotonic(), now_ms())
        self.controls()
        self.notice("正在等同一段视频的后续帧。" if self.replay else "正在等原设备返回一张新图。")

    def ask(self):
        r = self.row
        if (self.busy or self.session or not self.released or not r
                or r["private_frame"] or r["people"] or r["kind"] in PEOPLE_EVENTS):
            return
        if not messagebox.askyesno("授权单张图片", "请核对左侧抓拍缩略图。确认是无人静物且无隐私内容，"
                                   "允许将该张抓拍发至 MAP 调用 MiniCPM？可能计费。不会发送复拍图。",
                                   parent=self.root, default="no"):
            return
        try:
            model = MiniCPM.from_map(model_id=MODEL)
        except PermissionError:
            key = simpledialog.askstring("本次 MAP 请求", "输入个人 MAP API Key，仅本次使用。",
                                         parent=self.root, show="*")
            if not key:
                return
            try:
                model = MiniCPM.from_map(model_id=MODEL, key=key)
            except PermissionError:
                self.notice("凭据格式无效，未发送图片。", WARN)
                return
        self.busy = True
        self.controls()
        self.notice("正在分析选中的历史抓拍…")

        def analyze():
            start = time.monotonic()
            try:
                result = model.describe_scene(r["jpeg"])
            except Exception:
                result = None
            self.replies.put((r["id"], r["kind"], result, time.monotonic() - start))

        threading.Thread(target=analyze, daemon=True).start()

    def choose(self, demo):
        if self.session or self.busy:
            return
        if demo:
            self.video = None
        else:
            path = filedialog.askopenfilename(parent=self.root, title="选择允许本地处理的视频",
                                             filetypes=[("视频", "*.mp4 *.mov *.avi *.mkv")])
            if not path:
                return
            self.video = path
        self.problem = ""
        self.blank()
        self.notice("点「开始回放」自动模拟设防并保存事件帧。只使用已获准的素材。", WARN)

    def toggle_hazards(self):
        if self.session or self.busy:
            return
        if self.hazards is not None:
            self.hazards = None
            self.risk_button.config(text="烟火检测  关")
            self.notice("烟火检测已关闭。", MUTED)
            return
        try:
            self.hazards = Hazards()
        except Exception:
            self.notice("烟火模型未加载。请按 docs/watch.md 安装并检查权重。", WARN)
            return
        self.risk_button.config(text="烟火检测  开")
        self.notice("仅为视觉候选，可能漏报或误报。设防后才记录事件，不能替代消防报警器。", WARN)

    def toggle(self):
        if self.session:
            self.stop()
            return
        self.released = False
        self.problem = ""
        if self.replay:
            from .video_replay import ReplaySession
            self.session = ReplaySession(self.video)
            self.watch = Watch(self.session.source)
            self.blank()
            self.state.config(text="●  模拟校准", fg=WARN)
            self.notice("模拟回放中，事件记录与真机隔离。", WARN)
            self.controls()
            self.session.thread.start()
            return
        self.exposure_before = None
        self.guard.reset(self.guard.automatic)
        self.session = Session(self.preview_settings.copy())
        self.blank()
        self.state.config(text="●  正在连接", fg=WARN)
        self.notice("请退出其他相机应用。如有 SSH 提示，在本机输入开发板登录密码。")
        self.controls()
        self.session.thread.start()

    def adjust(self, mode):
        if self.watch or not self.sample or self.pending:
            return
        if mode == "saved":
            try:
                settings = saved_exposure()
            except (OSError, ValueError, TypeError):
                self.notice("请先用 Camera.cmd 保存有效的调试参数。当前设置未改变。", WARN)
                return
        elif mode == "auto":
            settings = pv.DEFAULTS.copy()
        else:
            settings = fixed_settings(self.sample, mode)
        self.exposure_before = self.sample.measured["exposure"], self.sample.bright
        self.guard.reset(settings["auto"])
        self.preview_settings = self.session.settings = settings
        self.sample = None
        self.controls()
        self.readout.config(text="等待板端返回新曝光读数…", fg=WARN)

    def _dismiss_photo(self):
        if self.photo_dialog:
            self.photo_dialog.destroy()
        self.photo_dialog = self.photo_job = None

    def _offer_photo(self, requested, frame, private):
        job = watch_photo.waiting(self.history.db, frame.source_id, now_ms())
        if self.photo_job and (not job or job["token"] != self.photo_job[0]):
            self._dismiss_photo()
        if not job or self.photo_dialog:
            return
        if job["mode"] == "获取新图":
            if not self.photo_job:
                self.photo_job = job["token"], time.monotonic()
                return
            if requested <= self.photo_job[1] or frame.observed_at_ms <= job["requested"]:
                return
            if private:
                watch_photo.decide(self.history.db, job, now_ms())
                self._dismiss_photo()
                return
        else:
            row = self.history.get(job["event"])
            if not row or row["private_frame"] or row["people"] or row["kind"] in PEOPLE_EVENTS:
                return
            frame = Frame(row["task"], row["source"], row["evidence"], row["at"], row["jpeg"])
            self.photo_job = job["token"], time.monotonic()

        def finish(allow=False):
            watch_photo.decide(self.history.db, job, now_ms(), frame if allow else None)
            self._dismiss_photo()

        # Non-modal so preview, disconnect detection and expiry keep running.
        dialog = self.photo_dialog = tk.Toplevel(self.root)
        dialog.title("飞书回图授权 · " + ("模拟回放" if self.replay else "真机值守"))
        dialog.protocol("WM_DELETE_WINDOW", finish)
        dialog.bind("<Escape>", lambda _: finish())
        tk.Label(dialog, text=f'{job["mode"]}  {job["code"]}   采集 {stamp(frame.observed_at_ms)}').pack(pady=8)
        with Image.open(BytesIO(frame.jpeg), formats=["JPEG"]) as picture:
            picture.thumbnail((800, 500))
            dialog.image = ImageTk.PhotoImage(picture)
        tk.Label(dialog, image=dialog.image).pack()
        tk.Label(dialog, text="请核对无人、无隐私并已获准外发。仅发送此图到已绑定的团队私聊。").pack(pady=8)
        tk.Button(dialog, text="拒绝", command=finish).pack(side="left", padx=12, pady=10)
        tk.Button(dialog, text="授权发送这一张", command=lambda: finish(True)).pack(side="right", padx=12)

    def end_view(self):
        if self.viewer:
            self.viewer.stop()
            self.viewer = None

    def toggle_view(self):
        if self.viewer:
            self.end_view()
            self.notice("已结束浏览器查看，本机预览继续。")
        elif (not self.replay and not self.watch and self.sample and self.session
              and not self.session.stop.is_set() and not self.pending):
            self.viewer = LocalView()
            self.viewer.publish(self.sample)
            self.viewer.thread.start()
            self.notice("浏览器仅本机查看，最长 120 秒。离开页面或设防将结束查看。", ACCENT)
        self.controls()

    def toggle_arm(self):
        self.end_view()
        self._dismiss_photo()
        self.pending = None
        self.remote = None
        self.history.pulse()
        if self.replay:
            self.watch = None if self.watch else Watch(self.session.source)
            self.state.config(text="●  模拟校准" if self.watch else "●  仅回放", fg=WARN)
            self.notice("模拟回放中，重新设防将更新本段基准。")
            self.controls()
            return
        if self.watch:
            self.watch = None
            self.guard.reset(self.guard.automatic)
            self.session.settings = self.preview_settings.copy()
            self.notice("已撤防，保留历史记录。")
            self.state.config(text="●  仅预览", fg=MUTED)
        else:
            self.watch = Watch(self.sample.frame.source_id)
            self.session.settings = fixed_settings(self.sample)
            self.notice("正在固定曝光和采集基准。设防后在本机保存抓拍，外发须逐张授权。", WARN)
            self.state.config(text="●  校准中", fg=WARN)
        self.sample = None
        self.controls()

    def stop(self, problem=""):
        self.end_view()
        if self.session and not self.session.stop.is_set():
            self._dismiss_photo()
            self.problem = problem
            self.session.stop.set()
            self.stopping = time.monotonic()
            self.sample = self.watch = self.pending = None
            self.remote = None
            self.blank()
            self.controls()
            self.state.config(text="●  正在停止回放" if self.replay else "●  正在释放相机", fg=WARN)
            self.notice(problem or ("正在结束回放…" if self.replay else "已撤防，正在关闭相机…"), WARN)
            if problem:
                self.history.interrupt(now_ms())
            self.history.pulse()

    def close(self):
        if self.session:
            self.closing = True
            self.stop()
        else:
            self.root.destroy()

    def present(self, requested, sample):
        if sample.settings != self.session.settings:
            return
        validate_time(sample, now_ms())
        if not self.replay and not self.pending and (not self.watch or self.watch.reference is None):
            adjusted = self.guard.next_settings(sample)
            if adjusted:
                self.exposure_before = sample.measured["exposure"], sample.bright
                self.session.settings = adjusted
                if self.watch:
                    self.watch.initial.clear()
                self.sample = None
                self.controls()
                self.readout.config(text=f"正在压低高亮区域    第 {self.guard.steps} 次调整", fg=WARN)
                return
        boxes = self.detector.detect(sample.picture)
        hazards = self.hazards.detect(sample.picture) if self.hazards else ()
        validate_time(sample, now_ms())
        first = self.sample is None
        self.sample = sample
        if self.viewer and not self.watch and not self.replay:
            self.viewer.publish(sample)
        if self.watch:
            calibrating = self.watch.reference is None
            events = self.watch.feed(sample, boxes, now_ms(), hazards={h[0] for h in hazards})
            if calibrating and self.watch.reference:
                self.notice("模拟设防中。触发事件后可选择「取后续帧」作对照。" if self.replay else
                            "已设防，触发时将响铃并在本机保存抓拍。移动相机后请重新设防。", ACCENT)
            if events:
                self.history.add(self.watch, sample, boxes, events)
                self.refresh()
                self.root.bell()
                self.notice("新事件   /   " + " · ".join(NAMES[k] for k in events) + "    请查看抓拍。", WARN)
            status = self.watch.status
            self.state.config(text="●  " + status, fg=ACCENT if status == "已设防" else WARN)
        elif first:
            self.state.config(text="●  仅预览", fg=MUTED)
            self.notice("确认允许本机留图后再设防。若高亮偏多，可点击「调暗」并检查实际画面。")
        armed = bool(self.watch and self.watch.reference)
        source = sample.frame.source_id
        people = -1 if armed and "遮挡" in self.watch.status else len(boxes)
        self.history.pulse(source, sample.frame.observed_at_ms, armed, people)
        if armed:
            self._offer_photo(requested, sample.frame, bool(boxes or self.watch.people.stable
                                                           or PEOPLE_EVENTS.intersection(events)))
        if armed and not self.pending:
            job = self.history.pending_review(source, now_ms())
            if job and (self.remote is None or self.remote[:2] != tuple(job)):
                self.remote = (*job, time.monotonic())
            elif job and requested > self.remote[2] and sample.frame.observed_at_ms > job["requested"]:
                summary = "疑似遮挡" if people < 0 else f"亮度 {sample.mean:.0f}，估计 {people} 人"
                self.history.compare(job["id"], sample.frame, job["requested"], now_ms(),
                                     comparison=summary)
                self.refresh(job["id"])
                self.remote = None
                self.notice("已响应飞书复查请求。请在电脑查看原图和对照帧。", ACCENT)
        if self.pending and requested > self.pending[1] and sample.frame.observed_at_ms > self.pending[2]:
            key, _, start = self.pending
            self.pending = None
            self.history.compare(key, sample.frame, start, now_ms())
            self.refresh(key)
            self.notice("已保存回放对照帧。" if self.replay else "已保存复拍对照，请人工查看两张图。", ACCENT)
        if first:
            self.controls()
        picture = sample.picture.copy()
        draw = ImageDraw.Draw(picture)
        for index, (x, y, w, h) in enumerate(boxes, 1):
            draw.rectangle((x, y, x+w, y+h), outline=WARN, width=3)
            draw.rectangle((x, y, x+25, y+23), fill=WARN)
            draw.text((x+5, y+2), str(index), fill=CANVAS, font_size=16)
        for kind, (x, y, w, h), score in hazards:
            color = "#ff5959" if kind == "fire" else "#f4bd59"
            draw.rectangle((x, y, x+w, y+h), outline=color, width=3)
            draw.text((x+3, y+3), f"{kind}? {score:.0%}", fill=color,
                      stroke_width=1, stroke_fill=CANVAS, font_size=16)
        width, height = self.live.winfo_width(), self.live.winfo_height()
        ratio = min(width / picture.width, height / picture.height)
        size = tuple(max(1, round(n * ratio)) for n in picture.size)
        self.live.photo = ImageTk.PhotoImage(picture.resize(size, Image.Resampling.BILINEAR))
        self.live.delete("all")
        self.live.create_image(width/2, height/2, image=self.live.photo)
        count = "人数未知" if people < 0 else f"估计 {people} 人"
        self.metrics.config(text=f"{count}    亮度 {sample.mean:.0f}    "
                                 f"高亮 {sample.bright:.0f}%    暗部 {sample.dark:.0f}%")
        if self.replay:
            elapsed = sample.measured["video_ms"] / 1000
            self.readout.config(text=f"模拟回放    {elapsed:.1f} 秒    ·    不控制相机曝光", fg=WARN)
            return
        risk = highlights(sample)
        mode = "锁定" if self.watch else ("自动优化" if self.guard.automatic else "手动")
        if self.exposure_before:
            exposure, bright = self.exposure_before
            mode += f"    调前 {exposure} μs / 高亮 {bright:.0f}%"
        self.readout.config(text=f'{mode}    实测 {sample.measured["exposure"]} μs    '
                                 f'增益 {sample.measured["gain"]}' + ("    高亮偏多" if risk else ""),
                            fg=WARN if risk else MUTED)

    def tick(self):
        if self.viewer and self.viewer.closed.is_set():
            problem = self.viewer.problem
            self.end_view()
            self.notice(problem or "浏览器查看已结束，重新查看请再次点击。", WARN if problem else MUTED)
            self.controls()
        if self.busy and not self.replies.empty():
            key, kind, result, elapsed = self.replies.get_nowait()
            self.busy = False
            if result:
                action = guidance(kind, result)
                self.history.annotate(key, f"{MODEL}   {elapsed:.2f}s   /   {result}，{action}", result)
                self.notice("模型只描述历史抓拍，仍需人工查看。")
            else:
                self.history.annotate(key, f"{MODEL}   {elapsed:.2f}s   /   请求失败或响应无效，仍待核实。")
                self.notice("模型请求失败或返回内容无效，未改变人工标记。", WARN)
            self.refresh(key)
        s = self.session
        if not s:
            return
        now = time.monotonic()
        if s.done.is_set():
            self.stop(self.problem or s.problem)
            self.session = None
            self.released = not s.problem and not self.problem
            self.problem = self.problem or s.problem
            self.blank()
            self.state.config(text="●  连接中断" if self.problem else "●  已停止",
                              fg=WARN if self.problem else MUTED)
            self.notice(self.problem or s.problem or "已释放相机，可查看记录或手动分析静物抓拍。",
                        MUTED if self.released else WARN)
            if self.replay and not self.problem:
                self.notice("模拟回放已结束。可查看本机记录或逐张授权分析无人静物帧。")
            self.controls()
        elif s.stop.is_set():
            if now - self.stopping > 6 and s.process and s.process.poll() is None:
                s.process.kill()
        elif (now - s.last.received > 2 if s.last else now - s.started > 75):
            self.stop("取图超时，已撤防。请检查相机连接。")
        else:
            try:
                requested, sample = s.frames.get_nowait()
            except queue.Empty:
                return
            self.present(requested, sample)

    def poll(self):
        try:
            self.tick()
        except WatchError as error:
            self.stop(str(error))
        except (sqlite3.Error, OSError):
            self.stop("本机事件读写失败，请检查磁盘与记录。")
            self.notice("本机事件读写失败，请检查磁盘与记录。", WARN)
        except Exception:
            self.stop("画面处理失败，请检查本地检测依赖。")
        if self.closing and not self.session:
            self.root.destroy()
        else:
            self.root.after(25, self.poll)


def main(replay=False):
    from .desktop_start import AlreadyRunning, watch_lock
    try:
        with watch_lock(pv.LOCAL, replay):
            history = History(pv.LOCAL / ("watch-replay.db" if replay else "watch.db"), replay=replay)
            try:
                Window(tk.Tk(), history, local_detector()).root.mainloop()
            finally:
                history.db.close()
    except AlreadyRunning:
        messagebox.showinfo("Spiderman Edge", "该模式已打开，请切换到原窗口。")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", action="store_true")
    main(parser.parse_args().replay)

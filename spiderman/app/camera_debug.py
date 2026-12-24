"""Local PineaCAM viewfinder. Run from the repository root with the camera extra."""
from datetime import datetime
import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

from ..device_adapter import preview as pv


BG, CARD, CANVAS = "#101720", "#1a2532", "#080e14"
FG, MUTED, ACCENT, WARN = "#f1f6fb", "#a4b8ca", "#5be0bf", "#ffc071"
FONT = "Microsoft YaHei UI" if os.name == "nt" else "TkDefaultFont"


class Session:
    """One request at a time; only Tk's main thread ever touches a widget."""
    def __init__(self, settings):
        self.settings = settings
        self.frames = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.done = threading.Event()
        self.process = None
        self.problem = ""
        self.started = time.monotonic()
        self.last = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        errors = []
        reader = None
        try:
            source, self.process = pv.start()
            reader = pv.monitor_errors(self.process, errors)
            while not self.stop.is_set():
                settings = self.settings
                requested = time.monotonic()
                sample = pv.read_frame(self.process, source, settings)
                if self.last and sample.frame.observed_at_ms <= self.last.frame.observed_at_ms:
                    raise ValueError("non-increasing board clock")
                self.last = sample
                while not self.stop.is_set():
                    try:
                        self.frames.put((requested, sample), timeout=0.15)
                        break
                    except queue.Full:
                        continue
        except FileNotFoundError:
            self.problem = "缺少本机配置、主机密钥或 SSH。请查看相机调试说明。"
        except (ValueError, KeyError, TypeError):
            self.problem = "配置、来源、时钟或图像校验未通过，已停止。"
        except Exception:
            if not self.stop.is_set():
                self.problem = "未收到新画面。请检查 USB、登录、相机占用及板端脚本。"
        finally:
            try:
                if self.process and not pv.close(self.process) and not self.problem:
                    self.problem = "未确认正常退出，请检查板端相机占用。"
                if reader:
                    reader.join(timeout=0.5)
                if errors and not self.stop.is_set():
                    self.problem = errors[0]
            finally:
                self.done.set()


class Viewfinder:
    def __init__(self, root):
        self.root = root
        self.session = self.current = self.pending = None
        self.closing = False
        self.timeout = False
        self.history = []
        root.title("松果 CAM  ·  相机调试    /    Spiderman Edge")
        root.configure(bg=BG)
        root.geometry(f"{min(1140, root.winfo_screenwidth()-48)}x{min(760, root.winfo_screenheight()-100)}")
        root.minsize(940, 630)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda e: self.stop())
        self.auto = tk.BooleanVar(value=True)
        self.awb = tk.BooleanVar(value=True)
        self.grid = tk.BooleanVar(value=True)
        self.resolution = tk.StringVar()
        self.sliders = {}
        header = tk.Frame(root, bg=BG)
        header.pack(fill="x", padx=22, pady=(15, 13))
        self.label(header, "松果 CAM", 16, FG, True).pack(side="left")
        self.label(header, "   /   相机调试", 13, MUTED).pack(side="left")
        self.connect = self.button(header, "开始预览", self.toggle, True)
        self.connect.pack(side="right")
        self.state = self.label(header, "●  未连接", 10, MUTED)
        self.state.pack(side="right", padx=20)
        self.note = self.label(root, "仅本机预览   ·   不上传图片，不调用模型。按 Esc 停止。", 10, MUTED)
        self.note.pack(side="bottom", anchor="w", padx=22, pady=10)
        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=22)
        rail = tk.Frame(body, bg=CARD, width=292, padx=17, pady=13)
        rail.pack(side="right", fill="y", padx=(14, 0))
        rail.pack_propagate(False)
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="both", expand=True)
        actions = tk.Frame(left, bg=BG)
        actions.pack(side="bottom", fill="x", pady=(12, 0))
        self.snap = self.button(actions, "拍摄新照片", self.shoot, True)
        self.snap.pack(side="left")
        self.adjust = self.button(actions, "自动调整", self.tune)
        self.adjust.pack(side="left", padx=10)
        if os.name == "nt":
            self.button(actions, "照片目录", self.open_album).pack(side="left")
        self.check(actions, "三分线", self.grid).pack(side="right")
        self.hint = self.label(left, "高亮按灰度 ≥ 230 统计，暗部按灰度 ≤ 25 统计。", 10, MUTED)
        self.hint.pack(side="bottom", anchor="w", pady=(9, 0))
        strip = tk.Frame(left, bg=CARD, padx=14, pady=9)
        strip.pack(side="bottom", fill="x", pady=(10, 0))
        self.hist = tk.Canvas(strip, bg=CARD, width=155, height=48, highlightthickness=0)
        self.hist.pack(side="right")
        self.stats = []
        for title in ("平均亮度", "高亮占比", "暗部占比"):
            cell = tk.Frame(strip, bg=CARD)
            cell.pack(side="left", expand=True, fill="x")
            self.label(cell, title, 9, MUTED).pack(anchor="w")
            value = self.label(cell, "—", 15, FG, True)
            value.pack(anchor="w")
            self.stats.append(value)
        self.screen = tk.Canvas(left, bg=CANVAS, highlightthickness=0, width=1, height=1)
        self.screen.pack(fill="both", expand=True)
        self.screen.bind("<Configure>", lambda e: self.draw())
        self.grid.trace_add("write", lambda *_: self.draw())
        self.label(rail, "采集参数", 13, FG, True).pack(anchor="w")
        combo = ttk.Combobox(rail, textvariable=self.resolution, state="readonly",
                             values=("640 × 480", "1280 × 720"), font=(FONT, 10))
        combo.pack(fill="x", pady=(10, 7))
        combo.bind("<<ComboboxSelected>>", lambda e: self.changed())
        opts = tk.Frame(rail, bg=CARD)
        opts.pack(fill="x")
        self.check(opts, "自动曝光", self.auto, self.manual).pack(side="left")
        self.check(opts, "自动白平衡", self.awb, self.changed).pack(side="right")
        for key, name, low, high, step in (
            ("exposure", "曝光时间  /  μs", 100, 30000, 100), ("gain", "模拟增益  /  设定值", 1024, 16384, 128),
            ("luma", "亮度", 1, 12, 1), ("warmup", "预热帧数", 5, 30, 1)):
            row = tk.Frame(rail, bg=CARD)
            row.pack(fill="x", pady=(9, 0))
            self.label(row, name, 10, MUTED).pack(side="left")
            number = self.label(row, "", 10, FG, True)
            number.pack(side="right")
            value = tk.IntVar()
            scale = tk.Scale(rail, from_=low, to=high, resolution=step, orient="horizontal",
                             variable=value, showvalue=False, bg=CARD, fg=FG, troughcolor=CANVAS,
                             highlightthickness=0, bd=0, sliderlength=18, width=14,
                             activebackground=ACCENT, sliderrelief="flat", command=lambda _: self.changed())
            scale.pack(fill="x", pady=(4, 0))
            self.sliders[key] = (scale, value, number)
        bottom = tk.Frame(rail, bg=CARD)
        bottom.pack(side="bottom", fill="x")
        self.button(bottom, "恢复默认", lambda: self.apply(pv.DEFAULTS)).pack(side="left")
        self.button(bottom, "保存参数", self.save, True).pack(side="right")
        self.readout = self.label(rail, "等待板端读数", 10, MUTED)
        self.readout.pack(anchor="w", pady=(16, 0))
        self.label(rail, "参数仅用于调试预览", 9, MUTED).pack(anchor="w", pady=(5, 0))
        settings = pv.DEFAULTS
        if pv.SETTINGS.exists():
            try:
                settings = pv.validate(json.loads(pv.SETTINGS.read_text("utf8")))
            except (ValueError, OSError, TypeError):
                self.notice("保存的参数无效，已使用默认值。", WARN)
        self.apply(settings)
        self.clear()
        root.after(40, self.poll)

    @staticmethod
    def label(parent, text, size, color, bold=False):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, justify="left",
                        font=(FONT, size, "bold" if bold else "normal"), bd=0, padx=0)

    @staticmethod
    def button(parent, text, command, primary=False):
        return tk.Button(parent, text=text, command=command, bg=ACCENT if primary else "#2b3a4d",
                         fg=BG if primary else FG, disabledforeground="#708399",
                         activebackground="#91f1d7", activeforeground=BG, cursor="hand2",
                         font=(FONT, 10, "bold"), padx=13, pady=6, bd=0, relief="flat")

    @staticmethod
    def check(parent, text, value, command=None):
        return tk.Checkbutton(parent, text=text, variable=value, command=command, font=(FONT, 10),
                              bg=parent["bg"], fg=FG, activebackground=parent["bg"],
                              activeforeground=ACCENT, selectcolor=CANVAS, bd=0, padx=0)

    def notice(self, text, color=MUTED):
        self.note.config(text=text, fg=color)

    def settings(self):
        return dict(width=int(self.resolution.get().split()[0]), auto=self.auto.get(), awb=self.awb.get(),
                    **{k: v.get() for k, (_, v, _) in self.sliders.items()})

    def apply(self, settings):
        self.resolution.set("640 × 480" if settings["width"] == 640 else "1280 × 720")
        self.auto.set(settings["auto"])
        self.awb.set(settings["awb"])
        for key, (_, var, _) in self.sliders.items():
            var.set(settings[key])
        self.changed()

    def manual(self):
        if not self.auto.get() and self.current:
            self.sliders["exposure"][1].set(self.current.measured["exposure"])
        self.changed()

    def changed(self):
        for key, (scale, var, number) in self.sliders.items():
            locked = self.auto.get() and key in ("exposure", "gain")
            scale.config(state="disabled" if locked else "normal", bg="#435365" if locked else ACCENT)
            number.config(text="自动" if locked else str(var.get()))
        if self.session and self.session.settings != self.settings():
            self.session.settings = self.settings()
            self.clear()
            self.state.config(text="●  调整中", fg=WARN)

    def save(self):
        try:
            settings = pv.validate(self.settings())
            pv.LOCAL.mkdir(exist_ok=True)
            pv.SETTINGS.write_text(json.dumps(settings, indent=2), encoding="utf8")
            self.notice("已保存至 .spiderman/camera-settings.json，下次打开调试工具时载入。", ACCENT)
        except (OSError, ValueError):
            self.notice("保存失败，请检查参数和目录写入权限。", WARN)

    def open_album(self):
        try:
            directory = pv.LOCAL / "camera-shots"
            directory.mkdir(parents=True, exist_ok=True)
            os.startfile(directory.resolve())
        except OSError:
            self.notice("无法打开 .spiderman/camera-shots/，请检查目录权限。", WARN)

    def tune(self):
        if self.current:
            new = pv.suggest(self.current)
            if new == self.current.settings:
                self.notice("无需调整或已到调节边界，请检查画面细节和机位。")
            else:
                self.apply(new)
                self.notice("已按当前亮度调整一档曝光，请观察画面后决定是否保存。", ACCENT)

    def toggle(self):
        if self.session:
            self.stop()
            return
        self.clear()
        self.timeout = False
        self.session = Session(self.settings())
        self.connect.config(text="停止预览")
        self.state.config(text="●  正在连接", fg=WARN)
        self.notice("如出现 SSH 提示，请在本机密码框输入开发板登录密码。")
        self.session.thread.start()

    def shoot(self):
        if self.current and not self.pending:
            self.pending = time.monotonic()
            self.snap.config(state="disabled")
            self.notice("等待下一张新图…")

    def stop(self):
        if self.session and not self.session.stop.is_set():
            self.session.stop.set()
            self.stop_time = time.monotonic()
            self.connect.config(state="disabled")
            self.state.config(text="●  正在释放相机", fg=WARN)
            self.clear()

    def close(self):
        if self.session:
            self.closing = True
            self.stop()
        else:
            self.root.destroy()

    def clear(self):
        self.current = self.pending = None
        self.history.clear()
        self.hist.delete("all")
        self.readout.config(text="等待板端读数")
        for value in self.stats:
            value.config(text="—")
        for btn in (self.snap, self.adjust):
            btn.config(state="disabled", bg="#273544")
        self.hint.config(text="高亮按灰度 ≥ 230 统计，暗部按灰度 ≤ 25 统计。", fg=MUTED)
        self.draw()

    def poll(self):
        s = self.session
        if s:
            now = time.monotonic()
            if s.done.is_set():
                self.session = None
                self.clear()
                self.connect.config(text="开始预览", state="normal")
                self.state.config(text="●  已停止", fg=MUTED)
                problem = "取图超时，请检查连接和板端相机状态。" if self.timeout else s.problem
                self.notice(problem or "预览已停止，相机已释放。", WARN if problem else MUTED)
                if self.closing:
                    self.root.destroy()
                    return
            elif s.stop.is_set():
                if now - self.stop_time > 6 and s.process and s.process.poll() is None:
                    s.process.kill()
            elif (now - s.last.received > 8 if s.last else now - s.started > 75):
                self.timeout = True
                self.stop()
            else:
                try:
                    requested, sample = s.frames.get_nowait()
                except queue.Empty:
                    if self.current and now - self.current.received > 2:
                        self.clear()
                        self.state.config(text="●  等待新图", fg=WARN)
                else:
                    if sample.settings == s.settings and now - sample.received < 2:
                        self.present(requested, sample)
        self.root.after(30, self.poll)

    def present(self, requested, sample):
        self.current = sample
        self.history = (self.history + [sample.received])[-12:]
        rate = (len(self.history)-1) / max(0.001, self.history[-1]-self.history[0])
        self.state.config(text=f"●  实时预览   {rate:.1f} fps", fg=ACCENT)
        for widget, text in zip(self.stats, (f"{sample.mean:.0f}", f"{sample.bright:.1f}%", f"{sample.dark:.1f}%")):
            widget.config(text=text)
        m = sample.measured
        self.readout.config(text=f"板端回读    {m['exposure']} μs\n总增益  {m['gain']}      亮度  {m['luma']}")
        warning = ("亮区较多，请调整视角或降低曝光。" if sample.bright >= 35 else
                   "暗部较多，请检查遮挡或提高曝光。" if sample.dark >= 40 else "")
        self.hint.config(text=warning or "高亮 ≥ 230   ·   暗部 ≤ 25   ·   仅作调参参考", fg=WARN if warning else MUTED)
        self.hist.delete("all")
        bars = [sum(sample.histogram[i:i+4]) ** .5 for i in range(0,256,4)]
        peak = max(bars)
        for i, height in enumerate(bars):
            x = 2 + 2.35*i
            self.hist.create_line(x, 46, x, 46-43*height/peak, width=2, fill=WARN if i >= 57 else ACCENT)
        self.draw()
        if self.pending and requested > self.pending:
            try:
                path = pv.save_sample(sample, pv.LOCAL / "camera-shots")
                self.notice("已保存照片和参数   ·   " + str(path), ACCENT)
            except OSError:
                self.notice("未能完整保存照片和参数，请检查本机目录。", WARN)
            self.pending = None
        if not self.pending:
            self.snap.config(state="normal", bg=ACCENT)
        self.adjust.config(state="normal", bg="#2b3a4d")

    def draw(self):
        from PIL import ImageTk
        c = self.screen
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if not self.current:
            self.photo = None
            c.create_text(w/2, h/2-12, text="松果 CAM   /   本机取景", fill=FG, font=(FONT, 16, "bold"))
            c.create_text(w/2, h/2+23, text="请先退出占用相机的应用，再开始预览", fill=MUTED, font=(FONT, 10))
            return
        image = self.current.picture
        scale = min(w/image.width, h/image.height)
        iw, ih = max(1,int(image.width*scale)), max(1,int(image.height*scale))
        self.photo = ImageTk.PhotoImage(image.resize((iw,ih)))
        c.create_image(w/2,h/2,image=self.photo)
        x,y=(w-iw)/2,(h-ih)/2
        if self.grid.get():
            for f in (1/3,2/3):
                c.create_line(x+iw*f,y,x+iw*f,y+ih,fill="white",stipple="gray50")
                c.create_line(x,y+ih*f,x+iw,y+ih*f,fill="white",stipple="gray50")
        ts = datetime.fromtimestamp(self.current.frame.observed_at_ms/1000).strftime("%H:%M:%S")
        c.create_rectangle(x+10,y+10,x+206,y+36,fill=CANVAS,outline="")
        c.create_text(x+108,y+23,text=f"{image.width} × {image.height}    {ts}",fill=FG,font=("Consolas",11))


def main():
    root = tk.Tk()
    Viewfinder(root)
    root.mainloop()


if __name__ == "__main__":
    main()

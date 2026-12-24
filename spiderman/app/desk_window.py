"""Desktop lamp inspection using a serial worker and existing workflow rules."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tkinter as tk
from tkinter import ttk

from .desk import Desk, STATES, TERMINAL, stamp
from .lamp_host import local_camera
from ..agent.minicpm import MiniCPM
from ..device_adapter.pineacam import PineaCAM


LOCAL = Path(".spiderman/desktop")


class Model:
    def __init__(self, model_id):
        self.model_id = model_id

    def observe(self, jpeg):
        return MiniCPM.from_map(model_id=self.model_id, timeout_s=25).observe(jpeg)


class Window:
    def __init__(self, root):
        self.root, self.pending, self.closing = root, None, False
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.session = self.desk = None
        self.picture = None
        self.state = None
        self.fresh = False
        root.title("松果 CAM  /  离场检查")
        root.geometry("1100x760")
        root.minsize(900, 650)
        root.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(root, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="工作室离场检查", font=("Microsoft YaHei UI", 19, "bold")).pack(anchor="w")
        ttk.Label(body, text="松果 CAM  →  MiniCPM-V  →  本机记录与复查").pack(anchor="w", pady=(3, 12))
        settings = ttk.LabelFrame(body, text="模型连接", padding=10)
        settings.pack(fill="x")
        ttk.Label(settings, text="个人 MAP API Key").grid(row=0, column=0, sticky="w")
        self.key = ttk.Entry(settings, show="*", exportselection=False, width=48)
        self.key.grid(row=0, column=1, sticky="ew", padx=10)
        settings.columnconfigure(1, weight=1)
        self.allow = tk.BooleanVar(value=False)
        ttk.Checkbutton(settings, text="允许检查时将新照片上传 MAP（可能计费）",
                        variable=self.allow, command=self.buttons).grid(row=1, column=1, sticky="w", pady=5)
        ttk.Label(settings, text="拍照只保存本机。检查和复查各重新拍一张，单项结果用于辅助核实。").grid(
            row=2, column=0, columnspan=2, sticky="w")
        self.message = tk.StringVar(value="正在读取本地配置…")
        ttk.Label(body, textvariable=self.message, wraplength=1000).pack(anchor="w", pady=10)
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(0, 10))
        self.controls = {}
        for text, action in [("拍照", "photo"), ("拍照并检查", "inspect"), ("接手", "confirm"),
                             ("处理完成", "handled"), ("拍照复查", "verify"), ("刷新状态", "status"),
                             ("取消本轮", "cancel"), ("新一轮", "new"), ("导出报告", "export")]:
            button = ttk.Button(actions, text=text, command=lambda a=action: self.submit(a))
            button.pack(side="left", padx=(0, 5))
            self.controls[action] = button
        area = ttk.Panedwindow(body, orient="horizontal")
        area.pack(fill="both", expand=True)
        self.photo = ttk.Label(area, text="点击「拍照」查看当前静物画面", anchor="center")
        area.add(self.photo, weight=3)
        panel = ttk.Frame(area)
        area.add(panel, weight=2)
        self.notes = tk.Text(panel, width=45, height=10, wrap="word", font=("Microsoft YaHei UI", 10))
        self.notes.pack(fill="both", expand=True)
        self.notes.configure(state="disabled")
        self.history = ttk.Treeview(body, columns=("time", "state", "count"), height=4, show="headings")
        for c, title in [("time", "本机历史记录"), ("state", "当前状态"), ("count", "检查取证次数")]:
            self.history.heading(c, text=title)
        self.history.pack(side="bottom", fill="x", pady=(10, 0))
        self.location = tk.StringVar(value="照片、检查记录和报告仅保存到 .spiderman/desktop/")
        ttk.Label(body, textvariable=self.location).pack(
            side="bottom", anchor="w", pady=(8, 0), before=self.history)
        area.pack_forget()
        area.pack(fill="both", expand=True)
        self.key.bind("<KeyRelease>", lambda e: self.buttons())
        self.submit("status")
        root.after(100, self.poll)

    def capture(self, task):
        if self.session.process is None:
            self.session.__enter__()
        return self.session(task)

    def perform(self, action, key):
        if self.desk is None:
            host, self.session = local_camera()
            camera = PineaCAM(host["source_id"], self.capture)
            self.desk = Desk(host, camera, Model(host["model_id"]), LOCAL)
        old = os.environ.pop("MODELBEST_API_KEY", None)
        try:
            if action in ("inspect", "verify"):
                if not key or not (key.isascii() and key.isprintable()):
                    raise PermissionError("local MAP credential required")
                os.environ["MODELBEST_API_KEY"] = key
            return self.desk.run(action)
        finally:
            os.environ.pop("MODELBEST_API_KEY", None)
            if old is not None:
                os.environ["MODELBEST_API_KEY"] = old

    def submit(self, action):
        if self.pending or self.closing:
            return
        infer = action in ("inspect", "verify")
        if infer and not (self.allow.get() and self.key.get().strip()):
            self.message.set("请在本机输入 MAP Key 并勾选图片上传，再开始检查。")
            return
        self.message.set("正在拍摄并调用 MiniCPM，请等待…" if infer else
                         "正在拍照，首次会弹出板端 SSH 登录窗口…" if action == "photo" else "正在处理…")
        self.pending = self.worker.submit(self.perform, action, self.key.get().strip() if infer else "")
        self.buttons()

    def buttons(self):
        ready = not self.pending and not self.closing
        infer = ready and self.allow.get() and bool(self.key.get().strip())
        for action, button in self.controls.items():
            allowed = ready
            if action in ("inspect", "verify"):
                allowed = infer and (self.state == "awaiting_verification" if action == "verify" else
                    self.state in ("awaiting_observation", "needs_review") or
                    self.state == "awaiting_confirmation" and not self.fresh)
            elif action == "confirm":
                allowed = ready and self.state == "awaiting_confirmation" and self.fresh
            elif action == "handled":
                allowed = ready and self.state == "handling"
            elif action == "cancel":
                allowed = ready and self.state is not None and self.state not in TERMINAL
            elif action == "new":
                allowed = ready and self.state in TERMINAL
            button.configure(state="normal" if allowed else "disabled")

    def poll(self):
        if self.pending and self.pending.done():
            future, self.pending = self.pending, None
            try:
                result = future.result()
                self.present(result)
            except Exception:
                self.message.set("本次操作未完成。请检查 USB、SSH 登录、相机占用、配置和 MAP Key。可刷新状态后重试。")
            self.buttons()
        if self.closing and self.pending is None:
            # Close the transport off the Tk thread.
            self.worker.submit(self.session.close if self.session else lambda: None)
            self.worker.shutdown(wait=False)
            self.root.destroy()
            return
        self.root.after(100, self.poll)

    def present(self, result):
        case = result["case"]
        self.state, self.fresh = case["state"], result["fresh"]
        failed = result["report"] and result["report"].get("failure")
        self.message.set(("合成演练    " if result["mode"] == "synthetic" else "") +
                         ("本次未取得有效新图，原待办保留。" if failed else
                          "本轮状态    " + STATES[self.state] + "    ·    " + case["case_id"]))
        lines = ["本机操作人  local-operator", "证据时效  " + ("有效" if self.fresh else "暂无有效证据")]
        if case["evidence"]:
            obs = case["evidence"][-1]["observation"]
            finding = {"present": "模型判断灯亮", "absent": "模型判断灯灭",
                       "uncertain": "模型无法确认", "error": "模型调用失败"}[obs["finding"]]
            lines += ["", finding, "原因  " + obs["detail"], "采集时间  " + stamp(obs["observed_at_ms"])]
        if result["report"] and "elapsed_ms" in result["report"]:
            lines += ["推理耗时  " + str(result["report"]["elapsed_ms"]) + " ms"]
        guidance = {
            "awaiting_observation": "点击「拍照并检查」开始本轮检查。",
            "awaiting_confirmation": "点击「接手」，到现场处理。证据过期时先刷新并重新检查。",
            "handling": "现场处理结束后点击「处理完成」。",
            "awaiting_verification": "点击「拍照复查」，取得新的现场证据。",
            "needs_review": "核对机位和目标，点击「拍照并检查」再试。",
            "resolved": "模型结果符合本轮桌灯预期。可开始新一轮。",
            "cancelled": "本轮已取消，可开始新一轮。",
        }[self.state]
        lines += ["", guidance, "", "这里只检查指定桌灯，整间工作室仍需逐项核实。",
                  "历史结案记录不会证明当前灯况。"]
        if result.get("export"):
            self.location.set("报告已保存    " + str(result["export"].resolve()))
        elif result["photo"]:
            self.location.set("本次拍摄    " + stamp(result["photo_meta"]["observed_at_ms"]) +
                              "    ·    " + str(result["photo"]))
        self.notes.configure(state="normal")
        self.notes.delete("1.0", "end")
        self.notes.insert("1.0", "\n".join(lines))
        self.notes.configure(state="disabled")
        self.history.delete(*self.history.get_children())
        for item in result["cases"]:
            self.history.insert("", "end", values=(stamp(item["history"][0]["at_ms"]),
                                STATES[item["state"]], len(item["evidence"])))
        if failed:
            self.picture = None
            self.photo.configure(image="", text="本次未取得有效新图")
        if result["photo"]:
            from PIL import Image, ImageTk
            with Image.open(result["photo"]) as im:
                picture = im.convert("RGB")
            picture.thumbnail((600, max(130, self.photo.winfo_height() - 12)))
            self.picture = ImageTk.PhotoImage(picture)
            self.photo.configure(image=self.picture, text="")

    def close(self):
        self.closing = True
        self.key.delete(0, "end")
        self.message.set("正在完成当前操作并释放相机连接，请稍候…")
        self.buttons()


def main():
    root = tk.Tk()
    Window(root)
    root.mainloop()


if __name__ == "__main__":
    main()

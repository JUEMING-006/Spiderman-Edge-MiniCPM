"""Optional Tk desktop view. The CLI and the decision core do not require Tk."""
from pathlib import Path

from .quick import CHOICES, STATES, summary


def build_window(root, checks):
    import tkinter as tk
    from tkinter import filedialog, ttk

    root.title("Spiderman-Edge  ·  工作室离场检查")
    root.configure(bg="#f3f6fa")
    root.option_add("*Font", ("Microsoft YaHei UI", 10))
    root.resizable(False, False)
    ink, muted = "#132a44", "#516579"
    paper = "#ffffff"
    layout = tk.Frame(root, bg="#f3f6fa", padx=26, pady=20)
    layout.pack(fill="both", expand=True)
    root.minsize(510, 1)
    tk.Label(layout, text="工作室离场检查", bg="#f3f6fa", fg=ink,
             font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w")
    tk.Label(layout, text="本机单次检查   /   未连接摄像头、通知或设备控制",
             bg="#f3f6fa", fg=muted).pack(anchor="w", pady=(2, 14))
    form = tk.Frame(layout, bg=paper, padx=16, pady=10)
    form.pack(fill="x")
    fields = {}
    output = tk.StringVar()
    footer = tk.StringVar()

    def edit():
        output.set("正在填写自报清单\n\n请按提交时的情况选择，未填项将保留为待核实。")
        footer.set("尚未保存")

    for row, check in enumerate(checks.scene["checks"]):
        key = check["check_id"]
        fields[key] = tk.StringVar(value="")
        tk.Label(form, text=check["target"], width=12, anchor="w", fg=ink, bg=paper).grid(
            row=row, column=0, sticky="w", pady=6)
        for col, value in enumerate((*CHOICES[check["expected_state"]], "uncertain"), 1):
            tk.Radiobutton(form, text=STATES[value], value=value, variable=fields[key],
                           command=edit, bg=paper, fg=ink, activebackground=paper,
                           selectcolor="#e5f3ff").grid(row=row, column=col, sticky="w", padx=10)

    def show(action):
        try:
            report = action()
        except (ValueError, OSError) as exc:
            output.set("未生成结果\n\n" + str(exc)[:90])
            footer.set("请检查输入或保存目录后重试")
            return
        for field in fields.values():
            field.set("")
        output.set(summary(report))
        footer.set("示例不保存" if report["mode"] == "sample" else f"本次快照已保存至 {checks.folder}")

    def submit():
        states = {key: field.get() for key, field in fields.items() if field.get()}
        show(lambda: checks.submit(states))

    def load_file():
        path = filedialog.askopenfilename(parent=root, title="导入工作室观察批次",
                                          filetypes=[("JSON", "*.json")])
        if path:
            show(lambda: checks.load(Path(path)))

    actions = tk.Frame(layout, bg="#f3f6fa")
    actions.pack(fill="x", pady=14)
    tk.Button(actions, text="提交当前自报", command=submit, bg="#155ca2", fg="white",
              activebackground="#11497c", activeforeground="white", relief="flat",
              padx=16, pady=5).pack(side="left")
    ttk.Button(actions, text="导入观察文件", command=load_file).pack(side="left", padx=12)
    ttk.Button(actions, text="查看示例", command=lambda: show(checks.sample)).pack(side="right")
    tk.Label(layout, textvariable=output, bg="#e2edf7", fg=ink, justify="left",
             anchor="w", padx=16, pady=12, wraplength=440, height=6).pack(fill="x")
    tk.Label(layout, textvariable=footer, fg=muted, bg="#f3f6fa",
             wraplength=440).pack(anchor="w", pady=(8, 0))
    show(checks.sample)


def launch(checks):
    try:
        import tkinter as tk
    except ImportError as exc:
        raise ValueError("桌面窗口需要 Python 的 Tk 组件，也可使用 quick --input 处理文件") from exc
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise ValueError("无法打开桌面窗口，可使用 quick --input 处理文件") from exc
    build_window(root, checks)
    root.mainloop()

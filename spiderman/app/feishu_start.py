"""Interactive desktop startup with optional Windows team credentials."""
from contextlib import closing, nullcontext
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .desktop_start import AlreadyRunning, open_watch, single_instance, watch_ready
from .feishu_service import Pairing, load_bot, start_service
from .lamp_host import local_camera
from ..notifications.team_credentials import TeamLogin, TeamVault, VaultError


LOCAL = Path(".spiderman")
BOT = LOCAL / "feishu.local.json"
DATABASE = LOCAL / "feishu.sqlite"


def camera_settings():
    return local_camera(LOCAL)


class LaunchStatus:
    """Only persist an explicitly requested update after the first connection."""

    def __init__(self, mode, pending=None):
        self.mode = mode
        self.pending = pending
        self.started = False
        self.last = None

    def __call__(self, connected, phase):
        if self.last == (connected, phase):
            return
        self.last = (connected, phase)
        label = "已连接" if connected else ("重连中" if self.started else "启动中")
        mode = {"live": "真机值守", "replay": "模拟回放", "voice": "语音留言试验"}.get(self.mode, "私聊")
        print(" · ".join(filter(None, ("飞书" + label, mode, phase))), flush=True)
        if not connected or self.started:
            return
        self.started = True
        if self.pending:
            login, self.pending = self.pending, None
            vault = TeamVault.local(LOCAL / "team")
            try:
                if not vault:
                    raise VaultError
                vault.save(login)
                print("已记住此工作区的飞书应用凭据。", flush=True)
            except VaultError:
                print("凭据未能保存，本次连接仍可使用。", flush=True)
        if self.mode not in ("live", "replay"):
            return
        if phase in ("待设防", "已设防"):
            print("已检测到正在取景的窗口，请继续使用原窗口。", flush=True)
        else:
            try:
                if not open_watch(LOCAL, self.mode == "replay"):
                    print("值守窗口已打开，请切换到原窗口。", flush=True)
            except OSError:
                print("请手动打开 " + ("Replay.cmd" if self.mode == "replay" else "Watch.cmd"), flush=True)


def dialog(model, paired, finished, *, team=False):
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("Spiderman Edge  /  " + ("飞书团队私聊" if team else "飞书私聊"))
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=22)
    frame.pack()
    heading = "继续已绑定的私聊" if paired else "首次连接飞书机器人"
    ttk.Label(frame, text=heading, font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
    hint = tk.StringVar(value="凭据只在本次运行中使用。关闭本窗口可取消启动。")
    ttk.Label(frame, textvariable=hint).pack(anchor="w", pady=(5, 10))

    def field(title, masked=True):
        ttk.Label(frame, text=title).pack(anchor="w")
        entry = ttk.Entry(frame, show="*" if masked else "", width=64, exportselection=False)
        entry.pack(fill="x", pady=(3, 8))
        return entry

    app = field("飞书 App ID", False)
    secret = field("飞书 App Secret")
    remember = tk.BooleanVar()
    saved = None
    editing = True
    if team:
        vault = TeamVault.local(LOCAL / "team")
        failed = False
        if vault:
            try:
                saved = vault.read()
            except VaultError:
                failed = True
        editing = not saved
        row = ttk.Frame(frame)
        row.pack(fill="x")

        def refresh():
            using = saved and remember.get() and not editing
            for entry in (app, secret):
                entry.configure(state="disabled" if using else "normal")
            if using:
                hint.set("已记住此工作区的团队应用。取消勾选可临时手动登录。")
            elif failed:
                hint.set("无法读取已保存的凭据，请手动填写或清除后重试。")
            elif remember.get():
                hint.set("连接成功后将保存或更新当前 Windows 用户的飞书应用凭据。")
            else:
                hint.set("手动登录仅本次有效。已保存的凭据需点「清除」删除。")

        def update():
            nonlocal editing
            editing = True
            remember.set(True)
            refresh()
            app.focus_set()

        def clear():
            nonlocal saved, failed, editing
            if not messagebox.askyesno("清除凭据", "删除此工作区记住的飞书应用凭据？私聊绑定会保留。", parent=root):
                return
            try:
                vault.clear()
            except VaultError:
                hint.set("清除失败，原凭据可能仍存在。请检查 Windows 凭据管理器。")
                return
            saved, failed, editing = None, False, True
            remember.set(False)
            refresh()
            for entry in (app, secret):
                entry.delete(0, "end")
            change.configure(state="disabled")
            remove.configure(state="disabled")
            hint.set("已清除凭据。私聊绑定已保留。")
            app.focus_set()

        if vault:
            remember.set(bool(saved))
            ttk.Checkbutton(row, text="记住凭据 · 仅当前 Windows 用户", variable=remember,
                            command=refresh).pack(side="left")
            change = ttk.Button(row, text="更新", command=update, state="normal" if saved else "disabled")
            remove = ttk.Button(row, text="清除", command=clear, state="normal" if saved or failed else "disabled")
            remove.pack(side="right")
            change.pack(side="right", padx=5)
            refresh()
        else:
            hint.set("凭据管理器不可用，请手动登录。凭据仅本次有效。")
    photo, infer, new = tk.BooleanVar(), tk.BooleanVar(), tk.BooleanVar()
    ttk.Separator(frame).pack(fill="x", pady=9)
    ttk.Label(frame, text="默认只回复「状态」。以下桌灯选项需停止预览并对准无人静物。").pack(anchor="w")
    ttk.Checkbutton(frame, text="拍照    允许拍摄新照片并发到绑定的飞书私聊", variable=photo).pack(anchor="w", pady=5)
    ttk.Checkbutton(frame, text="检查与复查    允许拍摄并上传 MAP，飞书只回摘要（可能计费）",
                    variable=infer, command=lambda: key.configure(
                        state="normal" if infer.get() else "disabled")).pack(anchor="w")
    key = field("个人 MAP API Key  ·  " + model)
    key.configure(state="disabled")
    watch = tk.StringVar(value="")
    button = tk.StringVar(value="启动私聊服务")
    cards, photos = tk.BooleanVar(), tk.BooleanVar()
    voice = tk.BooleanVar()
    if paired and team:
        ttk.Separator(frame).pack(fill="x", pady=9)
        ttk.Checkbutton(frame, text="语音留言试验    允许绑定私聊在板端播放短语音（先停止预览）",
                        variable=voice).pack(anchor="w")
        ttk.Label(frame, text="值守联动会向绑定私聊发提醒。打开窗口后需手动开始预览或回放。").pack(anchor="w")
        modes = ttk.Frame(frame)
        modes.pack(fill="x", pady=5)
        for title, mode in (("关闭联动", ""), ("模拟回放", "replay"), ("真机值守", "live")):
            ttk.Radiobutton(modes, text=title, variable=watch, value=mode,
                            command=lambda: button.set({"live": "一键启动 · 真机值守", "replay": "一键启动 · 模拟回放"}
                                                       .get(watch.get(), "启动私聊服务"))).pack(side="left", padx=6)
        ttk.Checkbutton(frame, text="值守事件使用飞书卡片（需配置卡片回调）", variable=cards).pack(anchor="w")
        ttk.Checkbutton(frame, text="允许私聊申请值守回图（每张须电脑确认）", variable=photos).pack(anchor="w")
    if finished:
        ttk.Checkbutton(frame, text="上次已结束，创建新一轮检查并保留历史记录", variable=new).pack(anchor="w")
    message = ttk.Label(frame, foreground="#a8281e")
    message.pack(anchor="w", pady=5)
    chosen = {}

    def launch():
        reuse = saved and remember.get() and not editing
        value = key.get().strip() if infer.get() else ""
        try:
            login = saved if reuse else TeamLogin(app.get().strip(), secret.get().strip())
        except ValueError:
            message.configure(text="请核对飞书应用的 App ID 与 App Secret。")
            return
        if infer.get() and not (value and value.isascii() and value.isprintable()):
            message.configure(text="启用检查需要填写个人 MAP API Key。")
            return
        if watch.get() and (photo.get() or infer.get() or new.get()):
            message.configure(text="启用值守联动时请取消桌灯拍摄、检查和新一轮选项。")
            return
        if not watch.get() and (cards.get() or photos.get()):
            message.configure(text="请先选择模拟回放或真机值守。")
            return
        if voice.get() and (watch.get() or photo.get() or infer.get() or new.get()):
            message.configure(text="语音试验单独运行，请关闭值守联动、桌灯拍摄、检查和新一轮。")
            return
        if voice.get():
            try:
                import av
            except (ImportError, OSError):
                message.configure(text="语音依赖不可用，请先安装 requirements-media.txt。")
                return
        if watch.get() and not watch_ready():
            message.configure(text="值守依赖不可用，请先安装 requirements-watch.txt。")
            return
        chosen.update(voice=voice.get(), cards=cards.get(), photos=photos.get(),
                      app_id=login.app_id, secret=login.secret, remember=remember.get() and not reuse,
                      map_key=value, photo=photo.get(), new=new.get(), watch=watch.get())
        root.destroy()

    ttk.Button(frame, textvariable=button, command=launch).pack(fill="x", ipady=5)
    app.focus_set()
    root.mainloop()
    return chosen


def finished_case(case_id, database=None):
    database = database or DATABASE
    if not database.exists():
        return False
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT payload FROM workflows WHERE case_id=?", (case_id,)).fetchone()
        return bool(row and json.loads(row[0])["state"] in ("resolved", "cancelled"))


def save_next(bot, path):
    temp = path.with_suffix(".tmp-" + uuid4().hex)
    temp.write_text(json.dumps(bot, indent=2), encoding="utf-8")
    temp.replace(path)


def main(*, team=False):
    try:
        with single_instance(LOCAL / "team" / "launcher.lock") if team else nullcontext():
            return run(team)
    except AlreadyRunning:
        print("该团队启动器或飞书应用已在运行。请切换到原窗口，切换模式请先按 Ctrl+C 停止服务。")
        return 1
    except OSError:
        print("无法锁定本机工作目录，请检查目录的读写权限。")
        return 1


def run(team):
    try:
        if version("lark-oapi") != "1.9.0":
            raise PackageNotFoundError
    except PackageNotFoundError:
        print("请在项目虚拟环境中安装 requirements-feishu.txt。")
        return 1
    try:
        host, camera = camera_settings()
        bot_path = LOCAL / "team" / BOT.name if team else BOT
        database = LOCAL / "team" / DATABASE.name if team else DATABASE
        bot = load_bot(bot_path) if bot_path.exists() else None
        finished = bool(bot and finished_case(bot["case_id"], database))
        options = dialog(host["model_id"], bot is not None, finished, team=team)
        if not options:
            return 0
        bot_path.parent.mkdir(parents=True, exist_ok=True)
        login = TeamLogin(options["app_id"], options["secret"])
        photo, infer = options["photo"], bool(options["map_key"])
        mode = options.get("watch")
        voice = options.get("voice", False)
        if voice and (not team or not bot or mode or photo or infer or options["new"]
                      or options.get("cards") or options.get("photos")):
            raise ValueError("voice requires a paired team and exclusive playback mode")
        watch = None
        if mode:
            if not team or not bot or mode not in ("replay", "live") or photo or infer:
                raise ValueError("invalid watch mode")
            replay = mode == "replay"
            watch = (LOCAL / ("watch-replay.db" if replay else "watch.db"), replay)
        if photo or infer:
            print("正在登录相机，密码仅在本机 SSH 窗口输入。此时不会拍照。", flush=True)
        with camera if photo or infer else nullcontext() as capture:
            new_case = finished and options["new"]
            if new_case:
                bot["case_id"] = "lamp-" + uuid4().hex[:12]
            print("飞书启动中。请保留此窗口，按 Ctrl+C 停止。", flush=True)
            if not bot:
                print("在飞书后台保存长连接，订阅「接收消息」并发布测试版本。", flush=True)
            voice_player = None
            if voice:
                from ..device_adapter.speaker import Speaker
                voice_player = Speaker(camera.command, camera.env, host["source_id"])
                print("已允许绑定私聊请求板端播放，最长 10 秒。触屏停止功能待真机验证。", flush=True)
            if watch:
                if options.get("photos"):
                    print("可申请    查看抓拍  获取新图    每张须电脑确认", flush=True)
                print(("模拟回放" if replay else "真机值守") + "    状态  异常  查看异常  确认处理  申请复查", flush=True)
            else:
                print("已启用指令    状态" + ("  拍照" if photo else "")
                      + ("  检查  接手  处理完成  复查" if infer else ""), flush=True)
            pending = login if team and options.get("remember") else None
            start_service(host, bot, database, serve=True, allow_photo=photo, allow_map=infer,
                          login=login, map_key=options["map_key"],
                          on_status=LaunchStatus("voice" if voice else mode, pending) if team else None,
                          pairing=None if bot else Pairing(bot_path), capture=capture,
                          on_bound=(lambda: save_next(bot, bot_path)) if new_case else None, watch=watch,
                          voice_player=voice_player,
                          watch_cards=options.get("cards", False), watch_photos=options.get("photos", False))
    except KeyboardInterrupt:
        return 0
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        if isinstance(exc, OSError):
            print("无法读取配置或连接松果 CAM。请检查 USB、SSH 登录及板端脚本。")
        else:
            print("启动失败，请核对应用凭据、网络、配置和待办绑定。详见 docs/feishu-bot.md。")
        return 1
    return 0


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="启动飞书私聊服务")
    parser.add_argument("--team", action="store_true", help="为团队应用使用独立的绑定与数据库")
    raise SystemExit(main(team=parser.parse_args().team))

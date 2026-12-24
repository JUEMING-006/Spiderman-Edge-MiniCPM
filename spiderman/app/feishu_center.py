"""Explicit Feishu integration for a simulated camera behind an existing HTTPS proxy."""
import argparse
import asyncio
import os
from pathlib import Path
from threading import Thread

from aiohttp import web

from .center import Center
from .center_settings import LOCAL_PREFERENCES
from .controller import now_ms
from .desktop_start import AlreadyRunning, receiver_lock
from .feishu_service import load_bot
from ..notifications.feishu_sdk import run_bot
from ..notifications.feishu_web import Portal
from ..notifications.team_credentials import TeamLogin, TeamVault, VaultError


async def serve(portal):
    center = Center(portal=portal, settings_path=LOCAL_PREFERENCES.with_name("feishu-settings.json"))
    runner = web.AppRunner(center.application(), access_log=None)
    await runner.setup()
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    queue = asyncio.Queue(8)
    output = None
    started = now_ms()

    def ready(adapter):
        nonlocal output
        output = adapter

    def enqueue(payload, generation):
        if not queue.full():
            queue.put_nowait((payload, generation))

    def receive(payload):
        if output and output.is_connected():
            loop.call_soon_threadsafe(enqueue, payload, output.disconnects)

    def bot():
        try:
            run_bot(portal.app_id, portal.secret, receive, ready)
        except Exception:
            print("飞书收件服务启动失败。", flush=True)
        finally:
            if not loop.is_closed():
                loop.call_soon_threadsafe(stopped.set)

    async def worker():
        while True:
            payload, generation = await queue.get()
            if not output.is_connected() or generation != output.disconnects:
                continue
            try:
                card = portal.request_card(payload, now_ms(), since=max(started, output.reconnected_at))
            except (ValueError, PermissionError):
                continue
            if card:
                receipt = await asyncio.to_thread(output.send_card, portal.scope.chat_id, card)
                print("值守中心入口卡片", receipt.status, flush=True)

    task = asyncio.create_task(worker())
    try:
        await web.TCPSite(runner, "127.0.0.1", 8767).start()
        Thread(target=bot, daemon=True).start()
        print("模拟设备服务已启动，等待绑定私聊发送「值守中心」。Ctrl+C 退出。", flush=True)
        await stopped.wait()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()


def login(team):
    if team:
        vault = TeamVault.local(Path(".spiderman/team"))
        saved = vault and vault.read()
        if not saved:
            raise VaultError("team login unavailable")
        return saved
    return TeamLogin(os.environ.get("FEISHU_APP_ID", "").strip(),
                     os.environ.get("FEISHU_APP_SECRET", "").strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="external HTTPS origin of the dedicated proxy")
    parser.add_argument("--binding", type=Path, default=Path(".spiderman/team/feishu.local.json"))
    parser.add_argument("--team-login", action="store_true", help="use the saved Windows team login")
    args = parser.parse_args()
    try:
        credentials = login(args.team_login)
    except (ValueError, VaultError):
        parser.error("请检查团队登录或飞书应用环境变量，勿将密钥写入命令参数。")
    try:
        portal = Portal(args.origin, credentials.app_id, credentials.secret, load_bot(args.binding))
        with receiver_lock(credentials.app_id):
            asyncio.run(serve(portal))
    except AlreadyRunning:
        parser.error("同一飞书应用已有收件服务。")
    except (OSError, ValueError):
        parser.error("请检查 HTTPS 地址、私聊绑定文件和本机端口。")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

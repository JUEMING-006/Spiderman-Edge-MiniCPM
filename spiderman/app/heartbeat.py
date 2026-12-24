"""Two-process loopback rehearsal. Sends timestamps only, never opens a camera."""
import argparse
import asyncio
from datetime import datetime
import os
from pathlib import Path
import secrets
import sqlite3

from .controller import now_ms

URL = "http://127.0.0.1:8766/heartbeat"


class Monitor:
    def __init__(self):
        self.last = self.frame = None
        self.lost = self.stale = False

    def tick(self, now):
        if self.last is not None and now-self.last >= 30000 and not self.lost:
            self.lost = True
            return "心跳失联"
        if (not self.lost and not self.stale and self.frame is not None
                and now-self.frame >= 30000):
            self.stale = True
            return "画面中断"

    def accept(self, event, now):
        if (not isinstance(event, dict) or set(event) != {"version", "sent", "frame"}
                or event["version"] != "heartbeat-v1"):
            raise ValueError("invalid heartbeat")
        sent, frame = event["sent"], event["frame"]
        if (type(sent) is not int or not 0 <= now-sent < 10000
                or self.last is not None and sent <= self.last
                or frame is not None and (type(frame) is not int or not 0 <= frame <= sent)):
            raise ValueError("invalid timestamp")
        was_lost, was_stale = self.lost, self.stale
        self.last, self.lost = sent, False
        if frame is not None and (self.frame is None or frame > self.frame):
            self.frame = frame
        self.stale = self.frame is None or now-self.frame >= 30000
        if was_lost:
            return "心跳恢复 · 中断期间为历史记录" + ("，画面仍不可用" if self.stale else "")
        if was_stale != self.stale:
            return "画面中断" if self.stale else "画面恢复 · 先前事件为历史记录"


def application(key):
    from aiohttp import web
    from ..notifications.feishu_input import decode_payload
    monitor = Monitor()
    app = web.Application(client_max_size=512)

    def report(change):
        if change:
            last = (datetime.fromtimestamp(monitor.frame/1000).isoformat(timespec="seconds")
                    if monitor.frame is not None else "无")
            print(f"本机演练 · {change} · 最后有效帧 {last}", flush=True)

    async def receive(request):
        provided = request.headers.get("Authorization", "")
        if not provided.isascii() or not secrets.compare_digest(provided, "Bearer "+key):
            raise web.HTTPForbidden()
        try:
            event = decode_payload(await request.read())
            now = now_ms()
            report(monitor.tick(now))
            report(monitor.accept(event, now))
        except ValueError:
            raise web.HTTPBadRequest() from None
        return web.Response(status=204)

    async def poll():
        while True:
            report(monitor.tick(now_ms()))
            await asyncio.sleep(.5)

    async def lifecycle(_):
        task = asyncio.create_task(poll())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    app.cleanup_ctx.append(lifecycle)
    app.router.add_post("/heartbeat", receive)
    return app


def frame_time():
    path = Path(".spiderman/watch.db").resolve()
    try:
        db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.5)
        try:
            row = db.execute("SELECT at FROM watch_state WHERE id=1 AND armed=1").fetchone()
            return row[0] if row else None
        finally:
            db.close()
    except sqlite3.Error:
        return None


async def send(key, synthetic):
    from aiohttp import ClientError, ClientSession, ClientTimeout
    async with ClientSession(timeout=ClientTimeout(total=3)) as session:
        while True:
            start = asyncio.get_running_loop().time()
            frame = now_ms() if synthetic else frame_time()
            event = dict(version="heartbeat-v1", sent=now_ms(), frame=frame)
            try:
                async with session.post(URL, json=event, allow_redirects=False,
                                        headers={"Authorization": "Bearer "+key}) as response:
                    if response.status != 204:
                        print("心跳未被接受", flush=True)
            except (ClientError, TimeoutError):
                print("心跳服务不可用", flush=True)
            await asyncio.sleep(max(0, start+10-asyncio.get_running_loop().time()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("listen", "send", "synthetic"))
    args = parser.parse_args()
    key = os.environ.get("SPIDERMAN_HEARTBEAT_KEY", "")
    if not key.isascii() or not key.isalnum() or len(key) < 24:
        parser.error("set SPIDERMAN_HEARTBEAT_KEY to at least 24 ASCII letters/digits")
    if args.mode == "listen":
        from aiohttp import web
        web.run_app(application(key), host="127.0.0.1", port=8766, access_log=None)
    else:
        asyncio.run(send(key, args.mode == "synthetic"))


if __name__ == "__main__":
    main()

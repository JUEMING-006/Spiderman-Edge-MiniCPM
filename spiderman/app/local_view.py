"""One loopback viewer of the existing, unarmed CAM preview."""
import asyncio
from pathlib import Path
import threading
import time
import webbrowser

from .intercom import Grant


class LocalView:
    def __init__(self):
        self.grant = Grant()
        self.latest = None
        self.closed = threading.Event()
        self.problem = ""
        self.thread = threading.Thread(target=self._run, daemon=True)

    def publish(self, sample):
        if not self.closed.is_set():
            self.latest = (sample.received, sample.frame.jpeg)

    def stop(self):
        self.closed.set()
        self.latest = None

    def _run(self):
        try:
            from aiohttp import web
            asyncio.run(self._serve(web))
        except ImportError:
            self.problem = "浏览器查看需要安装 requirements-media.txt。"
        except Exception:
            self.problem = "无法启动本机查看，请检查浏览器或本机连接。"
        finally:
            self.stop()

    def _live(self):
        frame = self.latest
        now = time.monotonic()
        return (not self.closed.is_set() and now < self.grant.deadline
                and frame is not None and 0 <= now - frame[0] < 2)

    async def _serve(self, web):
        page = Path(__file__).with_name("local_view.html").read_bytes()
        origin = None

        async def index(request):
            if "http://" + request.host != origin or self.grant.used or not self._live():
                raise web.HTTPForbidden()
            return web.Response(body=page, content_type="text/html", charset="utf-8", headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Permissions-Policy": "camera=(), microphone=(), display-capture=()",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
                    "connect-src " + origin.replace("http:", "ws:"),
            })

        async def video(request):
            if ("http://" + request.host != origin or request.headers.get("Origin") != origin
                    or self.grant.used or not self._live()):
                raise web.HTTPForbidden()
            ws = web.WebSocketResponse(max_msg_size=128, compress=False, timeout=.3)
            await ws.prepare(request)
            try:
                message = await ws.receive(timeout=3)
                self.grant.claim(message.data)
            except (PermissionError, asyncio.TimeoutError):
                await ws.close(code=1008)
                return ws
            incoming = asyncio.create_task(ws.receive(timeout=2))
            try:
                await ws.send_str(str(int(1000 * (self.grant.deadline - time.monotonic()))))
                previous = None
                while self._live():
                    if (await incoming).data != "next":
                        break
                    # A tab may close while the camera is between frames.
                    incoming = asyncio.create_task(ws.receive(timeout=2))
                    while self._live():
                        frame = self.latest
                        if not frame or frame[0] != previous:
                            break
                        await asyncio.wait({incoming}, timeout=.02)
                        if incoming.done():
                            return ws
                    frame = self.latest
                    if not frame or not self._live():
                        break
                    previous, jpeg = frame
                    await asyncio.wait_for(ws.send_bytes(jpeg), .5)
            except (asyncio.TimeoutError, ConnectionError):
                pass
            finally:
                self.stop()
                incoming.cancel()
                await asyncio.gather(incoming, return_exceptions=True)
                await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/", index)
        app.router.add_get("/video", video)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=.3)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            origin = "http://127.0.0.1:" + str(runner.addresses[0][1])
            if self._live() and not webbrowser.open(origin + "/#" + self.grant.token):
                self.problem = "默认浏览器未打开，请检查本机设置。"
                return
            while self._live():
                await asyncio.sleep(.05)
        finally:
            self.grant.revoke()
            await runner.cleanup()

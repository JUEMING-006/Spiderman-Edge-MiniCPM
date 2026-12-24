"""Loopback camera rehearsal. Optional Feishu authentication requires an explicit portal."""
import asyncio
import secrets
from pathlib import Path
import time

from aiohttp import web

from .intercom import Grant
from .center_settings import LOCAL_PREFERENCES
from .media_demo import Demo
from .watch import WatchError
from ..mocks.center import Studio, image_url
from ..notifications.feishu_input import decode_payload
from ..notifications.feishu_web import CHALLENGE, SESSION


class Center:
    def __init__(self, *, clock=time.monotonic, portal=None, settings_path=None):
        self.portal = portal
        self.studio = Studio(clock, seed=True, settings_path=settings_path)
        self.entry = Grant(clock=clock)
        self.session = None
        self.expires = 0
        self.media = None
        self.lock = asyncio.Lock()

    def authorized(self, request):
        key = request.cookies.get(SESSION, "") if self.portal else request.headers.get("X-Studio", "")
        return (self.session and key.isascii() and secrets.compare_digest(key, self.session)
                and self.entry.clock() < self.expires)

    async def stop(self):
        if self.media:
            old, self.media = self.media, None
            await old.close()

    async def api(self, request):
        async with self.lock:
            try:
                data = decode_payload(await request.read())
                op = data.get("op")
                if op == "enter":
                    if self.portal:
                        raise web.HTTPForbidden()
                    self.entry.claim(data.get("ticket"))
                    self.expires = self.entry.clock()+1800
                    self.session = secrets.token_urlsafe(32)
                    return web.json_response({"session": self.session})
                if not self.authorized(request):
                    raise web.HTTPForbidden()
                if op == "logout":
                    self.session = None
                    await self.stop()
                    response = web.json_response({"closed":True})
                    if self.portal:
                        response.set_cookie(SESSION, "", secure=True, httponly=True, max_age=0)
                    return response
                return web.json_response(await self.perform(op, data))
            except WatchError as err:
                return web.json_response({"error": str(err)}, status=409)
            except PermissionError:
                raise web.HTTPForbidden() from None
            except (ValueError, TypeError, KeyError):
                raise web.HTTPBadRequest() from None

    async def perform(self, op, data):
        s = self.studio
        extra = {}
        if op == "state":
            pass
        elif op == "settings":
            s.configure(data["preferences"])
        elif op == "zones":
            if self.media:
                # Include the handshake window before the viewer claims its token.
                grant = self.media.grant
                if not grant.closed and grant.clock() < grant.deadline:
                    raise WatchError("请先结束实时查看")
                await self.stop()
            s.set_zones(data["zones"])
            extra["notice"] = "区域设置已保存"
        elif op == "connection" and type(data["online"]) is bool:
            s.connection(data["online"])
            if not s.online:
                await self.stop()
        elif op == "scene":
            previous = s.kind
            s.change(data["kind"])
            if previous == s.kind:
                extra["notice"] = "已在当前场景"
            elif s.kind != "normal":
                row = s.history.recent()[0]
                extra["notice"] = s.decisions[row["code"]]
        elif op == "button":
            command = s.control(data["value"])
            if command == "关闭值守":
                await self.stop()
            elif command == "查看现场":
                if self.media and self.media.grant.active():
                    raise WatchError("已有观看会话，请先结束")
                await self.stop()
                self.media = Demo(s.video)
                remaining = self.expires-self.entry.clock()
                self.media.grant.deadline = time.monotonic()+min(120, remaining)
                extra["viewer"] = self.media.grant.token
                extra["startedAt"] = s.now()
            elif command == "拍照":
                extra["photo"] = image_url(s.photo)
                s.photo = None
        elif op == "end":
            await self.stop()
        elif op in ("event", "detail", "review", "inspect"):
            code = data["code"]
            if op == "event":
                value = data["value"]
                if not isinstance(value, dict) or value.get("code") != code:
                    raise ValueError
                started = s.act(value)
                if started:
                    await asyncio.sleep(.21)
                    s.compare(code, started)
            elif op == "review":
                s.review(code, data["result"])
            elif op == "inspect":
                s.inspect(code)
            extra["detail"] = s.detail(code)
        else:
            raise ValueError
        if s.armed and op in ("state", "scene", "button", "end", "zones") and "viewer" not in extra:
            s.pulse()
            frame = s.capture().frame
            extra["preview"] = image_url(frame.jpeg)
            extra["previewAt"] = frame.observed_at_ms
        return {**s.state(), **extra}

    async def offer(self, request):
        if not self.authorized(request) or not self.media or not self.studio.armed:
            raise web.HTTPForbidden()
        return await self.media.offer(request)

    async def callback(self, request):
        query = request.query
        try:
            if ("error" in query or len(query.getall("code", [])) != 1
                    or len(query.getall("state", [])) != 1):
                raise PermissionError
            await self.portal.verify(request.cookies.get(CHALLENGE), query["state"], query["code"])
        except PermissionError:
            return web.Response(status=403, text="飞书授权未通过，请使用原绑定账号重新打开卡片。")
        async with self.lock:
            await self.stop()
            self.session = secrets.token_urlsafe(32)
            self.expires = self.entry.clock()+1800
            response = web.Response(status=303, headers={"Location":"/"})
            response.set_cookie(CHALLENGE, "", max_age=0, secure=True, httponly=True)
            response.set_cookie(SESSION, self.session, max_age=1800, secure=True,
                                httponly=True, samesite="Lax")
            return response

    def application(self):
        @web.middleware
        async def local(request, handler):
            port = request.transport.get_extra_info("sockname")[1]
            origin = self.portal.origin if self.portal else f"http://127.0.0.1:{port}"
            if request.host != origin.split("://")[1] or (request.method == "POST" and
                                                           request.headers.get("Origin") != origin):
                raise web.HTTPForbidden()
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                response = web.Response(status=exc.status, text=exc.reason)
            response.headers.update({
                "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                "Permissions-Policy": "camera=(), microphone=()",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                                           "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            })
            return response

        async def asset(request):
            if self.portal and request.path == "/" and not self.authorized(request):
                try:
                    key, url = self.portal.start()
                except PermissionError:
                    raise web.HTTPTooManyRequests() from None
                response = web.Response(status=302, headers={"Location":url})
                response.set_cookie(CHALLENGE, key, max_age=180, secure=True,
                                    httponly=True, samesite="Lax")
                return response
            name, mime = {"/": ("center.html", "text/html"), "/center.js": ("center.js", "text/javascript"),
                          "/center.css": ("center.css", "text/css")}[request.path]
            return web.Response(text=Path(__file__).with_name(name).read_text("utf8"), content_type=mime)

        async def heartbeat():
            while True:
                self.studio.pulse()
                if self.session and self.entry.clock() >= self.expires:
                    self.session = None
                    await self.stop()
                await asyncio.sleep(.5)

        async def lifecycle(app):
            task = asyncio.create_task(heartbeat())
            yield
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self.stop()
            self.studio.chat.close()

        app = web.Application(middlewares=[local], client_max_size=65536)
        for path in ("/", "/center.js", "/center.css"):
            app.router.add_get(path, asset)
        app.router.add_post("/api", self.api)
        app.router.add_post("/offer", self.offer)
        if self.portal:
            app.router.add_get("/oauth/callback", self.callback)
        app.cleanup_ctx.append(lifecycle)
        return app


async def run():
    import webbrowser
    center = Center(settings_path=LOCAL_PREFERENCES)
    runner = web.AppRunner(center.application(), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        origin = f"http://127.0.0.1:{runner.addresses[0][1]}"
        webbrowser.open(origin + "/#" + center.entry.token)
        print("已启动本机值守中心 · 仅合成演练 · 按 Ctrl+C 退出。", flush=True)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass

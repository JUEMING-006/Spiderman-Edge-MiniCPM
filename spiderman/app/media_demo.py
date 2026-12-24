"""Loopback-only WebRTC rehearsal. No camera, board, Feishu or external ICE servers."""
import asyncio
from fractions import Fraction
from pathlib import Path
import time

from aiohttp import web
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.mediastreams import MediaStreamError
from av import VideoFrame

from .intercom import Grant, Intercom
from ..mocks.intercom import Meter, scene
from ..mocks.voice import tone


class LiveVideo(VideoStreamTrack):
    def __init__(self, grant, source):
        super().__init__()
        self.grant, self.source = grant, source
        self.started = time.monotonic()
        self.due = self.started

    async def recv(self):
        await asyncio.sleep(max(0, self.due-time.monotonic()))
        if not self.grant.active():
            raise MediaStreamError
        now = time.monotonic()
        self.due = now + .2
        image = self.source(now-self.started)
        if image is None:
            self.grant.revoke()
            raise MediaStreamError
        frame = VideoFrame.from_image(image)
        frame.pts = int((now-self.started)*90000)
        frame.time_base = Fraction(1, 90000)
        return frame


class Demo:
    def __init__(self, source=scene):
        self.source = source
        self.grant = Grant()
        self.talk = Intercom(self.grant, Meter())
        self.peer = self.watchdog = self.reply = self.channel = None

    async def close(self):
        self.talk.close()
        for task in (self.watchdog, self.reply):
            if task and task != asyncio.current_task():
                task.cancel()
        if self.peer:
            await self.peer.close()

    async def monitor(self):
        while self.grant.active():
            previous = self.talk.direction
            self.talk.tick()
            if previous and not self.talk.direction and self.channel and self.channel.readyState == "open":
                self.channel.send("idle")
            await asyncio.sleep(.05)
        await self.close()

    async def simulate_reply(self, turn):
        pcm = tone()[44:]
        for i in range(0, len(pcm), 640):
            chunk = pcm[i:i+640]
            if not self.talk.feed(turn, "site", chunk) or self.channel.readyState != "open":
                return
            self.channel.send(chunk)
            await asyncio.sleep(.02)
        if self.talk.turn == turn and self.talk.direction == "site":
            self.talk.stop()
            self.channel.send("idle")

    def attach(self, channel):
        if self.channel or channel.label != "intercom-v1" or not channel.ordered:
            channel.close()
            return
        self.channel = channel
        channel.on("close", self.talk.close)

        @channel.on("message")
        def message(data):
            if not self.grant.active():
                return
            if data in ("talk", "simulate-reply"):
                turn = self.talk.start("phone" if data == "talk" else "site")
                if not turn:
                    channel.send("busy")
                elif data == "talk":
                    channel.send(f"talk:{turn}")
                else:
                    channel.send("reply")
                    self.reply = asyncio.create_task(self.simulate_reply(turn))
            elif data == "release":
                self.talk.stop()
                channel.send("idle")
            elif data == "end":
                self.talk.close()
            elif isinstance(data, bytes) and len(data) > 4:
                turn = int.from_bytes(data[:4], "big")
                if self.talk.feed(turn, "phone", data[4:]):
                    channel.send(f"samples:{self.talk.speaker.samples}")

    async def offer(self, request):
        try:
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                raise PermissionError
            self.grant.claim(auth[7:])
        except PermissionError:
            raise web.HTTPForbidden() from None
        self.peer = peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        peer.on("datachannel", self.attach)
        self.watchdog = asyncio.create_task(self.monitor())

        @peer.on("connectionstatechange")
        def state():
            if peer.connectionState in ("failed", "disconnected", "closed"):
                self.talk.close()

        try:
            async with asyncio.timeout(12):
                offer = await request.json()
                await peer.setRemoteDescription(RTCSessionDescription(sdp=offer["sdp"], type="offer"))
                peer.addTrack(LiveVideo(self.grant, self.source))
                await peer.setLocalDescription(await peer.createAnswer())
                return web.json_response({"type": "answer", "sdp": peer.localDescription.sdp},
                                         headers={"Cache-Control": "no-store"})
        except Exception:
            await self.close()
            raise web.HTTPBadRequest() from None

    def application(self):
        app = web.Application(client_max_size=65536)

        async def page(request):
            return web.Response(text=Path(__file__).with_name("media.html").read_text("utf8"),
                                content_type="text/html", headers={"Cache-Control": "no-store",
                                "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                                "Permissions-Policy": "camera=(), microphone=(self)"})

        async def shutdown(_):
            await self.close()

        app.router.add_get("/", page)
        app.router.add_post("/offer", self.offer)
        app.on_shutdown.append(shutdown)
        return app


def main():
    import webbrowser
    demo = Demo()
    app = demo.application()

    async def launch(_):
        asyncio.get_running_loop().call_later(.3, webbrowser.open,
                                              "http://127.0.0.1:8765/#" + demo.grant.token)

    app.on_startup.append(launch)
    print("本机合成演练，链接仅一次有效，120 秒后失效。按 Ctrl+C 退出。")
    web.run_app(app, host="127.0.0.1", port=8765, print=None, access_log=None)


if __name__ == "__main__":
    main()

"""Only synthetic byte strings, a loopback socket and a stub browser."""
import asyncio
import queue
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from spiderman.app.local_view import LocalView

try:
    import aiohttp
except ImportError:
    aiohttp = None


@unittest.skipUnless(aiohttp, "optional media dependencies missing")
class LocalViewTests(unittest.IsolatedAsyncioTestCase):
    def publish(self, data, age=0):
        self.view.publish(SimpleNamespace(received=time.monotonic() - age,
                                          frame=SimpleNamespace(jpeg=data)))

    async def asyncSetUp(self):
        self.view = LocalView()
        self.publish(b"first")
        urls = queue.Queue()
        self.enterContext(patch("spiderman.app.local_view.webbrowser.open",
                                side_effect=lambda url: urls.put(url) or True))
        self.view.thread.start()
        self.addAsyncCleanup(self.cleanup_view)
        url = await asyncio.to_thread(urls.get, True, 5)
        self.origin, self.token = url.split("/#")
        self.assertTrue(self.origin.startswith("http://127.0.0.1:"))
        self.client = await self.enterAsyncContext(aiohttp.ClientSession())

    async def cleanup_view(self):
        self.view.stop()
        await asyncio.to_thread(self.view.thread.join, 3)
        self.assertFalse(self.view.thread.is_alive())
        self.assertEqual(self.view.problem, "")

    async def connect(self, token):
        ws = await self.client.ws_connect(self.origin + "/video", origin=self.origin)
        await ws.send_str(token)
        return ws

    async def test_one_viewer_no_cached_frames_and_revoke(self):
        async with self.client.get(self.origin) as resp:
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            self.assertIn("microphone=()", resp.headers["Permissions-Policy"])
            self.assertNotIn(self.token, await resp.text())
        async with self.client.get(self.origin, headers={"Host": "other.invalid"}) as resp:
            self.assertEqual(resp.status, 403)
        with self.assertRaises(aiohttp.WSServerHandshakeError):
            await self.client.ws_connect(self.origin + "/video", origin="https://other.invalid")
        bad = await self.connect("wrong")
        self.assertEqual((await bad.receive(timeout=2)).type, aiohttp.WSMsgType.CLOSE)
        ws = await self.connect(self.token)
        self.assertTrue(0 < int(await ws.receive_str(timeout=2)) <= 120000)
        with self.assertRaises(aiohttp.WSServerHandshakeError):
            await self.connect(self.token)
        await ws.send_str("next")
        self.assertEqual(await ws.receive_bytes(timeout=2), b"first")
        await ws.send_str("next")
        await asyncio.sleep(.06)
        self.publish(b"second")
        self.assertEqual(await ws.receive_bytes(timeout=2), b"second")
        self.publish(b"discard")
        self.publish(b"latest")
        await ws.send_str("next")
        self.assertEqual(await ws.receive_bytes(timeout=2), b"latest")
        self.view.stop()
        self.assertIn((await ws.receive(timeout=2)).type,
                      (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED))
        self.assertIsNone(self.view.latest)

    async def test_browser_closes_between_frames(self):
        ws = await self.connect(self.token)
        await ws.receive_str(timeout=2)
        await ws.send_str("next")
        await ws.receive_bytes(timeout=2)
        await ws.send_str("next")
        await asyncio.wait_for(ws.close(), 1)
        self.assertTrue(await asyncio.to_thread(self.view.closed.wait, .5))

    async def test_stale_stream_terminates(self):
        ws = await self.connect(self.token)
        await ws.receive_str(timeout=2)
        self.publish(b"old", age=3)
        self.assertIn((await ws.receive(timeout=2)).type,
                      (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED))
        self.assertTrue(await asyncio.to_thread(self.view.closed.wait, 2))
        self.assertIsNone(self.view.latest)

    async def test_unclaimed_grant_expires_and_listener_closes(self):
        self.view.grant.deadline = time.monotonic()
        self.assertTrue(await asyncio.to_thread(self.view.closed.wait, 2))
        with self.assertRaises(aiohttp.ClientConnectionError):
            await self.client.get(self.origin)

"""Exercise the deployed import path with synthetic messages and no network."""
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools.edge_sdk import WHEEL, im_archive


CACHED = Path(".spiderman/board-wheels") / WHEEL


class EdgeSDKTests(unittest.TestCase):
    def test_untrusted_wheel_rejected_before_unpack(self):
        with self.assertRaisesRegex(ValueError, "unexpected Feishu"):
            im_archive(b"synthetic")

    @unittest.skipUnless(find_spec("PIL"), "application icon needs Pillow")
    def test_full_sdk_and_missing_cache_do_not_overlay_sdk(self):
        from tools.install_edge import deployment_package
        with TemporaryDirectory() as folder, patch("tools.install_edge.LOCAL", Path(folder)):
            for full in (True, False):
                with patch("builtins.print") as warning:
                    with ZipFile(BytesIO(deployment_package(full))) as bundle:
                        self.assertNotIn("edge-im.zip", bundle.namelist())
                        self.assertIn("lan_probe.py", bundle.namelist())
                        self.assertIn("lan_probe.html", bundle.namelist())
                        self.assertIn("recording.py", bundle.namelist())
                        self.assertIn("recording_backend.py", bundle.namelist())
                        self.assertIn("wake_assistant.py", bundle.namelist())
                    self.assertEqual(warning.called, not full)

    @unittest.skipUnless(CACHED.is_file() and find_spec("PIL") and find_spec("lark_oapi"),
                         "optional pinned board wheel and dependencies required")
    def test_deployment_imports_only_im_and_dispatches_menu_on_worker(self):
        from tools.install_edge import deployment_package
        with TemporaryDirectory() as folder, ZipFile(BytesIO(deployment_package())) as bundle:
            bundle.extractall(folder)
            with ZipFile(Path(folder) / "edge-im.zip") as sdk:
                self.assertIn(b"Copyright", sdk.read("licenses/lark_oapi/LICENSE"))
                self.assertNotIn("lark_oapi/api/docs/service.py", sdk.namelist())
            sample = Path("examples/feishu/edge-action-v1.json").read_bytes()
            result = subprocess.run([sys.executable, "-I", "-B", "-c", SMOKE], cwd=folder,
                                    input=sample, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf8", "replace"))


SMOKE = """
import sys, json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / 'edge-im.zip')]
import service, live, camera_watch, permissions, panel, o5_session, o5_tools, o5_watchdog
assert hasattr(permissions, "Access")
from spiderman.notifications.feishu_sdk import _event_handler, _output

def check(data):
    import lark_oapi as sdk
    from lark_oapi.api.im import v1 as im
    assert 'edge-im.zip' in sdk.__file__
    client = sdk.Client.builder().app_id('cli_example').app_secret('fixture').build()
    assert client.im.v1.image and client.im.v1.message
    assert _output(client, im)
    events = []
    _event_handler(sdk, events.append)._do_without_validation(data)
    assert events[0]['event'] == json.loads(data)['event']
    link = service.Link('oc_test')
    result = _event_handler(sdk, link.receive, on_button=link.receive_button)._do_without_validation(data)
    assert result.toast.type == 'warning' and link.inbox.empty()
    # Exercise the pinned SDK's real disconnect + finite reconnect lifecycle
    # inside the deployed import archive. No network or credentials.
    import asyncio
    from unittest.mock import patch
    from lark_oapi.ws.client import loop
    delays = []
    clock = [0.0]
    async def sleep(delay):
        delays.append(delay)
        clock[0] += delay
    async def check_socket(ws):
        class Existing:
            async def close(self):
                assert not link.connected()
        async def open_fake(client):
            client._conn = Existing()
        handed = []
        real_try_connect = sdk.ws.Client._try_connect
        async def record_try_connect(client, cnt):
            handed.append((cnt, clock[0]))
            return await real_try_connect(client, cnt)
        # Use the SDK's real _try_connect and our installed subclass. Never
        # consume a retry while Wi-Fi is briefly still down.
        ws.wifi_lost = True
        with patch.object(sdk.ws.Client, "_try_connect", record_try_connect), \
             patch.object(sdk.ws.Client, "_connect", open_fake), \
             patch.object(service, "_wifi_state", side_effect=["down", "down", "up"]), \
             patch.object(asyncio, "sleep", sleep):
            assert await ws._try_connect(0)
            assert delays == [1, 1] and not ws.wifi_lost
            assert handed == [(0, 2)] and ws.wifi_task is not None
        delays.clear()
        watcher = ws.wifi_task
        assert link.connected()
        await ws._disconnect()
        await asyncio.gather(watcher, return_exceptions=True)
        assert watcher.done() and ws.wifi_task is None
        assert link.output.disconnects == 1
        # Wi-Fi stays down: wait the full 30 seconds on the virtual clock,
        # then hand the unchanged retry index to the SDK's real _try_connect.
        clock[0] = 0.0
        handed.clear()
        connected_at = []
        async def open_after_wait(client):
            connected_at.append(clock[0])
            client._conn = Existing()
        ws.wifi_lost = True
        with patch.object(sdk.ws.Client, "_try_connect", record_try_connect), \
             patch.object(sdk.ws.Client, "_connect", open_after_wait), \
             patch.object(service, "_wifi_state", return_value="down"), \
             patch.object(asyncio, "sleep", sleep):
            assert await ws._try_connect(4)
            assert delays == [1] * 30 and clock[0] == 30
            assert handed == [(4, 30)] and connected_at == [30]
            assert not ws.wifi_lost and ws.wifi_task is not None
            ws.wifi_task.cancel()
            await asyncio.gather(ws.wifi_task, return_exceptions=True)
            ws.wifi_task = None
        # After exhaustion the SDK owns the retry: its False result is
        # returned and the next attempt does not wait 30 times again.
        async def fail_connect(client):
            raise OSError("synthetic offline")
        delays.clear()
        ws.wifi_lost = True
        with patch.object(sdk.ws.Client, "_connect", fail_connect), \
             patch.object(service, "_wifi_state", return_value="down"), \
             patch.object(asyncio, "sleep", sleep):
            assert not await ws._try_connect(5)
            assert delays == [1] * 30 and not ws.wifi_lost
            assert not await ws._try_connect(6)
            assert delays == [1] * 30
        delays.clear()
        ws._reconnect_count = 1
        ws._reconnect_nonce = 0
        ws._reconnect_interval = 1
        attempts = []
        async def attempt(i):
            attempts.append(i)
            if len(attempts) == 1:
                return False
            ws._conn = Existing()
            return True
        ws._try_connect = attempt
        with patch.object(asyncio, "sleep", sleep):
            await ws._reconnect()
        assert delays == [1, 5] and link.output.disconnects == 1
        assert link.connected() and link.output.reconnected_at > 0
    with patch.object(sdk.ws.Client, "start", lambda ws: loop.run_until_complete(check_socket(ws))):
        link._connect(dict(app_id='cli_example', secret='fixture'))
    assert all(k.startswith('lark_oapi.api.im') for k in sys.modules if k.startswith('lark_oapi.api.'))

with ThreadPoolExecutor(1) as pool:
    pool.submit(check, sys.stdin.buffer.read()).result()
"""

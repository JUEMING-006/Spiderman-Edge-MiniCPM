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
    assert all(k.startswith('lark_oapi.api.im') for k in sys.modules if k.startswith('lark_oapi.api.'))

with ThreadPoolExecutor(1) as pool:
    pool.submit(check, sys.stdin.buffer.read()).result()
"""

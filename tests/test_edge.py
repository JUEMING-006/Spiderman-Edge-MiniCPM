"""Synthetic standalone watch checks. No account, network or camera needed."""
from contextlib import contextmanager, nullcontext
from io import BytesIO
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from board.edge.camera_watch import camera_session, read_sample
from board.edge.service import Commands, Link, Monitor, failure_code
from board.pineacam.main import busy
from spiderman.notifications.feishu_output import Receipt
from spiderman.notifications.watch_card import private_action


def message(text, at=1000, chat="oc_test", actor="ou_test"):
    return dict(schema="2.0",
                header=dict(app_id="cli_example", tenant_key="test", event_id="delivery",
                            event_type="im.message.receive_v1", create_time=at),
                event=dict(sender=dict(sender_type="user", tenant_key="test",
                                       sender_id=dict(open_id=actor)),
                           message=dict(message_type="text", message_id="fixture-" + str(at),
                                        chat_id=chat, chat_type="p2p", create_time=at,
                                        content=json.dumps({"text": text}))))


class EdgeTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(open_id="ou_test", chat_id="oc_test", tenant_key="test",
                           app_id="cli_example", max_event_age_ms=60000)
        self.commands = Commands(self.config, ":memory:", 900)
        self.addCleanup(self.commands.db.close)
        self.sent = []
        self.read = Mock()
        self.monitor = Monitor("test", nullcontext, self.read, self.sent.append)
        self.addCleanup(self.monitor.close)

    def test_exact_scope_freshness_and_order(self):
        take = self.commands.take
        for data in (message("设防", chat="oc_other"), message("设防", actor="ou_other"),
                     message("设防", 899), message("设防", 1500)):
            self.assertIsNone(take(data, 1100))
        self.assertIsNone(take(message("设防"), 31000))
        self.assertEqual(take(message("撤防", 1070), 1100), "撤防")
        self.assertIsNone(take(message("设防"), 1100))
        self.assertIsNone(take(message("撤防", 1070), 1100))
        self.assertEqual(take(message("状态", 1080), 1100), "状态")

    def test_first_status_after_reconnect_ignores_previous_session(self):
        link = Link("oc_test")
        self.monitor.menu = link.send
        self.monitor.online = link.connected
        link.poll(self.commands, self.monitor, 930)
        link.output = Mock(disconnects=0, reconnected_at=950)
        link.output.is_connected.return_value = True
        link.output.send_card.return_value = Receipt("accepted", "om_fresh")
        self.assertTrue(link.receive(message("状态", 960)))
        link.output.disconnects = 1
        link.output.reconnected_at = 980
        self.assertTrue(link.receive(message("状态", 1000)))
        link.poll(self.commands, self.monitor, 1010)
        self.assertTrue(link.outbox.empty())
        link.poll(self.commands, self.monitor, 1020)
        link.deliver_one(*link.outbox.get_nowait())
        link.output.send_card.assert_called_once()
        self.assertTrue(link.outbox.empty())
        self.read.assert_not_called()

    def test_single_outbound_exception_does_not_stop_status_delivery(self):
        link = Link("oc_test")
        link.outbox = Mock()
        link.outbox.get.side_effect = [(0, 1, "first"), (0, 2, "second"), StopIteration]
        link.deliver_one = Mock(side_effect=[RuntimeError(), None])
        with self.assertRaises(StopIteration):
            link.deliver()
        self.assertEqual(link.last_send, "unknown")
        self.assertEqual([c.args[2] for c in link.deliver_one.call_args_list],
                         ["first", "second"])

    def menu_link(self, status="accepted"):
        link = Link("oc_test")
        link.output = Mock(disconnects=0, reconnected_at=0)
        link.output.is_connected.return_value = True
        link.output.send_card.return_value = Receipt(status, "om_example" if status == "accepted" else None)
        link.output.send_text.return_value = Receipt("accepted", "om_text")
        self.monitor.menu = link.send
        link.receive(message("状态"))
        link.poll(self.commands, self.monitor, 1010)
        with patch("board.edge.service.secrets.token_urlsafe", return_value="fixture-only"):
            link.deliver_one(*link.outbox.get_nowait())
        return link

    def click(self):
        return json.loads(Path("examples/feishu/edge-action-v1.json").read_text("utf-8"))

    def test_menu_binding_and_duplicate_click(self):
        link = self.menu_link()
        chat, card = link.output.send_card.call_args.args
        self.assertEqual(chat, "oc_test")
        data = self.click()
        actions = card["elements"][1]["actions"]
        self.assertEqual(actions[0]["value"], data["event"]["action"]["value"])
        self.assertEqual([a["value"]["command"] for a in actions], ["开启值守", "异常", "状态"])
        with self.assertRaises(ValueError):
            private_action(data, now_ms=1100, **self.commands.binding)
        for _ in range(2):
            link.receive(data)
            link.poll(self.commands, self.monitor, 1100)
        self.assertTrue(self.monitor.watch)
        self.assertEqual(len(self.sent), 1)
        self.read.assert_not_called()

    def test_malformed_foreign_stale_and_forged_buttons(self):
        link = self.menu_link()
        for path, changes in [
            ("header", {"tenant_key": "other"}), ("header", {"app_id": "other"}),
            ("header", {"create_time": "899"}), ("event.operator", {"open_id": "ou_other"}),
            ("event.context", {"open_chat_id": "oc_other"}),
            ("event.context", {"open_message_id": "om_other"}),
            ("event.action.value", {"command": "拍照"}), ("event.action.value", {"extra": 1}),
            ("event.action.value", {"version": "watch-v1"}), ("event.action.value", {"code": "old"}),
        ]:
            data = self.click()
            obj = data
            for key in path.split("."):
                obj = obj[key]
            obj.update(changes)
            self.assertIsNone(self.commands.take(data, 1100, sent=link.sent_menu, epoch=0))
        with patch("board.edge.service.time.monotonic", return_value=link.sent_menu.expires):
            self.assertIsNone(self.commands.take(self.click(), 1100, sent=link.sent_menu, epoch=0))
            self.assertEqual(link.receive_button(self.click())["type"], "warning")
            self.assertTrue(link.inbox.empty())
        link.output.disconnects += 1
        link.receive(self.click())
        link.poll(self.commands, self.monitor, 1100)
        self.assertIsNone(self.monitor.watch)
        self.assertEqual(self.sent, [])

    def test_changes_to_local_permissions_and_disarm_cancel_old_photo_actions(self):
        self.monitor.watch = Mock(reference=True, status="已设防")
        self.monitor.photo = Mock()
        self.monitor.live_factory = Mock()
        self.monitor.toggle_photos()
        self.monitor.toggle_video()
        link = self.menu_link()
        self.assertEqual(link.sent_menu.menu.actions, ("拍照", "查看现场", "异常", "状态", "关闭值守"))
        data = self.click()
        data["event"]["action"]["value"]["command"] = "拍照"
        self.assertEqual(link.receive_button(data)["type"], "info")
        link.poll(self.commands, self.monitor, 1100)
        self.assertEqual(self.monitor.request, 1100)
        self.monitor.toggle_photos()
        self.monitor.toggle_photos()
        data["header"].update(event_id="second", create_time="7000")
        link.receive(data)
        link.poll(self.commands, self.monitor, 7100)
        self.assertIsNone(self.monitor.request)
        self.assertIn("未执行原操作", link.outbox.get_nowait()[2].summary)
        self.monitor.command("撤防", 7200)
        self.monitor.photo.assert_not_called()
        self.monitor.live_factory.assert_not_called()

    def test_menu_only_falls_back_to_text_after_definite_rejection(self):
        for status in ("failed", "unknown"):
            self.commands.db.execute("DELETE FROM seen")
            link = self.menu_link(status)
            self.assertIsNone(link.sent_menu)
            self.assertEqual(link.output.send_text.call_count, int(status == "failed"))
            if status == "failed":
                self.assertIn("未设防", link.output.send_text.call_args.args[1])
                self.assertIn("开启值守", link.output.send_text.call_args.args[1])

    def test_no_capture_until_armed_release_on_disconnect_and_ignore_stale_queue(self):
        link = Link("oc_test")
        link.output = SimpleNamespace(is_connected=lambda: True, disconnects=0, reconnected_at=0)
        for i, text in enumerate(("状态", "拍照", "设防")):
            link.receive(message(text, 1000+i))
            link.poll(self.commands, self.monitor, 1100)
            self.assertEqual(bool(self.monitor.watch), text == "设防")
        self.read.assert_not_called()
        link.receive(message("设防", 1100))
        link.output.disconnects += 1
        link.poll(self.commands, self.monitor, 1200)
        self.assertIsNone(self.monitor.watch)
        self.assertIn("请先发送", self.sent[1])

    def test_cover_once_then_disarm_and_release(self):
        released = []

        @contextmanager
        def session():
            try:
                yield "fake camera"
            finally:
                released.append(True)

        self.monitor.session = session
        self.monitor.command("开启值守", 1000)
        for i in range(14):
            at = 1000+i*250
            dark = i >= 6
            hist = [0]*256
            if dark:
                hist[0] = 2
            else:
                hist[40] = hist[160] = 1
            frame = SimpleNamespace(source_id="test", observed_at_ms=at, task_id=str(i),
                                    evidence_id="frame"+str(i))
            self.read.return_value = SimpleNamespace(frame=frame, picture=None, histogram=hist,
                                                     mean=0 if dark else 100, bright=0,
                                                     dark=100 if dark else 0)
            self.monitor.step(lambda: at)
        self.assertEqual(sum("已设防" in s for s in self.sent), 1)
        self.assertEqual(sum("疑似遮挡" in s for s in self.sent), 1)
        self.monitor.command("关闭值守", 5000)
        self.assertEqual(released, [True])
        self.assertIsNone(self.monitor.watch)
        self.monitor.command("异常", 5100)
        self.assertIn("疑似遮挡", self.sent[-1])

    def test_read_failure_releases_camera_and_marker(self):
        with TemporaryDirectory() as d:
            marker = Path(d) / "busy"
            api = Mock()
            self.monitor.session = lambda: camera_session(api, marker, busy)
            self.monitor.command("设防", 1100)
            self.assertTrue(marker.exists())
            self.read.side_effect = TimeoutError
            self.monitor.step(lambda: 1200)
            api.Camera.return_value.close.assert_called_once()
            self.assertFalse(marker.exists())
            self.assertIsNone(self.monitor.watch)
            self.assertIn("已撤防", self.sent[-1])

    def test_camera_occupied_never_overwrites_other_owner(self):
        with TemporaryDirectory() as d:
            marker = Path(d) / "busy"
            marker.write_text("other", encoding="ascii")
            api = Mock()
            self.monitor.session = lambda: camera_session(api, marker, busy)
            self.monitor.command("开启值守", 1100)
            api.Camera.assert_not_called()
            self.assertEqual(marker.read_text(), "other")
            self.assertIn("启动失败", self.sent[-1])

    def test_control_deduplication_survives_restart(self):
        with TemporaryDirectory() as d:
            db = Path(d) / "seen.sqlite"
            for expected in ("设防", None):
                commands = Commands(self.config, db, 900)
                try:
                    self.assertEqual(commands.take(message("设防"), 1100), expected)
                finally:
                    commands.db.close()

    def test_connection_diagnostics_omit_private_details(self):
        cause = ConnectionRefusedError(111, "secret and connection details")
        error = ConnectionError("private URL")
        error.__cause__ = cause
        self.assertEqual(failure_code("auth", error), "auth_connectionerror_connectionrefusederror_111")

    @unittest.skipUnless(find_spec("certifi"), "board CA bundle not installed")
    def test_maix_missing_ca_paths_use_verified_app_bundle(self):
        import certifi
        import os
        import ssl
        from board.edge.main import configure_tls

        with patch.dict(os.environ, {"SSL_CERT_DIR": "missing", "SSL_CERT_FILE": "missing"}):
            configure_tls()
            self.assertEqual(os.environ["SSL_CERT_FILE"], certifi.where())
            context = ssl.create_default_context()
            self.assertTrue(context.get_ca_certs())
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            with patch.object(certifi, "where", return_value="missing"), \
                    patch.object(ssl.SSLContext, "get_ca_certs", return_value=[]):
                with self.assertRaises(RuntimeError):
                    configure_tls()

    @unittest.skipUnless(find_spec("lark_oapi"), "Feishu SDK unavailable")
    def test_board_sdk_retries_have_an_operator_visible_stage(self):
        import asyncio
        import logging
        link = Link("oc_test")
        with asyncio.Runner() as runner:
            import lark_oapi as lark

            def start(socket):
                with self.assertRaises(TimeoutError):
                    runner.run(socket._connect())

            with (patch.object(logging.getLogger("Lark"), "disabled", True),
                  patch.object(lark.ws.Client, "__init__", return_value=None),
                  patch.object(lark.ws.Client, "start", start),
                  patch.object(lark.ws.Client, "_connect", side_effect=TimeoutError("private"))):
                link._connect(dict(app_id="cli_example", secret="example"))
            self.assertIn("正在重试", link.phase)
            self.assertEqual(link.reason, "init_timeouterror")

    @unittest.skipUnless(find_spec("PIL"), "Pillow needed for board sample")
    def test_jpeg_path_uses_fresh_frames_and_drops_pixels_from_watch_metadata(self):
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (640, 480), "black").save(buf, "JPEG")
        cam = Mock()
        cam.read.return_value.to_jpeg.return_value.to_bytes.return_value = buf.getvalue()
        first, second = (read_sample(cam, "test") for _ in range(2))
        self.assertEqual(cam.clear_buff.call_count, 2)
        self.assertEqual(second.dark, 100)
        self.assertNotEqual(first.frame.evidence_id, second.frame.evidence_id)
        self.assertFalse(hasattr(first.frame, "jpeg"))

    @unittest.skipUnless(find_spec("PIL"), "Pillow needed for application icon")
    def test_package_only_contains_code_and_approved_static_assets(self):
        from tools.install_edge import package
        with ZipFile(BytesIO(package())) as z:
            assets = {"icon.png", "app.yaml", "lan_probe.html", "web_center.html",
                      "web_center.css", "web_center.js", "alert_audio/fire.pcm",
                      "alert_audio/smoke.pcm",
                      "alert_audio/cover.pcm", "alert_audio/person.pcm",
                      "alert_audio/more.pcm", "manual_warning.pcm", "wake_audio.bank",
                      "pet_bg.jpg"}
            self.assertEqual({n for n in z.namelist() if not n.endswith(".py")}, assets)
            self.assertTrue({"main.py", "lan_probe.py", "web_server.py", "web_auth.py",
                             "telemetry.py", "auto_events.py", "auto_policy.py", "announcer.py",
                             "startup_panel.py", "pet_panel.py", "ui_preferences.py",
                             "o5_session.py", "o5_tools.py", "o5_watchdog.py",
                             "security_validate.py", "studio_analysis.py",
                             "spiderman/notifications/feishu_web.py"} <= set(z.namelist()))
            self.assertEqual(z.read("icon.png"), Path("board/edge/icon.png").read_bytes())
            self.assertEqual(z.read("lan_probe.html"), Path("board/edge/lan_probe.html").read_bytes())
            for name in z.namelist():
                if name.endswith(".py"):
                    compile(z.read(name), name, "exec")

    def test_rollback_must_preserve_readable_windows_pairings(self):
        from board.edge.update import replace

        def bundle(version):
            data = BytesIO()
            with ZipFile(data, "w") as archive:
                archive.writestr("app.yaml", "id: spiderman_edge\n")
                if version:
                    archive.writestr("windows_devices.py", f'_VERSION = "{version}"\n')
            return data.getvalue()

        with TemporaryDirectory() as d:
            apps, home = Path(d) / "apps", Path(d) / "config"
            app = apps / "spiderman_edge"
            app.mkdir(parents=True)
            (app / "app.yaml").write_text("previous")
            record = home / "security-lan/windows/win-00000001/device.json"
            record.parent.mkdir(parents=True)
            (home / "settings.json").write_text("{}")
            record.write_text('{"version":"windows-device-2"}')
            original = record.read_bytes()
            refresh = Mock()
            for version in (None, "windows-device-1", "unknown"):
                with self.subTest(version=version), self.assertRaises(ValueError):
                    replace(apps, home, bundle(version), refresh)
            refresh.assert_not_called()
            self.assertEqual((app / "app.yaml").read_text(), "previous")
            self.assertFalse(list(home.glob("backup-app-*")))
            replace(apps, home, bundle("windows-device-2"), refresh)
            refresh.assert_called_once()
            self.assertEqual(record.read_bytes(), original)

    @unittest.skipUnless(find_spec("PIL"), "Pillow needed for application icon")
    def test_code_update_rolls_back_on_menu_failure_and_preserves_settings(self):
        from board.edge.update import replace
        from tools.install_edge import package
        with TemporaryDirectory() as d:
            apps, home = Path(d) / "apps", Path(d) / "config"
            app = apps / "spiderman_edge"
            app.mkdir(parents=True)
            home.mkdir()
            (app / "app.yaml").write_text("previous", encoding="ascii")
            (home / "settings.json").write_text("fixture", encoding="ascii")
            data = package()
            with self.assertRaises(OSError):
                replace(apps, home, data, Mock(side_effect=[OSError(), None]))
            self.assertEqual((app / "app.yaml").read_text(), "previous")
            replace(apps, home, data, Mock())
            self.assertTrue((app / "main.py").is_file())
            self.assertFalse((app / "settings.json").exists())
            self.assertEqual((home / "settings.json").read_text(), "fixture")

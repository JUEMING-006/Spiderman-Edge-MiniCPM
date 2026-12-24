"""Use the optional SDK's event decoder, builders and response types entirely offline."""
import asyncio
from contextlib import redirect_stderr
from io import StringIO
import importlib.util
import json
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from spiderman.notifications.feishu import Scope
from spiderman.notifications.feishu_input import parse_message
from spiderman.notifications.feishu_output import Receipt
from spiderman.notifications.feishu_sdk import run_bot


class OptionalSDKTests(unittest.TestCase):
    def test_missing_sdk_has_actionable_error_without_echoing_credentials(self):
        with patch.dict(sys.modules, {"lark_oapi": None}):
            with self.assertRaisesRegex(ValueError, "lark-oapi==1.9.0") as error:
                run_bot("cli_example", "example-secret", Mock(), Mock())
        self.assertNotIn("example-secret", str(error.exception))


@unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional lark-oapi SDK not installed")
class SDKTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(asyncio.Runner())

    def setUp(self):
        import lark_oapi as lark
        self.lark = lark
        self.ws = self.enterContext(patch("lark_oapi.ws.Client"))
        self.enterContext(patch("lark_oapi.api.im.v1.resource.message.verify"))
        self.enterContext(patch("lark_oapi.api.im.v1.resource.image.verify"))
        self.execute = self.enterContext(patch("lark_oapi.core.http.Transport.execute"))
        self.on_event, self.ready = Mock(), Mock()

    def run_bot(self):
        run_bot("cli_example", "example-secret", self.on_event, self.ready)

    def test_watch_card_callback_uses_sdk_and_strips_token(self):
        self.run_bot()
        payload = json.loads(Path("examples/feishu/watch-action-v1.json").read_text("utf8"))
        payload["event"]["token"] = "private"
        handler = self.ws.call_args.kwargs["event_handler"]
        handler._do_without_validation(json.dumps(payload).encode())
        del payload["event"]["token"]
        result, = self.on_event.call_args.args
        self.assertEqual(result["event"], payload["event"])
        self.assertNotIn("private", json.dumps(result))
        self.execute.assert_not_called()

    def test_card_transport_encodes_interactive_message(self):
        from spiderman.notifications.watch_card import watch_card
        from spiderman.notifications.feishu_output import FeishuOutput
        post = Mock(return_value={"code": 0, "data": {"message_id": "om_example"}})
        card = watch_card("模拟回放", "合成数据", "R1234abcd")
        self.assertEqual(FeishuOutput(post).send_card("oc_fixture", card).status, "accepted")
        payload = post.call_args.args[1]
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertEqual(json.loads(payload["content"]), card)

    def test_voice_resource_request_uses_bound_message(self):
        response = self.lark.RawResponse()
        response.content = b"synthetic"
        response.status_code = 200
        response.headers = {"Content-Type": "application/octet-stream"}
        self.execute.return_value = response
        self.run_bot()
        output, = self.ready.call_args.args
        with patch("lark_oapi.api.im.v1.resource.message_resource.verify"):
            self.assertEqual(output.download_audio("om_example", "file_example"), b"synthetic")
        request = self.execute.call_args.args[1]
        self.assertEqual((request.message_id, request.file_key, request.type),
                         ("om_example", "file_example", "file"))

    def test_voice_download_failure_logs_only_category_and_code(self):
        self.run_bot()
        output, = self.ready.call_args.args
        response = self.lark.RawResponse()
        response.content = b'{"code":99991672,"msg":"private-error"}'
        response.status_code = 400
        response.headers = {"Content-Type": "application/json"}
        self.execute.side_effect = [response, OSError("private-error")]
        log = StringIO()
        with patch("lark_oapi.api.im.v1.resource.message_resource.verify"), redirect_stderr(log):
            for _ in range(2):
                with self.assertRaises(OSError):
                    output.download_audio("om_example", "file_example")
        self.assertIn("resource_denied code=99991672", log.getvalue())
        self.assertIn("resource_error", log.getvalue())
        for private in ("private-error", "om_example", "file_example"):
            self.assertNotIn(private, log.getvalue())

    def test_reconnect_signals_reach_output_without_sending(self):
        self.ws.return_value._conn = None
        self.run_bot()
        output, = self.ready.call_args.args
        self.assertFalse(output.is_connected())
        self.ws.return_value._conn = object()
        self.assertTrue(output.is_connected())
        self.assertFalse(output.reconnecting)
        self.ws.return_value.on_reconnecting()
        self.assertFalse(output.is_connected())
        self.assertTrue(output.reconnecting)
        self.ws.return_value.on_reconnected()
        self.assertTrue(output.is_connected())
        self.assertFalse(output.reconnecting)
        self.execute.assert_not_called()

    def test_receives_only_expected_fields_and_keeps_user_scope(self):
        payload = {
            "schema": "2.0",
            "header": {"event_id": "evt_sample", "event_type": "im.message.receive_v1",
                       "app_id": "cli_example", "tenant_key": "tenant", "create_time": "1010",
                       "token": "example-private"},
            "event": {
                "sender": {"sender_type": "user", "tenant_key": "tenant",
                           "sender_id": {"open_id": "user", "union_id": "example-private"}},
                "message": {"chat_id": "oc_sample", "chat_type": "p2p", "message_id": "om_id",
                            "create_time": "1000", "message_type": "text",
                            "content": '{"text":"检查"}', "user_agent": "example-private"},
            },
        }
        self.run_bot()
        self.ws.return_value.start.assert_called_once_with()
        self.assertEqual(self.ws.call_args.kwargs["domain"], "https://open.feishu.cn")
        handler = self.ws.call_args.kwargs["event_handler"]
        data = json.dumps(payload).encode()
        handler._do_without_validation(data)
        with self.assertRaises(ValueError):
            handler._do_without_validation(b'{"schema":"other",' + data[1:])
        self.on_event.assert_called_once()
        event, = self.on_event.call_args.args
        self.assertNotIn("example-private", json.dumps(event))
        scope = Scope("user", "oc_sample", "p2p", "desk-lamp", "case-1")
        parsed = parse_message(event, app_id="cli_example", tenant_key="tenant", scope=scope,
                               now_ms=1100, max_age_ms=500)
        self.assertEqual(parsed.command, "检查")
        self.assertEqual(parsed.event_id, "om_id")

    def test_sdk_patches_original_card_and_accepts_empty_success_body(self):
        from lark_oapi.api.im.v1 import PatchMessageRequest
        from spiderman.notifications.watch_card import event_card

        card = event_card("试验", "fixture", "EV-abcdef01")
        self.assertTrue(card["config"]["update_multi"])
        self.assertFalse(card["config"]["enable_forward"])
        response = self.lark.RawResponse()
        response.content = b'{"code":0,"msg":"ok"}'
        response.status_code = 200
        self.execute.return_value = response
        self.run_bot()
        output, = self.ready.call_args.args
        self.assertEqual(output.update_card("om_fixture", {}), Receipt("failed"))
        self.assertEqual(output.update_card("", card), Receipt("failed"))
        self.assertEqual(output.update_card("om_fixture", {"elements": card["elements"]}),
                         Receipt("failed"))
        self.execute.assert_not_called()
        self.assertEqual(output.update_card("om_fixture", card), Receipt("accepted", "om_fixture"))
        self.execute.assert_called_once()
        request = self.execute.call_args.args[1]
        self.assertIsInstance(request, PatchMessageRequest)
        self.assertEqual(request.paths["message_id"], "om_fixture")
        self.assertEqual(json.loads(request.request_body.content), card)
        response.content = b'{"code":99991672}'
        self.assertEqual(output.update_card("om_fixture", card), Receipt("failed"))
        self.execute.side_effect = TimeoutError()
        self.assertEqual(output.update_card("om_fixture", card), Receipt("unknown"))

    def test_sdk_builds_messages_and_multipart_without_login_or_network(self):
        from lark_oapi.api.im.v1 import CreateImageRequest, CreateMessageRequest
        calls = []

        def send(config, request, option):
            response = self.lark.RawResponse()
            if isinstance(request, CreateImageRequest):
                calls.append((config.domain, request.uri, request.body.to_string()))
                body = {"image_key": "img_fixture"}
            else:
                calls.append((config.domain, request.uri, request))
                body = {"message_id": "om_fixture", "chat_id": "oc_sample",
                        "msg_type": request.request_body.msg_type}
            response.content = json.dumps({"code": 0, "data": body}).encode()
            response.status_code = 200
            return response

        self.execute.side_effect = send
        self.run_bot()
        output, = self.ready.call_args.args
        jpeg = b"\xff\xd8\xff\xe0fixture\xff\xd9"
        accepted = Receipt("accepted", "om_fixture")
        self.assertEqual(output.send_text("oc_sample", "测试"), accepted)
        self.assertEqual(output.send_photo("oc_sample", jpeg), accepted)
        self.assertEqual([host for host, _, _ in calls], ["https://open.feishu.cn"] * 3)
        self.assertEqual([uri for _, uri, _ in calls],
                         ["/open-apis/im/v1/" + x for x in ("messages", "images", "messages")])
        self.assertIn(jpeg, calls[1][2])
        self.assertIn(b'name="image_type"\r\n\r\nmessage', calls[1][2])
        for index, expected in [(0, {"text": "测试"}), (2, {"image_key": "img_fixture"})]:
            request = calls[index][2]
            self.assertIsInstance(request, CreateMessageRequest)
            self.assertEqual(request.receive_id_type, "chat_id")
            self.assertEqual(request.request_body.receive_id, "oc_sample")
            self.assertEqual(json.loads(request.request_body.content), expected)

    def test_quiet_sdk_and_generic_error_on_startup_failure(self):
        observed = []

        def fail():
            observed.append((self.ready.called, logging.getLogger("Lark").disabled))
            raise RuntimeError("example-private")

        self.ws.return_value.start.side_effect = fail
        logger = logging.getLogger("Lark")
        original = logger.level, logger.disabled
        with self.assertRaises(ValueError) as error:
            self.run_bot()
        self.assertEqual(observed, [(True, True)])
        self.assertNotIn("example-private", str(error.exception))
        self.assertEqual(original, (logger.level, logger.disabled))

    def test_send_diagnostics_show_only_category_and_numeric_code(self):
        self.run_bot()
        output, = self.ready.call_args.args
        rejected = self.lark.RawResponse()
        rejected.content = b'{"code":99991672,"msg":"private explanation"}'
        rejected.status_code = 400
        self.execute.side_effect = [rejected, TimeoutError("private details")]
        log = StringIO()
        with redirect_stderr(log):
            self.assertEqual(output.send_text("oc_private", "private").status, "failed")
            self.assertEqual(output.send_text("oc_private", "private").status, "unknown")
        self.assertEqual(log.getvalue().splitlines(), [
            "Feishu message rejected code=99991672", "Feishu message TimeoutError"])

    def test_policy_denial_is_not_an_unknown_delivery_or_retried(self):
        from lark_oapi.core.exception import ObtainAccessTokenException

        self.run_bot()
        output, = self.ready.call_args.args
        self.execute.side_effect = ObtainAccessTokenException("private", 21001, "private")
        log = StringIO()
        with redirect_stderr(log):
            self.assertEqual(output.send_text("oc_private", "private"), Receipt("failed"))
            self.assertEqual(output.send_photo("oc_private", b"\xff\xd8\xffprivate\xff\xd9"), Receipt("failed"))
        self.assertEqual(self.execute.call_count, 2)
        self.assertIn("token_denied code=21001", log.getvalue())
        self.assertNotIn("private", log.getvalue())

    def test_sdk_callback_to_service_worker_and_reply_is_offline(self):
        from spiderman.app.feishu_service import run_service
        from spiderman.mocks.lamp_replay import _read

        root = Path(self.enterContext(TemporaryDirectory()))
        host = _read("pineacam/host.json") | {
            "source_id": "test-source", "deployment_id": "test-place", "ssh_host": "test-host"}
        bot = _read("feishu/bot.json") | {
            "tenant_key": "tenant", "open_id": "ou_test", "chat_id": "oc_test", "case_id": "case-1"}
        for name, data in (("host", host), ("bot", bot)):
            (root / name).write_text(json.dumps(data), encoding="utf-8")
        event = _read("feishu/private-text.json")
        event["header"].update(app_id="cli_test", tenant_key="tenant")
        event["event"]["sender"].update(tenant_key="tenant", sender_id={"open_id": "ou_test"})
        event["event"]["message"].update(chat_id="oc_test", content=json.dumps({"text": "状态"}))

        def dispatch():
            handler = self.ws.call_args.kwargs["event_handler"]
            handler._do_without_validation(json.dumps(event).encode())

        self.ws.return_value.start.side_effect = dispatch
        response = self.lark.RawResponse()
        response.content = b'{"code":0,"data":{"message_id":"om_fixture","chat_id":"oc_test"}}'
        response.status_code = 200
        self.execute.return_value = response
        with patch.dict("os.environ", FEISHU_APP_ID="cli_test", FEISHU_APP_SECRET="example-only"), \
                patch("spiderman.app.controller.time_ns", return_value=1000000000), \
                patch("spiderman.device_adapter.pineacam.SSHCapture.__call__") as capture:
            run_service(root / "host", root / "bot", root / "workflow.sqlite", serve=True)
        capture.assert_not_called()
        self.execute.assert_called_once()
        request = self.execute.call_args.args[1].request_body
        self.assertEqual(request.receive_id, "oc_test")
        self.assertIn("等待检查", json.loads(request.content)["text"])

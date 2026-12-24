"""Synthetic responses only. The MAP tests replace both environment and HTTPS."""
import json
import unittest
from unittest.mock import Mock, patch

from spiderman.agent.minicpm import LampResult, MiniCPM


MODEL = "simulated-minicpm"
JPEG = b"synthetic"


def reply(state="off", *, target="desk-lamp", **extra):
    content = json.dumps({"target": target, "state": state, **extra})
    return {
        "model": MODEL,
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
    }


def observe(response):
    return MiniCPM(model_id=MODEL, transport=lambda _: response).observe(JPEG)


class MiniCPMTests(unittest.TestCase):
    def test_on_and_off(self):
        for state in ("on", "off"):
            with self.subTest(state=state):
                result = observe(reply(state))
                self.assertEqual(result.finding, "known")
                self.assertEqual(result.observed_state, state)
                self.assertEqual(result.model_id, MODEL)

    def test_wrong_target_occlusion_and_uncertainty_have_no_state(self):
        for response, detail in (
            (reply(target="ceiling-light"), "wrong_target"),
            (reply("occluded"), "occluded"),
            (reply("uncertain"), "uncertain"),
        ):
            with self.subTest(detail=detail):
                result = observe(response)
                self.assertEqual((result.finding, result.detail), ("uncertain", detail))
                self.assertIsNone(result.observed_state)

    def assert_rejected(self, response):
        result = observe(response)
        self.assertEqual(result.finding, "error")
        self.assertIsNone(result.observed_state)
        self.assertEqual(result.model_id, MODEL)

    def test_model_cannot_grant_exceptions_or_supply_evidence_metadata(self):
        for field in ("source_id", "observed_at_ms", "task_id", "inspection_id",
                      "evidence_id", "evidence_ref", "exceptions", "action", "detail"):
            with self.subTest(field=field):
                self.assert_rejected(reply(**{field: "unexpected"}))

    def test_invalid_content_is_never_silently_repaired(self):
        for content in (
            "off", '["off"]', '{"state":"off"}', None, {"state": "off"},
            '{"target":"desk-lamp","state":"on","state":"off"}',
            '{"target":"desk-lamp","state":"off"} trailing',
        ):
            with self.subTest(content=content):
                response = reply()
                response["choices"][0]["message"]["content"] = content
                self.assert_rejected(response)
        for state in (False, 0, [], {}, "unknown", "OFF"):
            self.assert_rejected(reply(state))

    def test_partial_ambiguous_or_unexpected_responses(self):
        for response in (
            None, [], {}, {"model": MODEL}, dict(reply(), model="another-model"),
            dict(reply(), error="unexpected"), dict(reply(), choices=[]),
            dict(reply(), choices=reply()["choices"] * 2),
        ):
            self.assert_rejected(response)
        for change in (
            {"finish_reason": "length"}, {"message": None},
            {"message": dict(reply()["choices"][0]["message"], refusal="declined")},
        ):
            response = reply()
            response["choices"][0].update(change)
            self.assert_rejected(response)

    @patch("spiderman.agent.minicpm.time.monotonic_ns", side_effect=[0, 37_500_000])
    def test_elapsed_time_and_request_shape(self, clock):
        transport = Mock(return_value=reply())
        result = MiniCPM(model_id=MODEL, transport=transport).observe(JPEG)
        self.assertEqual(result, LampResult("known", "off", "lamp_visible", MODEL, 37))
        transport.assert_called_once()
        payload, = transport.call_args.args
        self.assertEqual(payload["model"], MODEL)
        message, = payload["messages"]
        self.assertEqual(message["role"], "user")
        prompt, image = message["content"]
        self.assertIn("desk-lamp", prompt["text"])
        self.assertEqual(image, {
            "type": "image_url", "image_url": {"url": "data:image/jpeg;base64,c3ludGhldGlj"},
        })

    def test_empty_frame_cannot_trigger_request(self):
        transport = Mock()
        with self.assertRaises(ValueError):
            MiniCPM(model_id=MODEL, transport=transport).observe(b"")
        transport.assert_not_called()

    def test_no_cached_state_or_raw_exception_after_failure(self):
        transport = Mock(side_effect=[
            reply(), TimeoutError("private"), PermissionError("private"), OSError("private"),
        ])
        adapter = MiniCPM(model_id=MODEL, transport=transport)
        self.assertEqual(adapter.observe(JPEG).observed_state, "off")
        for detail in ("timeout", "access_denied", "transport_error"):
            result = adapter.observe(JPEG)
            self.assertEqual((result.finding, result.detail), ("error", detail))
            self.assertIsNone(result.observed_state)
            self.assertNotIn("private", repr(result))


class MAPTransportTests(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(patch("spiderman.agent.minicpm.os")).environ
        self.env.get.return_value = "example-only"
        self.https = self.enterContext(patch("spiderman.agent.minicpm.HTTPSConnection"))
        self.connection = self.https.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200

    def test_preflight_and_offline_isolation(self):
        self.env.get.return_value = ""
        self.assertEqual(observe(reply()).observed_state, "off")
        self.env.get.assert_not_called()
        with self.assertRaises(PermissionError):
            MiniCPM.from_map(model_id=MODEL)
        self.https.assert_not_called()

    def test_single_post_and_parse(self):
        self.response.read.return_value = json.dumps(reply()).encode()
        result = MiniCPM.from_map(model_id=MODEL, timeout_s=2).observe(JPEG)
        self.assertEqual(result.observed_state, "off")
        self.https.assert_called_once_with("api.modelbest.cn", timeout=2)
        self.connection.request.assert_called_once()
        args, kwargs = self.connection.request.call_args
        self.assertEqual(args, ("POST", "/v1/chat/completions"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer example-only")
        self.assertNotIn(b"example-only", kwargs["body"])
        self.connection.close.assert_called_once()

    def test_http_errors_are_not_followed_or_retried(self):
        adapter = MiniCPM.from_map(model_id=MODEL)
        for status, detail in (
            (401, "access_denied"), (403, "access_denied"), (504, "timeout"),
            (307, "transport_error"), (500, "transport_error"),
        ):
            with self.subTest(status=status):
                self.connection.reset_mock()
                self.response.status = status
                result = adapter.observe(JPEG)
                self.assertEqual((result.finding, result.detail), ("error", detail))
                self.assertIsNone(result.observed_state)
                self.connection.request.assert_called_once()
                self.response.read.assert_not_called()
                self.connection.close.assert_called_once()

    def test_invalid_wire_data_and_read_timeout_close_connection(self):
        adapter = MiniCPM.from_map(model_id=MODEL)
        self.response.read.side_effect = [b"not json", b"x" * 65537, TimeoutError()]
        for detail in ("invalid_response", "invalid_response", "timeout"):
            self.connection.reset_mock()
            result = adapter.observe(JPEG)
            self.assertEqual(result.detail, detail)
            self.connection.close.assert_called_once()

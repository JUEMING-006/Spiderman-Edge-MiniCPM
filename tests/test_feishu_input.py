"""Synthetic v2 messages from a hypothetical trusted receiver, without I/O."""
from copy import deepcopy
from dataclasses import replace
import json
import unittest

from spiderman.notifications.feishu import COMMANDS, Event, Scope
from spiderman.notifications.feishu_input import decode_payload, parse_message


class FeishuInputTests(unittest.TestCase):
    def setUp(self):
        self.scope = Scope("ou_example", "oc_example", "p2p", "desk-lamp", "case-1")
        self.config = dict(app_id="cli_example", tenant_key="example-tenant",
                           scope=self.scope, now_ms=1100, max_age_ms=200)
        self.payload = {
            "schema": "2.0",
            "header": {
                "app_id": "cli_example", "tenant_key": "example-tenant",
                "event_type": "im.message.receive_v1", "event_id": "fixture-delivery",
                "create_time": "1050",
            },
            "event": {
                "sender": {"sender_type": "user", "tenant_key": "example-tenant",
                           "sender_id": {"open_id": "ou_example"}},
                "message": {"message_type": "text", "message_id": "om_fixture",
                            "chat_id": "oc_example", "chat_type": "p2p",
                            "create_time": "1000", "content": '{"text":"检查"}'},
            },
        }

    def test_six_commands_with_or_without_exact_case_suffix(self):
        for command in COMMANDS:
            for suffix in ("", " case-1"):
                with self.subTest(command=command, suffix=suffix):
                    self.payload["event"]["message"]["content"] = json.dumps({"text": command + suffix})
                    data = decode_payload(json.dumps(self.payload).encode())
                    self.assertEqual(parse_message(data, **self.config),
                                     Event("om_fixture", self.scope, command, 1000))

    def test_repeated_delivery_preserves_message_identity_and_time(self):
        original = parse_message(self.payload, **self.config)
        self.payload["header"].update(event_id="different", create_time="1100")
        self.payload["event"]["message"]["create_time"] = 1000
        self.assertEqual(parse_message(self.payload, **self.config), original)
        with self.assertRaises(ValueError):
            parse_message(self.payload, **dict(self.config, now_ms=1200))

    def test_reject_wrong_identity_group_or_nonhuman_sender(self):
        for path, value in (
            ("header.app_id", "other"), ("header.tenant_key", "other"),
            ("event.sender.tenant_key", "other"), ("event.sender.sender_type", "app"),
            ("event.sender.sender_id.open_id", "other"), ("event.message.chat_id", "other"),
            ("event.message.chat_type", "group"),
        ):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                self.parse_changed(path, value)
        group = replace(self.scope, chat_type="group")
        with self.assertRaises(PermissionError):
            parse_message(self.payload, **dict(self.config, scope=group))

    def parse_changed(self, path, value):
        payload = deepcopy(self.payload)
        *parents, key = path.split(".")
        item = payload
        for field in parents:
            item = item[field]
        item[key] = value
        return parse_message(payload, **self.config)

    def test_malformed_events_or_invalid_times_are_rejected(self):
        for path, value in (
            ("schema", "1.0"), ("header.event_type", "im.message.recalled_v1"),
            ("header.event_id", ""), ("header.create_time", "1101"), ("event", None),
            ("event.sender.sender_id", []), ("event.message", "text"),
            ("event.message.message_id", " "), ("event.message.message_type", "image"),
            ("event.message.mentions", [{"key": "test"}]),
            ("event.message.create_time", True), ("event.message.create_time", "1e3"),
            ("event.message.create_time", 1051), ("event.message.create_time", "1101"),
        ):
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                self.parse_changed(path, value)
        for config in ({"max_age_ms": 0}, {"now_ms": True}, {"tenant_key": ""}, {"app_id": " "}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                parse_message(self.payload, **(self.config | config))

    def test_ambiguous_fields_and_unknown_commands_are_not_forwarded(self):
        for raw in (b'{"header":{"event_id":"first","event_id":"second"}}', "[]", "{"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                decode_payload(raw)
        for content in (
            '{"text":"检查","text":"拍照"}', '{"text":"状态","actor":"other"}',
            '{"text":"检查\\n拍照"}', '{"text":"关闭电源"}', '{"text":" 检查"}',
            '{"text":true}', '{"text":"private-sample"', '[]', {"text": "检查"},
        ):
            with self.subTest(content=content), self.assertRaises(ValueError) as failure:
                self.parse_changed("event.message.content", content)
            self.assertNotIn("private-sample", str(failure.exception))
        for suffix in ("other", "case-1 extra", " case-1", ""):
            with self.subTest(suffix=suffix), self.assertRaises(PermissionError):
                self.parse_changed("event.message.content", json.dumps({"text": "检查 " + suffix}))

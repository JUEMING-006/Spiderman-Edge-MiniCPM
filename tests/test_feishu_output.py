"""All payloads, responses and failures are local fixtures."""
import json
import unittest
from unittest.mock import Mock, call

from spiderman.notifications.feishu_output import FeishuOutput, Receipt


CHAT = "oc_example"
JPEG = b"\xff\xd8\xff\xe0synthetic\xff\xd9"
UPLOADED = {"code": 0, "data": {"image_key": "img_fixture"}}
ACCEPTED = {"code": 0, "data": {"message_id": "om_fixture", "chat_id": CHAT}}
REJECTED = {"code": 230035, "msg": "private content", "data": {"message_id": "om_private"}}


class FeishuOutputTests(unittest.TestCase):
    def setUp(self):
        self.post = Mock()
        self.bot = FeishuOutput(self.post)

    def test_text_serializes_once_and_reports_only_platform_acceptance(self):
        self.post.return_value = ACCEPTED
        text = '工位桌灯 "待核实"\n请复查'
        self.assertEqual(self.bot.send_text(CHAT, text), Receipt("accepted", "om_fixture"))
        self.post.assert_called_once()
        path, payload = self.post.call_args.args
        self.assertEqual(path, "/open-apis/im/v1/messages?receive_id_type=chat_id")
        self.assertEqual(payload["receive_id"], CHAT)
        self.assertEqual(payload["msg_type"], "text")
        self.assertEqual(json.loads(payload["content"]), {"text": text})

    def test_image_requires_new_upload_then_message_acceptance(self):
        self.post.side_effect = [UPLOADED, ACCEPTED]
        self.assertEqual(self.bot.send_photo(CHAT, JPEG), Receipt("accepted", "om_fixture"))
        self.assertEqual(self.post.call_args_list, [
            call("/open-apis/im/v1/images", {"image_type": "message", "image": JPEG}),
            call("/open-apis/im/v1/messages?receive_id_type=chat_id", {
                "receive_id": CHAT, "msg_type": "image",
                "content": json.dumps({"image_key": "img_fixture"}),
            }),
        ])

    def test_failed_upload_stops_and_never_reuses_an_old_key(self):
        self.post.side_effect = [UPLOADED, ACCEPTED, REJECTED, {"code": 0, "data": {}}, TimeoutError()]
        self.assertEqual(self.bot.send_photo(CHAT, JPEG).status, "accepted")
        for expected in ("failed", "unknown", "unknown"):
            self.assertEqual(self.bot.send_photo(CHAT, JPEG), Receipt(expected))
        self.assertEqual(self.post.call_count, 5)

    def test_stale_photo_is_never_uploaded_or_sent_after_slow_upload(self):
        fresh = Mock(side_effect=[False, True, False])
        self.assertEqual(self.bot.send_photo(CHAT, JPEG, still_fresh=fresh), Receipt("failed"))
        self.post.assert_not_called()
        self.post.return_value = UPLOADED
        self.assertEqual(self.bot.send_photo(CHAT, JPEG, still_fresh=fresh), Receipt("failed"))
        self.post.assert_called_once_with(
            "/open-apis/im/v1/images", {"image_type": "message", "image": JPEG})
        self.assertEqual(fresh.call_count, 3)

    def test_upload_alone_never_acknowledges_message_or_retries(self):
        for response, expected in ((REJECTED, "failed"), (TimeoutError("private"), "unknown")):
            with self.subTest(expected=expected):
                self.post.reset_mock()
                self.post.side_effect = [UPLOADED, response]
                self.assertEqual(self.bot.send_photo(CHAT, JPEG), Receipt(expected))
                self.assertEqual(self.post.call_count, 2)

    def test_wrong_chat_or_malformed_reply_never_claims_acceptance(self):
        responses = [
            None, "private", {}, {"code": False, "data": ACCEPTED["data"]},
            {"code": 0, "data": []}, {"code": 0, "data": {"message_id": " "}},
            {"code": 0, "data": {"chat_id": "other", "message_id": "om_wrong"}},
            {"code": 0, "data": {"msg_type": "image", "message_id": "om_wrong"}},
            TimeoutError("private"), ConnectionError("private"),
        ]
        self.post.side_effect = responses
        for _ in responses:
            self.assertEqual(self.bot.send_text(CHAT, "test"), Receipt("unknown"))
        self.assertEqual(self.post.call_count, len(responses))

    def test_rejection_does_not_expose_raw_response_or_text(self):
        self.post.side_effect = [REJECTED, PermissionError("private")]
        for _ in range(2):
            self.assertEqual(self.bot.send_text(CHAT, "private"), Receipt("failed"))

    def test_invalid_recipient_or_empty_payload_never_triggers_upload_or_send(self):
        for chat in ("", " ", "x\n", None):
            self.assertEqual(self.bot.send_photo(chat, JPEG), Receipt("failed"))
            self.assertEqual(self.bot.send_text(chat, "test"), Receipt("failed"))
        for jpeg in (b"", b"other", JPEG[:-1], "jpeg"):
            self.assertEqual(self.bot.send_photo(CHAT, jpeg), Receipt("failed"))
        self.assertEqual(self.bot.send_text(CHAT, " "), Receipt("failed"))
        self.post.assert_not_called()

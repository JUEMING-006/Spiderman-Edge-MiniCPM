"""Feishu bot replies to an already authorized private chat, with no default I/O."""
from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from typing import Literal


_UPLOAD = "/open-apis/im/v1/images"
_FILES = "/open-apis/im/v1/files"
_SEND = "/open-apis/im/v1/messages?receive_id_type=chat_id"
_VIDEO_MAX_BYTES = 30 * 1024 * 1024
_VIDEO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,71}\.mp4\Z")


@dataclass(frozen=True)
class Receipt:
    """An accepted message has a platform ID. Delivery and reading remain unverified."""
    status: Literal["accepted", "failed", "unknown"]
    message_id: str | None = None


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None


class FeishuOutput:
    """transport(path, payload) performs one POST and returns the decoded response.

    The transport handles authentication and multipart encoding for images.
    The caller verifies private-chat scope, image permission and freshness first.
    """

    def __init__(self, transport: Callable[[str, dict], dict], *, patch_card=None):
        self._post = transport
        self._patch_card = patch_card
        # The SDK's receive channel is reconnecting. This is not proof that
        # the camera, the computer or all Internet access have failed.
        self.reconnecting = False
        self.disconnects = 0
        self.reconnected_at = 0

    def _request(self, path, payload):
        try:
            response = self._post(path, payload)
        except PermissionError:
            return Receipt("failed")
        except Exception:
            # A transport error may contain private request data or follow a successful POST.
            return Receipt("unknown")
        if not isinstance(response, dict) or type(response.get("code")) is not int:
            return Receipt("unknown")
        if response["code"] != 0:
            return Receipt("failed")
        data = response.get("data")
        return data if isinstance(data, dict) else Receipt("unknown")

    def _send(self, chat_id, kind, content):
        result = self._request(_SEND, {
            "receive_id": chat_id, "msg_type": kind,
            "content": json.dumps(content, ensure_ascii=False),
        })
        if isinstance(result, Receipt):
            return result
        if (result.get("chat_id", chat_id) != chat_id or result.get("msg_type", kind) != kind
                or not _identifier(result.get("message_id"))):
            return Receipt("unknown")
        return Receipt("accepted", result["message_id"])

    def send_text(self, chat_id: str, text: str) -> Receipt:
        if not _identifier(chat_id) or not isinstance(text, str) or not text.strip():
            return Receipt("failed")
        return self._send(chat_id, "text", {"text": text})

    def send_card(self, chat_id: str, card: dict) -> Receipt:
        if not _identifier(chat_id) or not isinstance(card, dict) or not card.get("elements"):
            return Receipt("failed")
        return self._send(chat_id, "interactive", card)

    def update_card(self, message_id: str, card: dict) -> Receipt:
        """Patch a shared card. The caller binds its message ID to the original chat."""
        if (self._patch_card is None or not _identifier(message_id)
                or not isinstance(card, dict) or not card.get("elements")
                or not isinstance(card.get("config"), dict)
                or card["config"].get("update_multi") is not True):
            return Receipt("failed")
        try:
            code = self._patch_card(message_id, json.dumps(card, ensure_ascii=False))
        except Exception:
            return Receipt("unknown")
        if type(code) is not int:
            return Receipt("unknown")
        return Receipt("accepted", message_id) if code == 0 else Receipt("failed")

    def send_photo(self, chat_id: str, jpeg: bytes, *,
                   still_fresh: Callable[[], bool] | None = None) -> Receipt:
        if (not _identifier(chat_id) or not isinstance(jpeg, bytes)
                or not jpeg.startswith(b"\xff\xd8\xff") or not jpeg.endswith(b"\xff\xd9")):
            return Receipt("failed")
        if still_fresh is not None and still_fresh() is not True:
            return Receipt("failed")
        upload = self._request(_UPLOAD, {"image_type": "message", "image": jpeg})
        if isinstance(upload, Receipt):
            return upload
        if not _identifier(upload.get("image_key")):
            return Receipt("unknown")
        if still_fresh is not None and still_fresh() is not True:
            return Receipt("failed")
        return self._send(chat_id, "image", {"image_key": upload["image_key"]})

    def send_video(self, chat_id: str, mp4: bytes, *, duration_seconds: int,
                   file_name: str = "edge-recording.mp4",
                   still_fresh: Callable[[], bool] | None = None) -> Receipt:
        """Upload one validated MP4 and send it as a playable media message.

        The duration is supplied by the already validated recording artifact.
        This adapter does not inspect codecs or retry an unknown upload result.
        """
        if (not _identifier(chat_id) or not isinstance(mp4, bytes)
                or not 12 <= len(mp4) <= _VIDEO_MAX_BYTES
                or mp4[4:8] != b"ftyp"
                or type(duration_seconds) is not int
                or not 1 <= duration_seconds <= 60
                or not isinstance(file_name, str)
                or not _VIDEO_NAME.fullmatch(file_name)):
            return Receipt("failed")
        if still_fresh is not None and still_fresh() is not True:
            return Receipt("failed")
        upload = self._request(_FILES, {
            "file_type": "mp4", "file_name": file_name,
            "duration": duration_seconds, "file": mp4,
        })
        if isinstance(upload, Receipt):
            return upload
        if not _identifier(upload.get("file_key")):
            return Receipt("unknown")
        if still_fresh is not None and still_fresh() is not True:
            return Receipt("failed")
        return self._send(chat_id, "media", {"file_key": upload["file_key"]})

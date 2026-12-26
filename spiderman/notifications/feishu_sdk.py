"""Optional Feishu SDK boundary. Only run_bot opens a long connection."""
from collections.abc import Callable
from io import BytesIO
import logging
import sys

from .feishu_input import decode_payload
from .feishu_output import FeishuOutput, _FILES, _SEND, _UPLOAD


def _fields(obj, *names):
    return {key: getattr(obj, key) for key in names if getattr(obj, key, None) is not None}


def _normalize(message_event):
    """Only pass fields needed for authorization and private text processing."""
    sender, message = message_event.event.sender, message_event.event.message
    return {
        "schema": message_event.schema,
        "header": _fields(message_event.header, "event_id", "event_type", "app_id",
                          "tenant_key", "create_time"),
        "event": {
            "sender": {**_fields(sender, "sender_type", "tenant_key"),
                       "sender_id": _fields(sender.sender_id, "open_id")},
            "message": {**_fields(message, "message_id", "chat_id", "chat_type", "message_type",
                                  "create_time", "content"), "mentions": bool(message.mentions)},
        },
    }


def _event_handler(lark, on_event, *, on_button=None):
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    def callback(msg):
        event = msg.event
        payload = {
            "schema": msg.schema,
            "header": _fields(msg.header, "event_id", "event_type", "app_id",
                              "tenant_key", "create_time"),
            "event": {
                "operator": _fields(event.operator, "open_id", "tenant_key"),
                "context": _fields(event.context, "open_chat_id", "open_message_id"),
                "action": _fields(event.action, "tag", "value"),
            },
        }
        # Receipt only. Execution results are sent separately.
        if on_button:
            return P2CardActionTriggerResponse({"toast": on_button(payload)})
        on_event(payload)
        return P2CardActionTriggerResponse({})

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(lambda msg: on_event(_normalize(msg)))
               .register_p2_card_action_trigger(callback).build())
    return _StrictEvents(handler)


class _StrictEvents:
    """Guard the SDK 1.9.0 WebSocket dispatch hook before JSON keys collapse."""

    def __init__(self, handler):
        self.handler = handler

    def _do_without_validation(self, payload: bytes):
        try:
            decode_payload(payload)
            return self.handler._do_without_validation(payload)
        except Exception:
            raise ValueError("Feishu event unavailable") from None


def _diagnose(operation, reason, code=None):
    """Only fixed labels and numeric platform codes may reach the terminal."""
    suffix = f" code={code}" if type(code) is int else ""
    print(f"Feishu {operation} {reason}{suffix}", file=sys.stderr, flush=True)


def _output(client, im):
    from lark_oapi.core.exception import ObtainAccessTokenException

    def request(path, payload):
        if path == _UPLOAD:
            with BytesIO(payload["image"]) as image:
                body = im.CreateImageRequestBody.builder().image_type("message").image(image).build()
                request = im.CreateImageRequest.builder().request_body(body).build()
                response = client.im.v1.image.create(request)
            fields = ("image_key",)
        elif path == _FILES:
            with BytesIO(payload["file"]) as video:
                body = (im.CreateFileRequestBody.builder()
                        .file_type(payload["file_type"])
                        .file_name(payload["file_name"])
                        .duration(payload["duration"]).file(video).build())
                request = im.CreateFileRequest.builder().request_body(body).build()
                response = client.im.v1.file.create(request)
            fields = ("file_key",)
        elif path == _SEND:
            body = im.CreateMessageRequestBody(payload)
            request = (im.CreateMessageRequest.builder().receive_id_type("chat_id")
                       .request_body(body).build())
            response = client.im.v1.message.create(request)
            fields = ("message_id", "chat_id", "msg_type")
        else:
            raise ValueError("unexpected Feishu operation")
        return {"code": response.code, "data": _fields(response.data, *fields)}

    def post(path, payload):
        operation = ("upload" if path == _UPLOAD
                     else "video_upload" if path == _FILES else "message")
        try:
            result = request(path, payload)
        except ObtainAccessTokenException as exc:
            # Token acquisition failed before any message or photo was submitted.
            _diagnose(operation, "token_denied", exc.code)
            if exc.code == 21001:
                print("飞书拒绝签发应用访问凭证（21001）。请联系管理员或飞书支持核对访问策略。"
                      "本次未提交消息或图片，无需重新配对。", file=sys.stderr, flush=True)
            raise PermissionError("Feishu authorization failed") from None
        except Exception as exc:
            # The SDK may put tokens, URLs or private input in exception text.
            names = {"NoAuthorizationException",
                     "UnmarshalException", "JSONDecodeError", "SSLError", "ProxyError",
                     "ReadTimeout", "ConnectTimeout", "ConnectionError", "TimeoutError",
                     "UnicodeEncodeError", "UnicodeDecodeError", "RuntimeError", "ValueError",
                     "AttributeError", "TypeError"}
            name = type(exc).__name__
            _diagnose(operation, name if name in names else "exception", getattr(exc, "code", None))
            raise
        data = result["data"]
        if type(result["code"]) is not int or result["code"] != 0:
            _diagnose(operation, "rejected", result["code"])
        elif path == _SEND and data.get("chat_id", payload["receive_id"]) != payload["receive_id"]:
            _diagnose(operation, "unexpected_chat")
        elif path == _SEND and data.get("msg_type", payload["msg_type"]) != payload["msg_type"]:
            _diagnose(operation, "unexpected_type")
        elif not data.get({
            _UPLOAD: "image_key", _FILES: "file_key",
        }.get(path, "message_id")):
            _diagnose(operation, "missing_receipt")
        return result

    def download_audio(message_id, file_key):
        request = (im.GetMessageResourceRequest.builder().message_id(message_id)
                   .file_key(file_key).type("file").build())
        try:
            response = client.im.v1.message_resource.get(request)
        except Exception as exc:
            _diagnose("voice", "resource_error", getattr(exc, "code", None))
            raise OSError("voice resource unavailable") from None
        if not response.success() or response.file is None:
            _diagnose("voice", "resource_denied", response.code)
            raise OSError("voice resource unavailable")
        with response.file as stream:
            return stream.read(1_048_577)

    def patch_card(message_id, content):
        body = im.PatchMessageRequestBody.builder().content(content).build()
        req = (im.PatchMessageRequest.builder().message_id(message_id)
               .request_body(body).build())
        # Unlike message.create, the PATCH response has no message ID or data.
        return client.im.v1.message.patch(req).code

    output = FeishuOutput(post, patch_card=patch_card)
    output.download_audio = download_audio
    return output


def run_bot(app_id: str, app_secret: str, on_event: Callable[[dict], None],
            on_ready: Callable[[FeishuOutput], None]) -> None:
    """Block in the SDK event loop. on_ready only means the send adapter is ready."""
    if not all(isinstance(s, str) and s.strip() for s in (app_id, app_secret)):
        raise ValueError("Feishu bot credentials required")
    try:
        import lark_oapi as lark
        from lark_oapi.api.im import v1 as im
    except ImportError:
        raise ValueError("Feishu bot requires the optional lark-oapi==1.9.0 SDK") from None

    # The SDK logs server exceptions and may include raw event data at debug level.
    logger = logging.getLogger("Lark")
    disabled, level = logger.disabled, logger.level
    logger.disabled = True
    try:
        client = (lark.Client.builder().app_id(app_id).app_secret(app_secret)
                  .domain(lark.FEISHU_DOMAIN).timeout(15).log_level(lark.LogLevel.CRITICAL).build())
        socket = lark.ws.Client(app_id, app_secret, domain=lark.FEISHU_DOMAIN,
                                event_handler=_event_handler(lark, on_event), log_level=lark.LogLevel.CRITICAL)
        output = _output(client, im)
        # lark-oapi 1.9.0 has no initial connected callback. Only this
        # adapter observes its websocket handle. Unknown versions fail closed.
        output.is_connected = lambda: not output.reconnecting and getattr(socket, "_conn", None) is not None

        def disconnected():
            output.reconnecting = True
            output.disconnects += 1

        socket.on_reconnecting = disconnected
        def reconnected():
            import time
            output.reconnected_at = time.time_ns() // 1_000_000
            output.reconnecting = False

        socket.on_reconnected = reconnected
    except Exception:
        raise ValueError("Feishu bot initialization failed") from None
    else:
        on_ready(output)
        try:
            socket.start()
        except Exception:
            raise ValueError("Feishu bot connection failed") from None
    finally:
        logger.setLevel(level)
        logger.disabled = disabled

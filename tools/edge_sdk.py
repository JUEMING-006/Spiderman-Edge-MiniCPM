"""Build a private IM-only import archive from the pinned official Python wheel.

The installed desktop and board SDKs stay intact. Only the generated registries
and eager package exports are trimmed. Never rewrite transport or validation.
"""
import ast
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


WHEEL = "lark_oapi-1.9.0-py3-none-any.whl"
LOCK = Path(__file__).resolve().parents[1] / "board/edge/requirements.txt"
LICENSE = "lark_oapi-1.9.0.dist-info/licenses/LICENSE"
EXPORTS = b"""from . import ws
from .client import Client
from .core import *
from .event.dispatcher_handler import EventDispatcherHandler
"""


def trim_registry(source):
    """Drop only unused service wiring and generated event registrations."""
    tree = ast.parse(source)
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        if cls.name == "EventDispatcherHandlerBuilder":
            cls.body = [node for node in cls.body if not (
                isinstance(node, ast.FunctionDef) and node.name.startswith("register_")
                and node.name not in {"register_p2_im_message_receive_v1",
                                      "register_p2_card_action_trigger"})]
        if cls.name == "ClientBuilder":
            build = next(m for m in cls.body if getattr(m, "name", "") == "build")
            build.body = [node for node in build.body if not (
                isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id.endswith("Service") and node.value.func.id != "ImService")]
    tree.body = [node for node in tree.body if not (
        isinstance(node, ast.ImportFrom) and (node.module or "").startswith(("api.", "lark_oapi.api."))
        and not node.module.startswith(("api.im.", "lark_oapi.api.im.")))]
    return ast.unparse(tree).encode("utf-8")


def im_archive(wheel):
    expected = next(line.split("sha256:")[1] for line in LOCK.read_text("ascii").splitlines()
                    if line.startswith("lark-oapi==1.9.0 "))
    if sha256(wheel).hexdigest() != expected:
        raise ValueError("unexpected Feishu SDK wheel")
    result = BytesIO()
    with ZipFile(BytesIO(wheel)) as full, ZipFile(result, "w", ZIP_DEFLATED) as slim:
        # A partial .dist-info directory would shadow installed version metadata.
        slim.writestr("licenses/lark_oapi/LICENSE", full.read(LICENSE))
        slim.writestr("lark_oapi/__init__.py", EXPORTS)
        slim.writestr("lark_oapi/api/__init__.py", b"")
        for path in full.namelist():
            if path in ("lark_oapi/client.py", "lark_oapi/event/dispatcher_handler.py"):
                slim.writestr(path, trim_registry(full.read(path)))
            elif path.endswith(".py") and path.startswith(
                    ("lark_oapi/core/", "lark_oapi/ws/", "lark_oapi/event/", "lark_oapi/api/im/")):
                slim.writestr(path, full.read(path))
    return result.getvalue()

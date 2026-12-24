"""Drive one synthetic private-chat event per CLI call. No external transport."""
import json
import re
from uuid import uuid4

from .lamp_replay import _fixture, _read
from ..app.lamp_chat import LampChat
from ..app.workflow import SqliteWorkflowStore, Workflow
from ..notifications.feishu import COMMANDS, Scope
from ..notifications.feishu_output import FeishuOutput


def replay_message(database, command, *, case_id, at_ms, lamp=None, platform="accepted"):
    if not re.fullmatch("[A-Za-z0-9_-]{1,60}", case_id) or not 0 < at_ms < 10**14:
        raise ValueError("invalid synthetic case or time")
    if (command in ("检查", "复查")) != (lamp is not None):
        raise ValueError("supply --lamp for 检查 or 复查 only")
    if command not in COMMANDS or platform not in ("accepted", "failed", "unknown"):
        raise ValueError("unexpected replay command or platform response")
    case_id = "chat-demo-" + case_id
    scope = Scope("ou_fixture", "oc_fixture", "p2p", "desk-lamp", case_id)
    data = _read("feishu/private-text.json")
    data["header"].update(event_id="evt_" + uuid4().hex, create_time=str(at_ms))
    data["event"]["message"].update(
        message_id=f"om_{case_id}_{at_ms}", create_time=str(at_ms),
        content=json.dumps({"text": command + " " + case_id}))

    def post(path, payload):
        if platform == "unknown":
            raise TimeoutError
        if platform == "failed":
            return {"code": 1}
        if path.endswith("/images"):
            return {"code": 0, "data": {"image_key": "img_fixture"}}
        return {"code": 0, "data": {"message_id": "om_" + uuid4().hex}}

    inspector = _fixture([lamp] if lamp else [], lambda: at_ms)
    with SqliteWorkflowStore(database, readonly=command == "状态") as store:
        flow = Workflow(store, clock=lambda: at_ms)
        if command in ("检查", "拍照"):
            if not store.db.connection.execute("SELECT 1 FROM workflows WHERE case_id=?", (case_id,)).fetchone():
                flow.create(case_id, inspector.config)
        chat = LampChat(flow, inspector, FeishuOutput(post), app_id="cli_fixture",
                        tenant_key="fixture-tenant", scope=scope, commands=COMMANDS, max_age_ms=500)
        response = chat.handle_verified(data)
        return {"mode": "synthetic", "case_id": case_id, "duplicate": response is None,
                "response": response}

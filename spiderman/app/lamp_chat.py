"""Single-case private chat handler. The upstream receiver must authenticate events."""
from dataclasses import asdict
from datetime import datetime, timezone, timedelta

from .lamp import workflow_evidence
from .lamp_receipts import begin_reply, finish_reply
from ..notifications.feishu import FeishuReplay, InvalidPhoto
from ..notifications.feishu_input import parse_message


_STATES = {
    "awaiting_observation": "等待检查",
    "awaiting_confirmation": "等待接手",
    "handling": "正在处理",
    "awaiting_verification": "等待复查",
    "needs_review": "待核实",
    "resolved": "已结案",
    "cancelled": "已取消",
}
_LIGHT = {"present": "灯亮", "absent": "灯灭", "uncertain": "看不清", "error": "识别失败"}


def _time(ms):
    date = datetime.fromtimestamp(ms // 1000, timezone(timedelta(hours=8)))
    return f"{date:%Y-%m-%d %H:%M:%S}.{ms % 1000:03d}"


def _summary(case, fresh, commands):
    lines = [f"桌灯检查 {case['case_id']} · {_STATES[case['state']]}"]
    if case["evidence"]:
        obs = case["evidence"][-1]["observation"]
        detail = "画面被遮挡" if obs["detail"] == "occluded" else _LIGHT[obs["finding"]]
        lines.append(f"上次观察 {detail} · 北京时间 {_time(obs['observed_at_ms'])}")
        if not fresh:
            lines.append("证据已失效，无法确认当前灯况。")
    action = {
        "awaiting_observation": "检查", "needs_review": "检查",
        "awaiting_confirmation": "接手" if fresh else "检查",
        "handling": "处理完成", "awaiting_verification": "复查",
    }.get(case["state"])
    if action in commands:
        lines.append({
            "检查": "发送「检查」拍摄新图并识别桌灯。",
            "接手": "请发送「接手」，再到现场处理。",
            "处理完成": "现场处理后发送「处理完成」。",
            "复查": "发送「复查」重新拍照核实。",
        }[action])
    if "拍照" in commands:
        lines.append("发送「拍照」仅回传新照片和时间。")
    return "\n".join(lines)


class LampChat:
    """Handle verified payloads serially, with separate workflow and delivery records."""

    def __init__(self, flow, inspector, output, *, app_id, tenant_key, scope, commands, max_age_ms,
                 mode="synthetic"):
        config = flow.get(scope.case_id)["config"]
        if mode not in ("synthetic", "live") or (mode == "live" and (
                config["source"] == "simulated-pineacam" or scope.case_id.startswith("chat-demo-"))):
            raise ValueError("invalid lamp chat mode or simulated binding")
        self.mode = mode
        if (scope.chat_type != "p2p" or scope.scene_id != config["scene_id"]
                or config != asdict(inspector.config)):
            raise ValueError("lamp case does not match this private chat binding")
        self.flow, self.inspector, self.output = flow, inspector, output
        self.app_id, self.tenant_key, self.scope = app_id, tenant_key, scope
        self.max_age_ms = max_age_ms
        self.commands = frozenset(commands)
        self.router = FeishuReplay(flow, grants={scope: commands}, max_event_age_ms=max_age_ms,
                                   photo=self._photo, inspect=self._inspect)

    def _photo(self, scene_id, task_id):
        try:
            return self.inspector.camera.capture(task_id)
        except (OSError, ValueError):
            raise InvalidPhoto("camera unavailable") from None

    def _inspect(self, case_id, task_id):
        report = self.inspector.inspect(case_id, task_id)
        if "failure" in report:
            raise InvalidPhoto("no fresh capture")
        return workflow_evidence(report)

    def _send(self, event, kind, evidence_id, send):
        if event.command == "状态":
            return {"kind": kind, "platform": send().status, "phone_received_at_ms": None}
        db = self.flow.store.db.connection
        key = begin_reply(db, event, kind, self.mode, evidence_id, self.flow.clock())
        status = finish_reply(db, key, send())
        return {"reply_id": key, "kind": kind, "platform": status, "phone_received_at_ms": None}

    def handle_verified(self, payload):
        event = parse_message(payload, app_id=self.app_id, tenant_key=self.tenant_key,
                              scope=self.scope, now_ms=self.flow.clock(), max_age_ms=self.max_age_ms)
        chat_id = event.scope.chat_id
        frames = []
        replies = []
        evidence_id = None
        try:
            result = self.router.dispatch(event, on_photo=frames.append)
        except InvalidPhoto:
            result = {"case_id": self.scope.case_id, "failure": "capture_unavailable"}
            text = f"桌灯检查 {self.scope.case_id} · 未取得有效新图，请核实设备后重试。"
        else:
            if result is None:
                return None
            if frames:
                frame, = frames
                timestamp = frame.observed_at_ms
                evidence_id = frame.evidence_id

                def fresh():
                    return timestamp <= self.flow.clock() < timestamp + self.inspector.config.max_age_ms

                reply = self._send(event, "image", evidence_id, lambda: self.output.send_photo(
                    chat_id, frame.jpeg, still_fresh=fresh))
                replies.append(reply)
                if reply["platform"] == "accepted":
                    text = f"桌灯拍摄时间（北京）{_time(timestamp)}。本次仅拍照。"
                else:
                    text = "图片发送失败或结果未知，请查看会话后再决定是否重拍。"
            else:
                case = self.flow.get(event.scope.case_id)
                if case["evidence"]:
                    evidence_id = case["evidence"][-1]["evidence_id"]
                text = _summary(case, result["evidence_fresh"], self.commands)
        replies.append(self._send(event, "text", evidence_id, lambda: self.output.send_text(chat_id, text)))
        return {"command": event.command, "summary": result, "text": text, "replies": replies}

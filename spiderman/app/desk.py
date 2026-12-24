"""Local desk-lamp operations. Dependencies are injected for offline verification."""
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from .controller import now_ms
from .lamp import workflow_evidence
from .lamp_host import build_inspector, save_report
from .workflow import SqliteWorkflowStore, Workflow
from ..device_adapter.pineacam import Frame


STATES = {
    "awaiting_observation": "等待检查", "awaiting_confirmation": "等待接手",
    "handling": "正在处理", "awaiting_verification": "等待复查",
    "needs_review": "待核实", "resolved": "已结案", "cancelled": "已取消",
}
TERMINAL = {"resolved", "cancelled"}


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone().isoformat(timespec="milliseconds")


class Desk:
    def __init__(self, host, camera, model, folder=Path(".spiderman/desktop"), *,
                 clock=now_ms, mode="live"):
        if mode not in ("live", "synthetic") or (mode == "live" and
                host["source_id"] in ("simulated-pineacam", "example-camera")):
            raise ValueError("invalid desk mode")
        self.host, self.camera, self.model = host, camera, model
        self.folder, self.clock, self.mode = Path(folder), clock, mode
        self.source_id = camera.source_id
        self.photo_path = None
        self.photo_meta = None
        self.inspector = build_inspector(host, self, model)
        self.inspector.clock = clock
        self.folder.mkdir(parents=True, exist_ok=True)

    def capture(self, task_id):
        started = self.clock()
        frame = self.camera.capture(task_id)
        if (not isinstance(frame, Frame) or frame.source_id != self.source_id or frame.task_id != task_id
                or not re.fullmatch("[0-9a-f]{32}", frame.evidence_id)
                or not started <= frame.observed_at_ms <= self.clock()
                < frame.observed_at_ms + self.host["max_age_ms"]):
            raise ValueError("capture mismatch or stale frame")
        # An independent photo on disk is never fed back into inspect().
        images = self.folder / "photos"
        images.mkdir(exist_ok=True)
        path = images / (frame.evidence_id + ".jpg")
        with path.open("xb") as stream:
            stream.write(frame.jpeg)
        meta = {k: getattr(frame, k) for k in ("task_id", "source_id", "evidence_id", "observed_at_ms")}
        path.with_suffix(".json").write_text(json.dumps(dict(meta, mode=self.mode), indent=2), encoding="utf-8")
        self.photo_path = path
        self.photo_meta = meta
        return frame

    def _current(self, flow):
        db = flow.store.db.connection
        identity = sha256(json.dumps([self.host, asdict(self.inspector.config), self.mode],
                                     sort_keys=True).encode()).hexdigest()
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS desk_current "
                       "(id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT, case_id TEXT)")
        row = db.execute("SELECT identity,case_id FROM desk_current WHERE id=1").fetchone()
        if row is not None:
            if row[0] != identity:
                raise ValueError("desktop binding changed; use a separate local folder")
            return flow.get(row[1])
        return self._create(flow, identity)

    def _create(self, flow, identity):
        # A durable new case is created before switching the active pointer.
        db = flow.store.db.connection
        case_id = "desk-" + uuid4().hex
        with db:
            case = flow.create(case_id, self.inspector.config)
            db.execute("INSERT OR REPLACE INTO desk_current VALUES(1,?,?)", (identity, case_id))
        return case

    def run(self, action):
        self.photo_path = None
        self.photo_meta = None
        with SqliteWorkflowStore(self.folder / "workflow.sqlite") as store:
            flow = Workflow(store, clock=self.clock)
            case = self._current(flow)
            cid = case["case_id"]
            report = None
            if action == "photo":
                self.capture(uuid4().hex)
            elif action in ("inspect", "verify"):
                state = case["state"]
                fresh = self._fresh(case)
                allowed = (state == "awaiting_verification" if action == "verify" else
                           state in ("awaiting_observation", "needs_review") or
                           (state == "awaiting_confirmation" and not fresh))
                if not allowed:
                    raise ValueError("case is not ready for this operation")
                # Every inspection creates its own task and fresh capture.
                report = self.inspector.inspect(cid, uuid4().hex)
                save_report(self.folder / "checks", report, mode=self.mode, label=None)
                if "failure" not in report:
                    obs, evidence = workflow_evidence(report)
                    case = flow.observe(cid, obs, evidence_id=evidence, scope=(
                        self.inspector.config.scene_id, self.inspector.config.check_id,
                        self.inspector.config.revision))
            elif action == "confirm":
                case = flow.confirm(cid, actor="local-operator")
            elif action == "handled":
                case = flow.handled(cid, actor="local-operator")
            elif action == "cancel":
                case = flow.cancel(cid, actor="local-operator")
            elif action == "new":
                if case["state"] not in TERMINAL:
                    raise ValueError("finish or cancel the current case first")
                identity = store.db.connection.execute("SELECT identity FROM desk_current").fetchone()[0]
                case = self._create(flow, identity)
            elif action not in ("status", "export"):
                raise ValueError("unknown desktop action")
            cases = [json.loads(row[0]) for row in store.db.connection.execute(
                "SELECT payload FROM workflows ORDER BY rowid DESC")]
            result = dict(case=case, fresh=self._fresh(case), photo=self.photo_path, photo_meta=self.photo_meta,
                          report=report, cases=cases, mode=self.mode)
            if action == "export":
                result["export"] = self.export(cases)
            return result

    def _fresh(self, case):
        if not case["evidence"]:
            return False
        observed = case["evidence"][-1]["observation"]["observed_at_ms"]
        return observed <= self.clock() < observed + case["config"]["max_age_ms"]

    def export(self, cases):
        folder = self.folder / "reports"
        folder.mkdir(exist_ok=True)
        path = folder / (uuid4().hex + ".md")
        lines = ["# 桌灯检查记录", "", "记录模式 " + self.mode, "",
                 "模型结论未经人工逐图确认，不能据此统计识别准确率。", ""]
        for case in cases:
            lines += ["## " + case["case_id"], "", "当前状态 " + STATES[case["state"]], "",
                      "| 记录时间 | 事件 | 观察或处理结果 |", "| --- | --- | --- |"]
            evidence = {e["evidence_id"]: e["observation"] for e in case["evidence"]}
            for event in case["history"]:
                obs = evidence.get(event.get("evidence_id"))
                detail = (obs["finding"] + " / " + obs["detail"]) if obs else {
                    "created": "创建", "confirmed": "本机操作人接手",
                    "handled": "本机操作人登记处理完成", "cancelled": "取消",
                }.get(event["event"], event["event"])
                lines.append(f"| {stamp(event['at_ms'])} | {event['event']} | {detail} |")
                if obs:
                    link = "../photos/" + event["evidence_id"] + ".jpg"
                    lines += [f"| {stamp(obs['observed_at_ms'])} | 采集 | [本机照片]({link}) |"]
            lines.append("")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

"""Local, read-only checklist decisions for the workshop desktop shortcut."""
from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4

from .checklist import evaluate
from .controller import now_ms as clock_ms


CONFIG = Path(__file__).resolve().parents[2] / "examples" / "checklist"
REPORTS = Path(".spiderman") / "checks"
CHOICES = {"off": ("off", "on"), "closed": ("closed", "open")}
STATES = {"off": "已关", "on": "开启", "closed": "已关", "open": "打开", "uncertain": "不确定"}
MODES = {"sample": "示例回放 · 未采集现场数据", "import": "文件导入 · 来源未经认证",
         "self": "本人自报 · 未经摄像头核验"}
RESULTS = {"passed": "必查项通过", "needs_attention": "有遗漏", "needs_review": "待核实"}
REASONS = {
    "missing_observation": "缺少记录", "source_unbound": "来源未绑定",
    "wrong_source": "来源不符", "future_evidence": "时间异常", "stale_evidence": "记录过期",
    "uncertain": "不确定", "error": "观察失败", "backend_error": "判断失败",
}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


class QuickCheck:
    def __init__(self, folder=REPORTS):
        self.folder = folder
        self.scene = _read(CONFIG / "workspace.json")
        self.deployment = _read(CONFIG / "desktop.json")

    def sample(self):
        batch = _read(CONFIG / "needs-attention.json")
        result = evaluate(self.scene, self.deployment, batch, now_ms=1100)
        return {"mode": "sample", "result": result}

    def load(self, path, *, now_ms=None):
        batch = _read(path)
        return self._record("import", self.scene, self.deployment, batch, now_ms)

    def submit(self, states, *, now_ms=None):
        # A single declaration at submission time, with its own source and no devices.
        checks = {item["check_id"]: item for item in self.scene["checks"]}
        if not states or states.keys() - checks.keys():
            raise ValueError("请至少填写一个有效检查项")
        manual = [dict(check, source_role="member") for check in checks.values()]
        for check in manual:
            check.pop("action", None)
        scene = dict(self.scene, revision=self.scene["revision"] + "-self", checks=manual)
        deployment = {"version": "1", "deployment_id": "self", "revision": "d1",
                      "sources": {"member": "self-report"}, "device_roles": {}}
        timestamp = clock_ms() if now_ms is None else now_ms
        inspection_id = uuid4().hex
        observations = []
        for key, state in states.items():
            choices = CHOICES[checks[key]["expected_state"]]
            if state not in (*choices, "uncertain"):
                raise ValueError("无效的自报状态")
            obs = {"check_id": key, "evidence_id": inspection_id, "task_id": uuid4().hex,
                   "source_id": "self-report", "observed_at_ms": timestamp,
                   "evidence_ref": f"self-report/{inspection_id}", "detail": "提交时自报",
                   "finding": "uncertain" if state == "uncertain" else "known"}
            if state != "uncertain":
                obs["observed_state"] = state
            observations.append(obs)
        batch = {"version": "1", "inspection_id": inspection_id, "scene_id": scene["scene_id"],
                 "scene_revision": scene["revision"], "deployment_id": deployment["deployment_id"],
                 "deployment_revision": deployment["revision"], "observations": observations,
                 "exceptions": []}
        return self._record("self", scene, deployment, batch, timestamp)

    def _record(self, mode, scene, deployment, batch, now_ms):
        result = evaluate(scene, deployment, batch, now_ms=clock_ms() if now_ms is None else now_ms)
        report = {"mode": mode, "result": result}
        self.folder.mkdir(parents=True, exist_ok=True)
        # Never use a supplied inspection ID as a filename.
        path = self.folder / f"{result['evaluated_at_ms']}-{uuid4().hex}.json"
        with path.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
        return report


def summary(report):
    result = report["result"]
    mode = report["mode"]
    title = MODES[mode]
    if mode != "sample":
        title += datetime.fromtimestamp(result["evaluated_at_ms"] / 1000).strftime("    %Y-%m-%d %H:%M:%S")
    lines = [title, RESULTS[result["status"]]]
    for item in result["items"]:
        status = item["status"]
        if status == "abnormal":
            state = item["observation"]["observed_state"]
            note = "待处理 · " + STATES.get(state, "与预期不符")
        elif status == "review":
            note = "待核实 · " + REASONS.get(item["reason"], "无法判断")
        elif status == "exempt":
            note = "例外 · 依据见保存记录"
        else:
            note = "正常"
        lines.append(f"{item['target']}    {note}")
    return "\n".join(lines)

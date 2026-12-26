"""Optional MiniCPM explanation of already validated security events."""
from __future__ import annotations

import json
import re

MODEL_ID = "MiniCPM-V-4.7-1B"
SYSTEM_PROMPT = (
    "你是安全值守助手的解释器。输入是本地确定性规则生成的结构化事件。"
    "只返回严格 JSON，顶层键必须精确为 summary、possible_causes、checks、uncertainty。"
    "summary 是不超过 500 字的当前事实摘要。possible_causes、checks、uncertainty "
    "必须是字符串数组，每项不超过 200 字，最多 5 项。"
    "用简短中文，建议只做人工核对。nonlocal 是非回环监听，不说明公网可达。"
    "不要把相关性写成已确认攻击，不要创建新事件，不要降低严重度，"
    "不要返回封禁、隔离、shell、防火墙或其他执行动作。"
)


def _string_list(value, *, maximum=5, limit=200):
    return (isinstance(value, list) and len(value) <= maximum
            and all(isinstance(item, str) and item.strip() and len(item) <= limit
                    for item in value))


def safe_facts(report):
    """Never relay host identifiers, free text, port numbers, or arbitrary evidence."""
    kinds = {"collector_unavailable", "host_resource_high", "interface_down",
             "gateway_unreachable", "gateway_unknown", "service_unreachable",
             "service_unknown", "new_listening_port", "connection_burst"}
    facts = []
    for event in report.get("events", [])[:12]:
        kind = event.get("event_type")
        if kind not in kinds:
            continue
        evidence = event.get("evidence", {})
        data = {k: evidence[k] for k in ("count", "local", "nonlocal", "value",
                                        "threshold", "attempts", "failures", "connections")
                if type(evidence.get(k)) in (int, float) and 0 <= evidence[k] <= 10_000_000}
        metric = evidence.get("metric")
        if metric in ("cpu_percent", "memory_percent", "disk_percent"):
            data["metric"] = metric
        if kind == "connection_burst":
            data["synthetic"] = True
        facts.append({"type": kind, "evidence": data})
    metrics = report.get("metrics", {})
    return {"events": facts, "baseline_missing": "baseline_missing" in report.get("limitations", []),
            "metrics": {key: metrics[key] for key in ("cpu_percent", "memory_percent", "disk_percent",
                                                      "connections", "listeners", "gateway")
                        if type(metrics.get(key)) in (bool, int, float)}}


class SecurityExplainer:
    def __init__(self, model, *, model_id=MODEL_ID):
        self.model = model
        self.model_id = model_id

    def explain(self, report: dict) -> dict:
        safe = safe_facts(report)
        try:
            reply = self.model.complete_json(
                SYSTEM_PROMPT,
                json.dumps(safe, ensure_ascii=False, separators=(",", ":")),
            )
            if not isinstance(reply, dict) or set(reply) != {
                    "summary", "possible_causes", "checks", "uncertainty"}:
                raise ValueError
            if (not isinstance(reply["summary"], str) or not reply["summary"].strip()
                    or len(reply["summary"]) > 500):
                raise ValueError
            for key in ("possible_causes", "checks", "uncertainty"):
                if not _string_list(reply[key]):
                    raise ValueError
            output = " ".join([reply["summary"], *reply["possible_causes"], *reply["checks"], *reply["uncertainty"]])
            if re.search(r"[\x00-\x1f\x7f\x60]|https?://|powershell|cmd\.exe|sudo |封禁|关闭防火墙|确认入侵|已遭攻击", output, re.I):
                raise ValueError
        except Exception:
            return {"available": False, "reason": "invalid_reply", "model": self.model_id}
        return {
            "available": True,
            "model": self.model_id,
            "summary": reply["summary"],
            "possible_causes": reply["possible_causes"],
            "checks": reply["checks"],
            "uncertainty": reply["uncertainty"],
        }

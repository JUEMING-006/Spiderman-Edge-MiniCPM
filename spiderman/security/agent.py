"""Observation adapter for the existing Spiderman-Edge agent framework."""
from __future__ import annotations


class SecurityAgent:
    def __init__(self, service):
        self.service = service

    def observe(self, task: dict) -> dict:
        return self.observe_report(task, self.service.check())

    @staticmethod
    def observe_report(task, report):
        """Use the verified snapshot, without performing another collection."""
        events = report.get("events", [])
        if any(event.get("status") != "unknown" and
               event.get("severity") in ("warning", "critical") for event in events):
            finding = "present"
        elif report.get("summary", {}).get("unknown", 0) or "baseline_missing" in report.get("limitations", []):
            finding = "uncertain"
        else:
            finding = "absent"
        labels = [str(event.get("event_type", "unknown")) for event in events[:6]]
        detail = "安全状态：" + (",".join(labels) if labels else "未发现规则异常")
        return {
            "version": "0.1",
            "kind": "observation",
            "task_id": task["task_id"],
            "source": "security-monitor",
            "observed_at_ms": report["checked_at_ms"],
            "intent": "describe",
            "finding": finding,
            "detail": detail[:256],
        }

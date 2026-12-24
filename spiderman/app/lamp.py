"""Link one desk-lamp checklist to a human verification case."""
from ..decision.rules import CheckConfig
from ..protocol import message
from .checklist import evaluate
from .checklist_config import validated
from .controller import now_ms


class LampInspector:
    """The caller binds the camera, model and deployment before each inspection."""

    def __init__(self, scene, deployment, camera, model, *, clock=now_ms):
        self.scene = validated("scene", scene)
        self.deployment = validated("deployment", deployment)
        check, = self.scene["checks"]
        if (self.scene["scene_id"] != "desk-lamp" or check["check_id"] != "lighting"
                or not check["required"] or check["expected_state"] != "off"
                or check["source_role"] != "camera" or "action" in check):
            raise ValueError("expected a single advisory desk-lamp check")
        source = self.deployment["sources"].get("camera")
        if not source or source != camera.source_id:
            raise ValueError("camera binding mismatch")
        self.config = CheckConfig(self.scene["scene_id"], check["check_id"], self.scene["revision"],
                                  source, "absent", check["max_age_ms"])
        self.camera, self.model, self.clock = camera, model, clock

    def inspect(self, inspection_id, task_id):
        cfg = self.config
        batch = validated("batch", {
            "version": "1", "inspection_id": inspection_id,
            "scene_id": cfg.scene_id, "scene_revision": cfg.revision,
            "deployment_id": self.deployment["deployment_id"],
            "deployment_revision": self.deployment["revision"],
            "observations": [], "exceptions": [],
        })
        started = self.clock()
        report = {"task_id": task_id, "requested_at_ms": started}
        try:
            frame = self.camera.capture(task_id)
        except (OSError, ValueError):
            report["failure"] = "capture_failed"
        else:
            received = report["received_at_ms"] = self.clock()
            if frame.task_id != task_id or frame.source_id != cfg.source:
                report["failure"] = "capture_mismatch"
            elif not started <= frame.observed_at_ms <= received < frame.observed_at_ms + cfg.max_age_ms:
                report["failure"] = "capture_time_invalid"
            else:
                result = self.model.observe(frame.jpeg)
                report.update(model_id=result.model_id, elapsed_ms=result.elapsed_ms,
                              inference_finished_at_ms=self.clock())
                obs = {
                    "check_id": cfg.check_id, "task_id": task_id, "source_id": frame.source_id,
                    "evidence_id": frame.evidence_id, "evidence_ref": "frame/" + frame.evidence_id,
                    "observed_at_ms": frame.observed_at_ms, "finding": result.finding,
                    "detail": result.detail,
                }
                if result.finding == "known":
                    obs["observed_state"] = result.observed_state
                batch["observations"].append(obs)
        report["result"] = evaluate(self.scene, self.deployment, batch, now_ms=self.clock())
        return report


def workflow_evidence(report):
    """Map light present/absent to v0.1 without promoting a review to a match."""
    item, = report["result"]["items"]
    obs = item["observation"]
    if not obs:
        raise ValueError("no fresh capture for this task")
    if item["status"] == "review":
        finding = "error" if obs["finding"] == "error" else "uncertain"
    else:
        finding = {"on": "present", "off": "absent"}[obs["observed_state"]]
    return message("observation", task_id=obs["task_id"], source=obs["source_id"],
                   observed_at_ms=obs["observed_at_ms"], intent="report_marker",
                   finding=finding, detail=obs["detail"]), obs["evidence_id"]

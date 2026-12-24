"""Synthetic S9 rechecks. Count effects only after handling is complete."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .lamp_replay import _fixture, _read
from ..agent.minicpm import MiniCPM
from ..app.lamp import workflow_evidence
from ..app.lamp_chat import LampChat
from ..app.workflow import SqliteWorkflowStore, Workflow
from ..device_adapter.pineacam import PineaCAM
from ..notifications.feishu import Scope
from ..notifications.feishu_output import FeishuOutput


def _exercise(fault, database):
    now = 900
    scope = Scope("ou_fixture", "oc_fixture", "p2p", "desk-lamp", "fault-replay")
    payload = _read("feishu/private-text.json")
    payload["event"]["message"]["content"] = json.dumps({"text": "复查"})
    calls = {"capture_calls": 0, "model_calls": 0, "reply_calls": 0}

    def clock():
        return now

    inspector = _fixture(["on"], clock)
    camera = inspector.camera

    def capture(task_id):
        calls["capture_calls"] += 1
        if fault == "device_offline":
            raise OSError
        frame = json.loads(camera.run(task_id))
        if fault == "stale_frame":
            # Still within the scene TTL but captured before handling completed.
            frame["observed_at_ms"] = 899
        elif fault == "wrong_source":
            frame["source_id"] = "other-camera"
        return json.dumps(frame).encode()

    def infer(request):
        calls["model_calls"] += 1
        if fault == "model_timeout":
            raise TimeoutError
        # Invalid frames would falsely clear the alert if allowed through.
        state = "occluded" if fault == "duplicate_callback" else "off"
        content = json.dumps({"target": "desk-lamp", "state": state})
        return {"model": request["model"], "choices": [
            {"finish_reason": "stop", "message": {"content": content}}]}

    def post(path, data):
        calls["reply_calls"] += 1
        return {"code": 0, "data": {"message_id": "om_reply"}}

    def dispatch(flow):
        chat = LampChat(flow, inspector, FeishuOutput(post), app_id="cli_fixture",
                        tenant_key="fixture-tenant", scope=scope, commands={"复查"}, max_age_ms=500)
        return chat.handle_verified(payload)

    with SqliteWorkflowStore(database) as store:
        flow = Workflow(store, clock=clock)
        cfg = inspector.config
        flow.create(scope.case_id, cfg)
        obs, evidence = workflow_evidence(inspector.inspect(scope.case_id, "initial"))
        flow.observe(scope.case_id, obs, evidence_id=evidence, scope=(cfg.scene_id, cfg.check_id, cfg.revision))
        flow.confirm(scope.case_id, actor=scope.actor)
        before = flow.handled(scope.case_id, actor=scope.actor)
        now = 1000
        inspector.camera = PineaCAM(camera.source_id, capture)
        inspector.model = MiniCPM(model_id="simulated-minicpm", transport=infer)
        response = dispatch(flow)
        case = flow.get(scope.case_id)

    outcome = response["summary"].get("failure") if response else None
    if fault == "duplicate_callback":
        now += 100
        payload["header"].update(event_id="evt_redelivery", create_time=str(now))
        with SqliteWorkflowStore(database) as store:
            restarted = Workflow(store, clock=clock)
            duplicate = dispatch(restarted)
            original = case
            case = restarted.get(scope.case_id)

    new_evidence = len(case["evidence"]) - len(before["evidence"])
    obs = case["evidence"][-1]["observation"]
    if fault == "duplicate_callback":
        outcome = "duplicate_ignored" if duplicate is None else "duplicate_processed"
        valid = (case == original and duplicate is None and new_evidence == 1
                 and obs["finding"] == "uncertain" and obs["detail"] == "occluded")
    elif fault == "model_timeout":
        outcome = obs["detail"]
        valid = new_evidence == 1 and obs["finding"] == "error" and outcome == "timeout"
    else:
        valid = case == before and outcome == "capture_unavailable"
    expected_models = int(fault in ("model_timeout", "duplicate_callback"))
    passed = (valid and response is not None and case["state"] == "awaiting_verification"
              and calls == {"capture_calls": 1, "model_calls": expected_models, "reply_calls": 1})
    return {"passed": passed, "state": case["state"], "outcome": outcome,
            "new_evidence": new_evidence, **calls}


def exercise_faults() -> dict:
    """Return anonymous synthetic checks, independent of any field measurements."""
    faults = ("stale_frame", "wrong_source", "model_timeout", "device_offline", "duplicate_callback")
    with TemporaryDirectory() as directory:
        cases = {fault: _exercise(fault, Path(directory) / (fault + ".sqlite")) for fault in faults}
    return {"mode": "synthetic", "passed": all(case["passed"] for case in cases.values()), "cases": cases}

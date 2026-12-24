"""Synthetic photo, inspection and recheck through the real local adapters."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..agent.minicpm import MiniCPM
from ..app.lamp import LampInspector, workflow_evidence
from ..app.workflow import SqliteWorkflowStore, Workflow
from ..device_adapter.pineacam import PineaCAM
from ..notifications.feishu import COMMANDS, Event, FeishuReplay, Scope


EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _read(path):
    return json.loads((EXAMPLES / path).read_text(encoding="utf-8"))


def _fixture(states, clock):
    scene = _read("checklist/lamp.json")
    deployment = _read("checklist/pineacam-replay.json")
    frame = _read("pineacam/frame-v1.json")
    responses = iter(states)

    def capture(task_id):
        return json.dumps(dict(frame, task_id=task_id, evidence_id=uuid4().hex,
                               observed_at_ms=clock())).encode()

    def transport(request):
        content = json.dumps({"target": "desk-lamp", "state": next(responses)})
        return {"model": "simulated-minicpm", "choices": [
            {"finish_reason": "stop", "message": {"content": content}},
        ]}

    camera = PineaCAM(frame["source_id"], capture)
    model = MiniCPM(model_id="simulated-minicpm", transport=transport)
    return LampInspector(scene, deployment, camera, model, clock=clock)


def rehearse():
    """Exercise the recording and aggregation code with synthetic measurements."""
    from ..app.lamp_host import save_report
    from ..app.lamp_report import summarize

    now = 1000
    samples = [(label, "sample", None) for label in ("on", "off", "occluded") for _ in range(3)]
    pairs = [(label, phase, f"round-{n}") for n in range(1, 4)
             for label, phase in (("on", "before"), ("off", "after"))]
    inspector = _fixture(["on"] * 3 + ["off"] * 3 + ["occluded"] * 3 + ["on", "off"] * 3,
                         lambda: now)
    with TemporaryDirectory() as directory:
        for label, phase, group in samples + pairs:
            now += 100
            report = inspector.inspect(uuid4().hex, uuid4().hex)
            save_report(Path(directory), report, mode="synthetic", label=label, phase=phase, round_id=group)
        return summarize(Path(directory))


def replay_lamp(database=":memory:"):
    now = 1000
    inspection_id = "replay-" + uuid4().hex
    latest = None
    inspector = _fixture(("on", "occluded", "off"), lambda: now)

    def inspect(case_id, task_id):
        nonlocal latest
        latest = inspector.inspect(case_id, task_id)
        return workflow_evidence(latest)

    with SqliteWorkflowStore(database) as store:
        flow = Workflow(store, clock=lambda: now)
        flow.create(inspection_id, inspector.config)
        scope = Scope("example-operator", "example-chat", "p2p", inspector.config.scene_id, inspection_id)
        bot = FeishuReplay(flow, grants={scope: COMMANDS}, inspect=inspect,
                           photo=lambda scene_id, task_id: inspector.camera.capture(task_id),
                           max_event_age_ms=500)
        steps = []
        for command in ("拍照", "检查", "状态", "接手", "处理完成", "复查", "复查"):
            now += 100
            summary = bot.dispatch(Event(uuid4().hex, scope, command, now))
            step = {"command": command, **summary}
            if command in ("检查", "复查"):
                result = latest["result"]
                obs = result["items"][0]["observation"]
                step.update(task_id=obs["task_id"], evidence_id=obs["evidence_id"],
                            lamp=obs.get("observed_state", obs["detail"]), status=result["status"])
            steps.append(step)
        return {"mode": "synthetic", "inspection_id": inspection_id, "steps": steps,
                "state": flow.get(inspection_id)["state"]}

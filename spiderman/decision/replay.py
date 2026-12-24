"""Validate local replay files, then evaluate rules or run memory-only devices."""
from copy import deepcopy
from dataclasses import asdict
from importlib.resources import files
import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from .rules import ActionGrant, CheckConfig, DecisionContext, RulePolicy
from ..protocol import ContractError, message, validate


SCHEMA = json.loads(files(__package__).joinpath("replay-v1.schema.json").read_text("utf-8"))
Draft202012Validator.check_schema(SCHEMA)
_VALIDATOR = Draft202012Validator(SCHEMA)


def replay(payload: dict, *, simulate: bool = False, store=None) -> dict:
    """Replay a trusted local fixture. It grants no access to real hardware."""
    try:
        _VALIDATOR.validate(payload)
    except ValidationError as exc:
        path = ".".join(map(str, exc.absolute_path)) or "$"
        raise ContractError(f"decision_replay.{path}: {exc.message}") from None
    case = deepcopy(payload)
    obs = validate(case["observation"], "observation")
    devices = tuple(validate(d, "device") for d in case["devices"])
    if len({d["device_id"] for d in devices}) != len(devices):
        raise ContractError("duplicate replay device_id")
    config = CheckConfig(**case["config"])
    context_data = case["context"]
    context_data["grants"] = tuple(ActionGrant(**g) for g in context_data.get("grants", []))
    context = DecisionContext(**context_data)
    policy = RulePolicy(config, lambda: context, clock=lambda: case["now_ms"])
    if store is not None and not simulate:
        raise ValueError('store requires a simulated task run')
    if not simulate:
        return {"decision": asdict(policy.decide(obs, devices))}
    # Imported here so the production decision module does not depend on mocks.
    from ..app.controller import Controller
    from ..mocks.device import MockDevice

    class ReplayAgent:
        def observe(self, task):
            return obs.copy()

    simulated = [MockDevice(d["device_id"], d["capabilities"], clock=lambda: case["now_ms"])
                 for d in devices]
    core = Controller(simulated, clock=lambda: case["now_ms"], store=store)
    task = message("task", task_id=obs["task_id"], instruction="重放人工观察样例",
                   image_ref="replay-only")
    run = core.start(task, ReplayAgent(), policy)
    return {"simulation": asdict(run)}

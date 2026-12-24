"""Single-event-loop coordinator with optional durable task snapshots."""
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from time import time_ns
from uuid import uuid4

from ..agent import Agent
from ..decision import Authorization, Decision, ExecutionGuard, Policy
from ..device_adapter import Device
from ..protocol import CORRELATION, ContractError, correlation, message, validate


def now_ms() -> int:
    return time_ns() // 1_000_000


@dataclass
class Run:
    task_id: str
    report: str
    state: str = "reported"
    command: dict | None = None
    history: list[dict] = field(default_factory=list)
    decision: Decision | None = None


class Controller:
    """Call from one event loop. Async transports enqueue their callbacks there."""

    def __init__(self, devices: Iterable[Device], clock: Callable[[], int] = now_ms, *, store=None):
        self.store = store
        self.clock = clock
        self.devices: dict[str, Device] = {}
        self.descriptors: dict[str, dict] = {}
        self.runs: dict[str, Run] = {}
        for device in devices:
            info = validate(device.describe(), "device")
            key = info["device_id"]
            if key in self.devices:
                raise ValueError(f"duplicate device: {key}")
            self.devices[key] = device
            self.descriptors[key] = info

        if self.store is not None:
            for run in self.store.load():
                if run.state in {'sent','accepted','running'}:
                    run.history.append({'recovery': 'interrupted execution; reconcile without retransmission',
                                        'previous_state':run.state})
                    run.state = 'unknown'
                    self.store.save(run)
                elif run.state == 'analyzing':
                    run.state,run.report = 'failed','analysis interrupted; submit a new task with fresh evidence'
                    run.history.append({'recovery':'interrupted analysis'})
                    self.store.save(run)
                self.runs[run.task_id] = run

    def _save(self, run):
        if self.store is not None:
            self.store.save(run)

    def start(self, task: dict, agent: Agent, policy: Policy,
              target: str | None = None, ttl_ms: int = 3000) -> Run:
        # Persist every return path, including report-only and validation failures.
        key = validate(task, 'task')['task_id']
        try:
            return self._start(task, agent, policy, target, ttl_ms)
        finally:
            if key in self.runs:
                self._save(self.runs[key])

    def _start(self, task: dict, agent: Agent, policy: Policy,
              target: str | None = None, ttl_ms: int = 3000) -> Run:
        validate(task, "task")
        key = task["task_id"]
        if key in self.runs:
            raise ValueError(f"duplicate task: {key}")
        if ttl_ms <= 0:
            raise ValueError("ttl_ms must be positive")
        run = Run(key, "", "analyzing")
        if self.store is not None:
            run.history.append({"task":task.copy()})
            self.store.create(run)
        self.runs[key] = run
        try:
            obs = validate(agent.observe(task), "observation")
            if obs["task_id"] != key:
                raise ContractError("observation belongs to another task")
        except (ValueError, OSError) as exc:
            run.state, run.report = "failed", str(exc)
            return run
        run.history.append(obs)
        self._save(run)
        options = tuple(info for name, info in self.descriptors.items()
                        if target is None or name == target)
        if obs["finding"] == "error":
            run.state, run.report = "failed", obs["detail"]
            return run
        try:
            decision = policy.decide(obs.copy(), options)
            if not isinstance(decision, Decision):
                raise ContractError("policy must return a Decision")
        except (ValueError, OSError) as exc:
            run.state, run.report = "failed", str(exc)
            return run
        run.decision = decision
        run.history.append({"decision": asdict(decision)})
        run.report, run.state = decision.report, "reported"
        if decision.action is None:
            return run
        if obs["finding"] == "uncertain" or obs["intent"] == "unknown":
            run.state = "rejected"
            return run
        eligible = [info["device_id"] for info in options
                    if decision.action in info["capabilities"]
                    and (decision.target is None or info["device_id"] == decision.target)]
        if not eligible:
            run.state = "unsupported"
            return run
        # Deterministic baseline. A future allocator can supply an explicit target.
        device_id = sorted(eligible)[0]
        expires_at_ms = self.clock() + ttl_ms
        if isinstance(policy, ExecutionGuard):
            try:
                approval = policy.authorize(obs.copy(), self.descriptors[device_id], decision.action)
                if (not isinstance(approval, Authorization) or type(approval.allowed) is not bool
                        or not isinstance(approval.reason, str) or not approval.reason.strip()):
                    raise ContractError("execution guard must return an Authorization")
                if approval.allowed and (type(approval.expires_at_ms) is not int
                                         or approval.expires_at_ms <= self.clock()):
                    approval = Authorization(False, "authorization_expired")
            except (ValueError, OSError) as exc:
                approval = Authorization(False, "authorization_error")
                run.history.append({"authorization_error": str(exc)})
            run.history.append({"authorization": asdict(approval)})
            if not approval.allowed:
                run.state, run.report = "rejected", "执行前检查未通过"
                run.decision = replace(decision, report=run.report, action=None, target=None,
                                       outcome="rejected", reason=approval.reason)
                return run
            expires_at_ms = min(expires_at_ms, approval.expires_at_ms)
        run.command = message("command", task_id=key, device_id=device_id,
                              assignment_id=uuid4().hex, command_id=uuid4().hex,
                              action=decision.action, expires_at_ms=expires_at_ms)
        run.state = "sent"
        run.history.append(run.command.copy())
        self._save(run)
        try:
            reply = self.devices[device_id].submit(run.command.copy())
            if not self._matches(run, validate(reply, "receipt")):
                raise ContractError("uncorrelated initial receipt")
            self.receive(reply)
        except (OSError, ContractError) as exc:
            self._unknown(run, exc)
        return run

    @staticmethod
    def _matches(run: Run, receipt: dict) -> bool:
        return run.command is not None and all(
            run.command[k] == receipt[k] for k in CORRELATION
        )

    @staticmethod
    def _unknown(run: Run, exc: Exception) -> None:
        run.state = "unknown"
        run.history.append({"transport_error": str(exc)})

    def receive(self, receipt: dict) -> bool:
        validate(receipt, 'receipt')
        try:
            return self._receive(receipt)
        finally:
            run = self.runs.get(receipt['task_id'])
            if run is not None:
                self._save(run)

    def _receive(self, receipt: dict) -> bool:
        validate(receipt, "receipt")
        run = self.runs.get(receipt["task_id"])
        if run is None or not self._matches(run, receipt):
            return False
        run.history.append(receipt.copy())
        if run.state in {"succeeded", "failed", "cancelled"}:
            return False
        status = receipt["status"]
        if run.state == "running" and status == "accepted":
            return False
        run.state = status
        return True

    def cancel(self, task_id: str) -> Run:
        try:
            return self._cancel(task_id)
        finally:
            if task_id in self.runs:
                self._save(self.runs[task_id])

    def _cancel(self, task_id: str) -> Run:
        run = self.runs[task_id]
        if not run.command or run.state in {"succeeded", "failed", "cancelled"}:
            return run
        request = message("cancel", **correlation(run.command))
        run.history.append(request.copy())
        self._save(run)
        try:
            reply = validate(self.devices[request["device_id"]].cancel(request), "receipt")
            if not self._matches(run, reply):
                raise ContractError("uncorrelated cancel receipt")
            self.receive(reply)
        except (OSError, ContractError) as exc:
            self._unknown(run, exc)
        return run

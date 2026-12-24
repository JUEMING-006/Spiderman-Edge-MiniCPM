"""Local decision rules. No model calls, device I/O or scene-specific branches."""
from collections.abc import Callable
from dataclasses import dataclass
from time import time_ns
from typing import Protocol

from . import Authorization, Decision
from ..protocol import validate


@dataclass(frozen=True)
class CheckConfig:
    scene_id: str
    check_id: str
    revision: str
    source: str
    expected_finding: str
    max_age_ms: int = 5000
    action: str | None = None
    device_id: str | None = None

    def __post_init__(self):
        for field in (self.scene_id, self.check_id, self.revision, self.source):
            if not isinstance(field, str) or not field.strip():
                raise ValueError("scope, revision and source must be nonempty strings")
        if self.expected_finding not in ("present", "absent"):
            raise ValueError("expected_finding must be present or absent")
        if type(self.max_age_ms) is not int or self.max_age_ms <= 0:
            raise ValueError("max_age_ms must be a positive integer")
        if (self.action is None) != (self.device_id is None):
            raise ValueError("action and device_id must be configured together")
        if self.action is not None:
            validate({"version": "0.1", "kind": "device", "device_id": self.device_id,
                      "capabilities": [self.action]}, "device")


@dataclass(frozen=True)
class ActionGrant:
    task_id: str
    scene_id: str
    check_id: str
    revision: str
    device_id: str
    action: str
    observed_at_ms: int
    expires_at_ms: int


@dataclass(frozen=True)
class DecisionContext:
    task_id: str
    scene_id: str
    check_id: str
    revision: str
    cancelled: bool = False
    exception_until_ms: int | None = None
    grants: tuple[ActionGrant, ...] = ()


@dataclass(frozen=True)
class JudgmentRequest:
    finding: str
    expected_finding: str
    detail: str


@dataclass(frozen=True)
class Judgment:
    outcome: str
    reason: str
    backend: str


class JudgmentBackend(Protocol):
    def judge(self, request: JudgmentRequest) -> Judgment:
        """Return match, mismatch or review. Never return a device action."""
        ...


class RuleBackend:
    def judge(self, request: JudgmentRequest) -> Judgment:
        outcome = "match" if request.finding == request.expected_finding else "mismatch"
        return Judgment(outcome, "比较观察与配置的预期状态", "rules-v1")


class ReportPolicy:
    """A v0.1 marker/description baseline that never requests device control."""

    def decide(self, observation: dict, devices: tuple[dict, ...]) -> Decision:
        obs = validate(observation, "observation")
        if obs["intent"] == "unknown":
            return Decision("无法识别任务意图", outcome="rejected", reason="unknown_intent")
        if obs["finding"] in ("uncertain", "error"):
            return Decision("观察未完成，请复查", outcome="review", reason=obs["finding"])
        if obs["intent"] == "describe":
            return Decision(obs["detail"], outcome="report", reason="description")
        if obs["finding"] == "present":
            return Decision("发现测试标记，等待人员处理", outcome="notify", reason="marker_present")
        return Decision("未发现测试标记", outcome="record", reason="marker_absent")


class RulePolicy:
    """One check bound to live, application-owned context within one process."""

    def __init__(self, config: CheckConfig, context: Callable[[], DecisionContext], *,
                 clock: Callable[[], int] | None = None,
                 backend: JudgmentBackend | None = None):
        self.config = config
        self.context = context
        self.clock = clock or (lambda: time_ns() // 1_000_000)
        self.backend = backend if backend is not None else RuleBackend()

    def _check(self, obs: dict, ctx: DecisionContext, now: int) -> str | None:
        cfg = self.config
        if (ctx.scene_id, ctx.check_id, ctx.revision) != (cfg.scene_id, cfg.check_id, cfg.revision):
            return "wrong_scope"
        if ctx.task_id != obs["task_id"]:
            return "wrong_task"
        if ctx.cancelled:
            return "cancelled"
        if obs["source"] != cfg.source:
            return "wrong_source"
        if obs["intent"] == "unknown":
            return "unknown_intent"
        if obs["finding"] == "error":
            return "observation_error"
        if obs["finding"] == "uncertain":
            return "uncertain"
        if obs["observed_at_ms"] > now:
            return "future_evidence"
        if now >= obs["observed_at_ms"] + cfg.max_age_ms:
            return "stale_evidence"
        return None

    @staticmethod
    def _exception(ctx: DecisionContext, now: int) -> bool:
        return ctx.exception_until_ms is not None and now < ctx.exception_until_ms

    def _result(self, outcome: str, reason: str, detail: str, *,
                action: str | None = None, backend: str = "") -> Decision:
        return Decision(detail, action, self.config.device_id if action else None,
                        outcome, reason, backend)

    def _failure_result(self, reason: str) -> Decision:
        outcome = "rejected" if reason in {
            "wrong_scope", "wrong_task", "cancelled", "wrong_source", "unknown_intent",
        } else "review"
        return self._result(outcome, reason, "检查条件不满足，请核实任务或补充观察")

    def decide(self, observation: dict, devices: tuple[dict, ...]) -> Decision:
        obs = validate(observation, "observation")
        ctx, now = self.context(), self.clock()
        failure = self._check(obs, ctx, now)
        if failure:
            return self._failure_result(failure)
        if obs["intent"] == "describe":
            return self._result("report", "description", obs["detail"])
        if self._exception(ctx, now):
            return self._result("record", "active_exception", "当前检查有有效例外，记录观察")
        request = JudgmentRequest(obs["finding"], self.config.expected_finding, obs["detail"])
        try:
            result = self.backend.judge(request)
        except (OSError, ValueError):
            return self._result("review", "backend_error", "判断后端失败，请人工核实")
        if (not isinstance(result, Judgment) or result.outcome not in ("match", "mismatch", "review")
                or not isinstance(result.reason, str) or not result.reason.strip()
                or not isinstance(result.backend, str) or not result.backend.strip()):
            return self._result("review", "invalid_judgment", "判断后端返回不符合约定的结果")
        ctx, now = self.context(), self.clock()
        failure = self._check(obs, ctx, now)
        if failure:
            return self._failure_result(failure)
        if self._exception(ctx, now):
            return self._result("record", "active_exception", "判断期间新增有效例外，记录观察")
        if result.outcome == "match":
            return self._result("record", "match", "观察符合预期，已记录", backend=result.backend)
        if result.outcome == "review":
            return self._result("review", "backend_review", result.reason, backend=result.backend)
        if self.config.action is None:
            return self._result("notify", "mismatch", "观察与计划不符，请人员处理", backend=result.backend)
        device = next((d for d in devices if d["device_id"] == self.config.device_id), None)
        if device is None:
            return self._result("rejected", "unsupported_device", "指定设备不可用", backend=result.backend)
        authorization = self.authorize(obs, device, self.config.action)
        if not authorization.allowed:
            outcome = "confirm" if authorization.reason == "authorization_required" else "rejected"
            return self._result(outcome, authorization.reason, "动作尚未获准，请核实或确认",
                                backend=result.backend)
        return self._result("execute", "authorized", "已获准请求动作，等待执行反馈",
                            action=self.config.action, backend=result.backend)

    def authorize(self, observation: dict, device: dict, action: str) -> Authorization:
        """Recheck current scope, evidence and approval. Expiry bounds latest start."""
        obs = validate(observation, "observation")
        ctx, now = self.context(), self.clock()
        failure = self._check(obs, ctx, now)
        if failure:
            return Authorization(False, failure)
        if obs["intent"] != "report_marker":
            return Authorization(False, "unsupported_intent")
        if self._exception(ctx, now):
            return Authorization(False, "active_exception")
        cfg = self.config
        if (action != cfg.action or device["device_id"] != cfg.device_id
                or action not in device["capabilities"]):
            return Authorization(False, "unsupported_device")
        grants = [g for g in ctx.grants if (
            g.task_id, g.scene_id, g.check_id, g.revision, g.device_id, g.action, g.observed_at_ms
        ) == (ctx.task_id, cfg.scene_id, cfg.check_id, cfg.revision, cfg.device_id,
              cfg.action, obs["observed_at_ms"]) and g.expires_at_ms > now]
        if not grants:
            return Authorization(False, "authorization_required")
        expiry = min(max(g.expires_at_ms for g in grants), obs["observed_at_ms"] + cfg.max_age_ms)
        return Authorization(True, "authorized", expiry)

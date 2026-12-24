from dataclasses import asdict, replace
import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest

from spiderman.app.controller import Controller
from spiderman.decision.rules import (
    ActionGrant, CheckConfig, DecisionContext, Judgment, ReportPolicy, RulePolicy,
)
from spiderman.mocks.device import MockDevice
from spiderman.protocol import message


def observation(**changes):
    return message("observation", **{
        "task_id": "check-1", "source": "camera-1", "observed_at_ms": 1000,
        "intent": "report_marker", "finding": "present", "detail": "人工标注样例",
        **changes,
    })


class DecisionFixture:
    def setUp(self):
        self.now = 1100
        self.config = CheckConfig("workspace", "desk-check", "r1", "camera-1", "absent")
        self.context = DecisionContext("check-1", "workspace", "desk-check", "r1")
        self.device = MockDevice("desk-1", ["indicator.on"], clock=lambda: self.now)
        self.devices = (self.device.describe(),)

    def policy(self, **kwargs):
        return RulePolicy(self.config, lambda: self.context, clock=lambda: self.now, **kwargs)

    def enable_action(self):
        self.config = replace(self.config, action="indicator.on", device_id="desk-1")
        self.grant = ActionGrant("check-1", "workspace", "desk-check", "r1",
                                 "desk-1", "indicator.on", 1000, 1500)
        self.context = replace(self.context, grants=(self.grant,))


class DecisionTests(DecisionFixture, unittest.TestCase):
    def test_report_policy_distinguishes_intents_and_findings_without_commands(self):
        policy = ReportPolicy()
        for changes, expected in [({}, "notify"), ({"finding": "absent"}, "record"),
                                  ({"finding": "uncertain"}, "review"),
                                  ({"finding": "error"}, "review"),
                                  ({"intent": "unknown"}, "rejected"),
                                  ({"intent": "describe"}, "report")]:
            with self.subTest(changes=changes):
                result = policy.decide(observation(**changes), self.devices)
                self.assertEqual(result.outcome, expected)
                self.assertIsNone(result.action)

    def test_same_observation_changes_with_expected_state_and_exception(self):
        result = self.policy().decide(observation(), self.devices)
        self.assertEqual((result.outcome, result.reason), ("notify", "mismatch"))
        self.config = replace(self.config, expected_finding="present")
        self.assertEqual(self.policy().decide(observation(), self.devices).outcome, "record")
        self.config = replace(self.config, expected_finding="absent")
        self.context = replace(self.context, exception_until_ms=1200)
        self.assertEqual(self.policy().decide(observation(), self.devices).reason, "active_exception")
        self.now = 1200
        self.assertEqual(self.policy().decide(observation(), self.devices).outcome, "notify")

    def test_scope_task_revision_source_and_cancel_are_checked(self):
        for field, value in [("scene_id", "other"), ("check_id", "other"),
                             ("revision", "r2"), ("task_id", "other"), ("cancelled", True)]:
            with self.subTest(field=field):
                self.context = replace(DecisionContext("check-1", "workspace", "desk-check", "r1"),
                                       **{field: value})
                self.assertEqual(self.policy().decide(observation(), self.devices).outcome, "rejected")
        self.context = DecisionContext("check-1", "workspace", "desk-check", "r1")
        self.assertEqual(self.policy().decide(observation(source="other"), self.devices).reason,
                         "wrong_source")

    def test_uncertain_error_stale_and_future_evidence_require_review(self):
        for changes, reason in [({"finding": "uncertain"}, "uncertain"),
                                ({"finding": "error"}, "observation_error"),
                                ({"observed_at_ms": 1101}, "future_evidence"),
                                ({"observed_at_ms": 0}, "stale_evidence")]:
            with self.subTest(reason=reason):
                self.config = replace(self.config, max_age_ms=1000)
                result = self.policy().decide(observation(**changes), self.devices)
                self.assertEqual((result.outcome, result.reason, result.action), ("review", reason, None))
        self.now = 2000
        self.assertEqual(self.policy().decide(observation(), self.devices).reason, "stale_evidence")

    def test_control_requires_a_grant_for_exact_scope_device_action_and_evidence(self):
        self.enable_action()
        self.assertEqual(self.policy().decide(observation(), self.devices).outcome, "execute")
        for field, value in [("scene_id", "other"), ("check_id", "other"),
                             ("revision", "old"), ("task_id", "other"),
                             ("device_id", "other"), ("action", "indicator.off"),
                             ("observed_at_ms", 999), ("expires_at_ms", self.now)]:
            with self.subTest(field=field):
                self.context = replace(self.context, grants=(replace(self.grant, **{field: value}),))
                result = self.policy().decide(observation(), self.devices)
                self.assertEqual((result.outcome, result.action), ("confirm", None))

    def test_wrong_device_is_never_replaced_by_another_capable_device(self):
        self.enable_action()
        other = message("device", device_id="other", capabilities=["indicator.on"])
        result = self.policy().decide(observation(), (other,))
        self.assertEqual((result.outcome, result.reason, result.action),
                         ("rejected", "unsupported_device", None))

    def test_backend_is_replaceable_but_invalid_answers_and_failures_cannot_act(self):
        self.enable_action()
        class Backend:
            def judge(inner, request):
                return Judgment("review", "需要另一视角", "test-backend")
        result = self.policy(backend=Backend()).decide(observation(), self.devices)
        self.assertEqual((result.outcome, result.backend), ("review", "test-backend"))
        class Invalid:
            def judge(inner, request):
                return Judgment("execute", "直接执行", "invalid")
        self.assertEqual(self.policy(backend=Invalid()).decide(observation(), self.devices).reason,
                         "invalid_judgment")
        class Broken:
            def judge(inner, request):
                raise TimeoutError("not available")
        self.assertEqual(self.policy(backend=Broken()).decide(observation(), self.devices).reason,
                         "backend_error")

    def test_model_output_cannot_override_missing_authorization_or_uncertainty(self):
        self.enable_action()
        self.context = replace(self.context, grants=())
        class Backend:
            def judge(inner, request):
                return Judgment("mismatch", "请操作", "model-stub")
        result = self.policy(backend=Backend()).decide(observation(), self.devices)
        self.assertEqual((result.outcome, result.action), ("confirm", None))
        self.assertEqual(self.policy(backend=Backend()).decide(
            observation(finding="uncertain"), self.devices).reason, "uncertain")

    def test_context_is_rechecked_after_a_slow_judgment(self):
        for change, expected, reason in [("expiry", "review", "stale_evidence"),
                                         ("cancel", "rejected", "cancelled"),
                                         ("exception", "record", "active_exception")]:
            with self.subTest(change=change):
                self.setUp()
                class Backend:
                    def judge(inner, request):
                        if change == "expiry":
                            self.now = 6000
                        elif change == "cancel":
                            self.context = replace(self.context, cancelled=True)
                        else:
                            self.context = replace(self.context, exception_until_ms=2000)
                        return Judgment("match", "模型认为正常", "slow-backend")
                result = self.policy(backend=Backend()).decide(observation(), self.devices)
                self.assertEqual((result.outcome, result.reason), (expected, reason))

    def test_scene_switch_does_not_reuse_exception_or_grant(self):
        self.enable_action()
        old = self.policy()
        self.context = replace(self.context, scene_id="toolroom", exception_until_ms=1300)
        self.assertEqual(old.decide(observation(), self.devices).outcome, "rejected")
        self.config = replace(self.config, scene_id="toolroom", expected_finding="present")
        self.assertEqual(self.policy().decide(observation(), self.devices).reason, "active_exception")
        self.context = replace(self.context, exception_until_ms=None)
        self.assertEqual(self.policy().decide(observation(), self.devices).outcome, "record")
        self.config = replace(self.config, expected_finding="absent")
        self.assertEqual(self.policy().decide(observation(), self.devices).outcome, "confirm")

    def test_invalid_configuration_is_rejected(self):
        for changes in ({"expected_finding": "uncertain"}, {"max_age_ms": 0},
                        {"max_age_ms": True}, {"action": "indicator.on"},
                        {"action": "arbitrary", "device_id": "desk-1"}, {"source": ""}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.config, **changes)


class DispatchTests(DecisionFixture, unittest.TestCase):
    def start(self, policy, target=None):
        class Agent:
            def observe(inner, task):
                return observation()
        controller = Controller([self.device], clock=lambda: self.now)
        task = message("task", task_id="check-1", instruction="检查测试标记", image_ref="sample")
        return controller.start(task, Agent(), policy, target=target)

    def test_authorized_command_is_bound_to_target_and_expiry(self):
        self.enable_action()
        run = self.start(self.policy())
        self.assertEqual(run.state, "succeeded")
        self.assertEqual(run.command["device_id"], "desk-1")
        self.assertEqual(run.command["expires_at_ms"], 1500)
        self.assertTrue(self.device.indicator)
        self.assertEqual(run.decision.outcome, "execute")

    def test_revoke_cancel_exception_and_expiry_between_decision_and_dispatch(self):
        for change in ("revoke", "cancel", "exception", "expiry"):
            with self.subTest(change=change):
                self.setUp()
                self.enable_action()
                base = self.policy()
                class ChangedPolicy:
                    def decide(inner, obs, devices):
                        result = base.decide(obs, devices)
                        if change == "revoke":
                            self.context = replace(self.context, grants=())
                        elif change == "cancel":
                            self.context = replace(self.context, cancelled=True)
                        elif change == "exception":
                            self.context = replace(self.context, exception_until_ms=2000)
                        else:
                            self.now = 1500
                        return result
                    def authorize(inner, obs, device, action):
                        return base.authorize(obs, device, action)
                run = self.start(ChangedPolicy())
                self.assertEqual(run.state, "rejected")
                self.assertEqual(run.decision.report, run.report)
                self.assertIsNone(run.decision.action)
                self.assertFalse(self.device.commands)

    def test_explicit_conflicting_target_is_rejected(self):
        self.enable_action()
        run = self.start(self.policy(), target="other")
        self.assertIsNone(run.command)
        self.assertFalse(self.device.commands)

    def test_policy_target_wins_over_default_device_sorting(self):
        self.enable_action()
        earlier = MockDevice("aaa", ["indicator.on"], clock=lambda: self.now)
        class Agent:
            def observe(inner, task):
                return observation()
        controller = Controller([earlier, self.device], clock=lambda: self.now)
        task = message("task", task_id="check-1", instruction="检查标记", image_ref="sample")
        run = controller.start(task, Agent(), self.policy())
        self.assertEqual(run.command["device_id"], "desk-1")
        self.assertFalse(earlier.commands)

    def test_invalid_or_failed_guard_does_not_send_a_command(self):
        from spiderman.decision import Authorization
        self.enable_action()
        base = self.policy()
        for approval in (None, Authorization("yes", "bad", 2000),
                         Authorization(True, "", 2000), Authorization(True, "ok", True)):
            with self.subTest(approval=approval):
                self.setUp()
                self.enable_action()
                base = self.policy()
                class InvalidGuard:
                    def decide(inner, obs, devices):
                        return base.decide(obs, devices)
                    def authorize(inner, obs, device, action):
                        return approval
                run = self.start(InvalidGuard())
                self.assertEqual(run.state, "rejected")
                self.assertFalse(self.device.commands)
        class FailedGuard:
            def decide(inner, obs, devices):
                return base.decide(obs, devices)
            def authorize(inner, obs, device, action):
                raise TimeoutError("unavailable")
        self.assertEqual(self.start(FailedGuard()).state, "rejected")
        self.assertFalse(self.device.commands)

    def test_command_start_cannot_outlive_evidence(self):
        self.enable_action()
        self.context = replace(self.context, grants=(replace(self.grant, expires_at_ms=20000),))
        self.assertEqual(self.start(self.policy()).command["expires_at_ms"], 4100)
        self.config = replace(self.config, max_age_ms=1000)
        self.assertEqual(self.start(self.policy()).command["expires_at_ms"], 2000)


class ReplayTests(DecisionFixture, unittest.TestCase):
    def case(self):
        return {"version": "1", "now_ms": self.now, "config": asdict(self.config),
                "context": {**asdict(self.context), "grants": list(self.context.grants)},
                "observation": observation(), "devices": list(self.devices)}

    def test_replay_validates_input_and_keeps_run_separate_from_judgment(self):
        from spiderman.decision.replay import replay
        case = self.case()
        self.assertEqual(replay(case)["decision"]["outcome"], "notify")
        self.assertNotIn("simulation", replay(case))
        self.enable_action()
        case = self.case()
        case["context"]["grants"] = [asdict(self.grant)]
        before = copy.deepcopy(case)
        result = replay(case, simulate=True)
        self.assertEqual(result["simulation"]["state"], "succeeded")
        self.assertEqual(result["simulation"]["command"]["expires_at_ms"], 1500)
        self.assertEqual(case, before)

    def test_replay_rejects_malformed_context_grant_and_wire_messages(self):
        from spiderman.decision.replay import replay
        for key, value in [("version", "2"), ("now_ms", True), ("now_ms", -1),
                           ("context", {**self.case()["context"], "cancelled": "false"}),
                           ("context", {**self.case()["context"], "grants": [{"expires_at_ms": 9999}]}),
                           ("config", {**asdict(self.config), "extra": "bad"}),
                           ("observation", {**observation(), "action": "indicator.on"}),
                           ("devices", [*self.devices, *self.devices])]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                replay({**self.case(), key: value})

    def test_published_cases_and_cli_work_without_models_or_devices(self):
        from spiderman.decision.replay import replay
        root = Path(__file__).resolve().parents[1]
        cases = root / "examples" / "decision"
        expected = {"notify.json": "notify", "authorized.json": "execute", "exception.json": "record"}
        for name, outcome in expected.items():
            with self.subTest(name=name):
                data = json.loads((cases / name).read_text("utf-8"))
                self.assertEqual(replay(data)["decision"]["outcome"], outcome)
        process = subprocess.run([sys.executable, "-m", "spiderman", "decide",
                                  str(cases / "authorized.json"), "--simulate"],
                                 cwd=root, capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(json.loads(process.stdout)["simulation"]["state"], "succeeded")

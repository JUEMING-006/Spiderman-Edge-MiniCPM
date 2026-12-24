"""Exercise the camera, model, checklist and workflow without external services."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from spiderman.agent.minicpm import MiniCPM
from spiderman.app.lamp import LampInspector, workflow_evidence
from spiderman.app.workflow import SqliteWorkflowStore, Workflow
from spiderman.device_adapter.pineacam import PineaCAM
from spiderman.mocks.lamp_replay import replay_lamp


def fixture(name):
    return json.loads((Path("examples") / name).read_text(encoding="utf-8"))


class LampIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.scene = fixture("checklist/lamp.json")
        self.deployment = fixture("checklist/pineacam-replay.json")
        self.frame = fixture("pineacam/frame-v1.json")
        self.now = 1000
        self.camera = PineaCAM("simulated-pineacam", lambda _: json.dumps(self.frame).encode())
        self.transport = Mock(return_value={
            "model": "simulated-minicpm",
            "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"target": "desk-lamp", "state": "off"}),
            }}],
        })
        self.model = MiniCPM(model_id="simulated-minicpm", transport=self.transport)
        self.inspector = LampInspector(self.scene, self.deployment, self.camera,
                                       self.model, clock=lambda: self.now)

    def inspect(self):
        return self.inspector.inspect("fixture-inspection", "fixture-capture")

    def test_v1_sample_through_checklist_and_v01_consumer(self):
        report = self.inspect()
        result = report["result"]
        self.assertEqual(result["status"], "passed")
        self.assertFalse(result["execution_requested"])
        obs, evidence_id = workflow_evidence(report)
        self.assertEqual(obs["source"], self.frame["source_id"])
        self.assertEqual(obs["task_id"], self.frame["task_id"])
        self.assertEqual(obs["observed_at_ms"], self.frame["observed_at_ms"])
        self.assertEqual(obs["finding"], "absent")
        self.assertEqual(evidence_id, self.frame["evidence_id"])
        self.assertNotIn(self.frame["jpeg_base64"], json.dumps(report))

    def test_wrong_binding_or_workspace_scope_rejected_before_capture(self):
        with self.assertRaises(ValueError):
            LampInspector(self.scene, self.deployment, PineaCAM("other", Mock()), self.model)
        with self.assertRaises(ValueError):
            LampInspector(fixture("checklist/workspace.json"), self.deployment, self.camera, self.model)
        self.transport.assert_not_called()

    def test_missing_wrong_or_cached_frame_cannot_trigger_inference(self):
        original = self.frame
        for change in ({"observed_at_ms": 999}, {"observed_at_ms": 1001}, {"task_id": "old"},
                       {"source_id": "wrong"}, {"version": "2"}, {"jpeg_base64": ""}):
            with self.subTest(change=change):
                self.frame = original | change
                report = self.inspect()
                self.assertEqual(report["result"]["status"], "needs_review")
                with self.assertRaises(ValueError):
                    workflow_evidence(report)
        self.transport.assert_not_called()

    def test_capture_timeout_does_not_reuse_last_good_observation(self):
        self.assertEqual(self.inspect()["result"]["status"], "passed")
        self.inspector.camera = PineaCAM(self.camera.source_id, Mock(side_effect=TimeoutError()))
        report = self.inspector.inspect("new", "retry")
        self.assertEqual(report["failure"], "capture_failed")
        self.assertEqual(report["result"]["status"], "needs_review")
        self.transport.assert_called_once()

    def test_age_is_checked_again_after_inference(self):
        def slow_reply(request):
            self.now = 2000
            return self.transport.return_value
        self.transport.side_effect = slow_reply
        report = self.inspect()
        self.assertEqual(report["received_at_ms"], 1000)
        self.assertEqual(report["inference_finished_at_ms"], 2000)
        self.assertEqual(report["result"]["items"][0]["reason"], "stale_evidence")
        obs, _ = workflow_evidence(report)
        self.assertEqual(obs["observed_at_ms"], 1000)
        self.assertEqual(obs["finding"], "uncertain")

    def test_inference_timeout_or_denial_leaves_case_open(self):
        self.transport.side_effect = [TimeoutError(), PermissionError()]
        with SqliteWorkflowStore(":memory:") as store:
            flow = Workflow(store, clock=lambda: self.now)
            for detail in ("timeout", "access_denied"):
                case = flow.create(detail, self.inspector.config)
                report = self.inspector.inspect(detail, "fixture-capture")
                self.assertEqual(report["result"]["status"], "needs_review")
                obs, evidence = workflow_evidence(report)
                self.assertEqual(obs["detail"], detail)
                saved = flow.observe(case["case_id"], obs, evidence_id=evidence,
                                     scope=("desk-lamp", "lighting", "r1"))
                self.assertEqual(saved["state"], "needs_review")

    @patch("spiderman.agent.minicpm.HTTPSConnection")
    @patch("spiderman.device_adapter.pineacam.subprocess.run")
    def test_demo_runs_offline_and_persists_three_distinct_observations(self, ssh, https):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "cases.sqlite"
            result = replay_lamp(db)
            with SqliteWorkflowStore(db, readonly=True) as store:
                case = store.get(result["inspection_id"])
        ssh.assert_not_called()
        https.assert_not_called()
        self.assertEqual(result["mode"], "synthetic")
        self.assertEqual([s["state"] for s in result["steps"][1:]], [
            "awaiting_confirmation", "awaiting_confirmation", "handling",
            "awaiting_verification", "awaiting_verification", "resolved",
        ])
        checks = [step for step in result["steps"] if "lamp" in step]
        self.assertEqual([s["status"] for s in checks], ["needs_attention", "needs_review", "passed"])
        self.assertEqual(len({s["task_id"] for s in checks}), 3)
        self.assertEqual(len({s["evidence_id"] for s in checks}), 3)
        self.assertEqual([e["evidence_id"] for e in case["evidence"]], [s["evidence_id"] for s in checks])
        self.assertEqual(case["state"], "resolved")

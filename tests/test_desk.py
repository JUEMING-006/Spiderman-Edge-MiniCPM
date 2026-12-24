"""Local camera/model/workflow integration with synthetic evidence only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

from spiderman.agent.minicpm import MiniCPM
from spiderman.app.desk import Desk
from spiderman.device_adapter.pineacam import Frame


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.now, self.state = 1000, "on"
        self.host = dict(json.loads(Path("examples/pineacam/host.json").read_text("utf8")),
                         source_id="test-camera", deployment_id="test-desk", ssh_host="test-board")
        self.camera = Mock(source_id="test-camera")
        self.camera.capture.side_effect = lambda task: Frame(
            task, "test-camera", uuid4().hex, self.now, b"\xff\xd8\xffsynthetic\xff\xd9")
        self.transport = Mock(side_effect=lambda _: {
            "model": "synthetic", "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"target": "desk-lamp", "state": self.state})}}]})
        self.model = MiniCPM(model_id="synthetic", transport=self.transport)
        self.desk = self.reopen()

    def reopen(self):
        return Desk(self.host, self.camera, self.model, self.folder,
                    clock=lambda: self.now, mode="synthetic")

    def action(self, action):
        self.now += 10
        return self.desk.run(action)

    def test_photo_does_not_infer_or_advance_workflow_and_check_uses_another_photo(self):
        case = self.action("status")["case"]
        self.camera.capture.assert_not_called()
        photo = self.action("photo")
        self.assertEqual(photo["case"], case)
        self.assertTrue(photo["photo"].is_file())
        self.transport.assert_not_called()
        checked = self.action("inspect")
        self.assertEqual(checked["case"]["state"], "awaiting_confirmation")
        self.assertNotEqual(photo["photo"], checked["photo"])
        self.assertEqual(self.camera.capture.call_count, 2)
        self.transport.assert_called_once()

    def test_restart_handling_occlusion_and_new_evidence_then_export(self):
        result = self.action("inspect")
        cid = result["case"]["case_id"]
        self.desk = self.reopen()
        self.assertEqual(self.action("status")["case"]["case_id"], cid)
        with self.assertRaises(ValueError):
            self.action("new")
        self.assertEqual(self.action("confirm")["case"]["state"], "handling")
        with self.assertRaises(ValueError):
            self.action("verify")
        self.assertEqual(self.action("handled")["case"]["state"], "awaiting_verification")
        self.state = "occluded"
        self.assertEqual(self.action("verify")["case"]["state"], "awaiting_verification")
        self.state = "off"
        done = self.action("verify")["case"]
        self.assertEqual(done["state"], "resolved")
        self.assertEqual(len({x["observation"]["task_id"] for x in done["evidence"]}), 3)
        exported = self.action("export")
        text = exported["export"].read_text("utf8")
        self.assertIn("synthetic", text)
        self.assertIn("本机操作人登记处理完成", text)
        for evidence in done["evidence"]:
            self.assertIn(evidence["evidence_id"], text)
        self.assertEqual(self.action("new")["case"]["state"], "awaiting_observation")
        self.assertEqual(len(self.action("status")["cases"]), 2)

    def test_failure_or_cached_capture_never_reuses_previous_frame(self):
        self.action("inspect")
        self.action("confirm")
        self.action("handled")
        self.camera.capture.side_effect = OSError()
        failed = self.action("verify")
        self.assertEqual(failed["report"]["failure"], "capture_failed")
        self.assertEqual(failed["case"]["state"], "awaiting_verification")
        self.assertIsNone(failed["photo"])
        self.camera.capture.side_effect = lambda t: Frame(t, "test-camera", uuid4().hex, 999, b"jpeg")
        bad = self.action("verify")
        self.assertEqual(bad["report"]["failure"], "capture_failed")
        self.transport.assert_called_once()
        self.assertEqual(len(list((self.folder / "photos").glob("*.jpg"))), 1)

    def test_timeout_and_stale_after_inference_keep_review(self):
        self.transport.side_effect = TimeoutError()
        result = self.action("inspect")
        self.assertEqual(result["case"]["state"], "needs_review")
        self.assertEqual(result["report"]["result"]["items"][0]["reason"], "error")
        def slow(_):
            self.now += self.host["max_age_ms"]
            return {"model": "synthetic", "choices": [{"finish_reason": "stop", "message": {
                "content": '{"target":"desk-lamp","state":"off"}'}}]}
        self.transport.side_effect = slow
        result = self.action("inspect")
        self.assertEqual(result["case"]["state"], "needs_review")
        self.assertEqual(result["report"]["result"]["items"][0]["reason"], "stale_evidence")
        self.assertFalse(result["fresh"])

    def test_changed_source_binding_and_mode_never_adopt_prior_case(self):
        self.action("status")
        self.host["model_id"] = "other"
        with self.assertRaises(ValueError):
            self.reopen().run("status")

    def test_cancel_new_and_expired_confirmation(self):
        self.action("inspect")
        self.now += self.host["max_age_ms"]
        with self.assertRaises(ValueError):
            self.action("confirm")
        self.assertFalse(self.action("status")["fresh"])
        self.assertEqual(self.action("cancel")["case"]["state"], "cancelled")
        self.assertEqual(self.action("new")["case"]["state"], "awaiting_observation")

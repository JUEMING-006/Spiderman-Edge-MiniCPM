"""Offline single-lamp checks for a capture-only deployment."""
import json
from pathlib import Path
import unittest

from spiderman.app.checklist import evaluate


SAMPLES = Path(__file__).resolve().parents[1] / "examples" / "checklist"


def fixture(name):
    return json.loads((SAMPLES / f"{name}.json").read_text(encoding="utf-8"))


class LampReplayTests(unittest.TestCase):
    def setUp(self):
        self.scene = fixture("lamp")
        self.deployment = fixture("pineacam-replay")
        self.batch = fixture("lamp-on")
        self.observation = self.batch["observations"][0]

    def check_lamp(self, status, reason, *, now=1100):
        report = evaluate(self.scene, self.deployment, self.batch, now_ms=now)
        self.assertEqual(report["status"], status)
        self.assertFalse(report["execution_requested"])
        self.assertEqual(len(report["items"]), 1)
        self.assertEqual(report["items"][0]["reason"], reason)
        self.assertNotIn("action_option", report["items"][0])

    def test_lit_lamp_needs_attention(self):
        self.check_lamp("needs_attention", "mismatch")

    def test_unlit_lamp_passes_single_item(self):
        self.observation["observed_state"] = "off"
        self.check_lamp("passed", "match")

    def test_occlusion_requires_review(self):
        self.observation.pop("observed_state")
        self.observation["finding"] = "uncertain"
        self.check_lamp("needs_review", "uncertain")

    def test_evidence_expires_at_deadline(self):
        deadline = self.observation["observed_at_ms"] + self.scene["checks"][0]["max_age_ms"]
        self.check_lamp("needs_review", "stale_evidence", now=deadline)

    def test_unrelated_camera_cannot_pass(self):
        self.observation.update(source_id="other-camera", observed_state="off")
        self.check_lamp("needs_review", "wrong_source")

    def test_exception_expires_without_changing_the_observation(self):
        self.batch["exceptions"].append({
            "check_id": "lighting", "until_ms": 1200,
            "reason": "Documented evening use", "actor": "sample-owner",
        })
        self.check_lamp("passed", "active_exception")
        self.check_lamp("needs_attention", "mismatch", now=1200)

    def test_lamp_alone_cannot_clear_the_whole_workspace(self):
        scene = fixture("workspace")
        self.batch.update(scene_id=scene["scene_id"], scene_revision=scene["revision"])
        self.observation["observed_state"] = "off"
        report = evaluate(scene, self.deployment, self.batch, now_ms=1100)
        self.assertEqual(report["status"], "needs_review")
        self.assertCountEqual(report["pending_check_ids"], ["window", "equipment"])
        self.assertFalse(report["execution_requested"])

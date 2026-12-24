"""Only local, synthetic lamp records, including tests of the live mode tag."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from spiderman.agent.minicpm import LampResult
from spiderman.app.lamp import LampInspector
from spiderman.app.lamp_report import summarize
from spiderman.device_adapter.pineacam import Frame


def record(i, label="on", outcome="on", *, phase="sample", group=None, source="fixture-camera",
           mode="synthetic", stale=False):
    scene = json.loads(Path("examples/checklist/lamp.json").read_text(encoding="utf-8"))
    deployment = {"version": "1", "deployment_id": "fixture-place", "revision": "d1",
                  "sources": {"camera": source}, "device_roles": {}}
    start, task = 2000 * i, f"fixture-task-{i}"
    camera = Mock(source_id=source)
    camera.capture.return_value = Frame(task, source, f"fixture-image-{i}", start + 1, b"fixture")
    model = Mock()
    if outcome == "offline":
        camera.capture.side_effect = TimeoutError()
    elif outcome in ("on", "off"):
        model.observe.return_value = LampResult("known", outcome, "lamp_visible", "fixture-model", 50)
    else:
        finding = "error" if outcome == "timeout" else "uncertain"
        model.observe.return_value = LampResult(finding, None, outcome, "fixture-model", 50)
    clock = Mock(side_effect=[start, start + 2, start + 52, start + (1001 if stale else 53)])
    inspector = LampInspector(scene, deployment, camera, model, clock=clock)
    return dict(inspector.inspect(f"inspection-{i}", task), version="1", mode=mode, label=label,
                phase=phase, round_id=group)


class LampReportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def summarize_records(self, *records):
        for n, row in enumerate(records):
            (self.root / f"private-name-{n}.json").write_text(json.dumps(row), encoding="utf-8")
        return summarize(self.root)

    def test_modes_labels_and_latency_do_not_include_comparisons(self):
        summary = self.summarize_records(
            record(1), record(2, "off", "on"), record(3, "on", "off"),
            record(4, "occluded", "off"), record(5, "occluded", "occluded"),
            record(6, None, "off"), record(7, mode="live"),
            record(8, phase="before", group="unfinished"))
        samples = summary["synthetic"]["samples"]
        self.assertEqual(summary["live"]["samples"]["attempts"], 1)
        self.assertEqual(samples["attempts"], 6)
        self.assertEqual(samples["unlabeled"], 1)
        self.assertEqual(samples["by_label"]["on"], {"attempts": 2, "with_evidence": 2, "correct": 1})
        self.assertEqual(samples["by_label"]["occluded"]["correct"], 1)
        self.assertEqual(samples["needs_review"], 1)
        for key in ("false_alerts", "missed_alerts", "occluded_passes"):
            self.assertEqual(samples[key], 1)
        self.assertEqual(samples["model_ms"], {"count": 6, "min": 50, "max": 50})
        self.assertEqual(samples["total_ms"]["max"], 53)
        self.assertNotIn("fixture", json.dumps(summary))

    def test_failure_and_old_evidence_are_not_correct_occlusions_or_safe_shutdowns(self):
        data = self.summarize_records(
            record(1, "occluded", "timeout"), record(2, "occluded", "offline"),
            record(3, "off", "off", stale=True), record(4, "on", "timeout", stale=True))
        samples = data["synthetic"]["samples"]
        self.assertEqual(samples["with_evidence"], 3)
        self.assertEqual(samples["model_ms"]["count"], 3)
        self.assertEqual(samples["model_errors"], {"timeout": 2})
        self.assertEqual(samples["outcomes"], {"capture_failed": 1, "timeout": 1, "stale_evidence": 2})
        self.assertEqual(samples["needs_review"], 4)
        self.assertFalse(any(s["correct"] for s in samples["by_label"].values()))

    def test_only_same_source_ordered_unambiguous_pairs_match(self):
        rows = [
            record(1, phase="before", group="right"),
            record(2, "off", "off", phase="after", group="right"),
            record(3, phase="before", group="wrong-source"),
            record(4, "off", "off", phase="after", group="wrong-source", source="other"),
            record(5, "off", "off", phase="after", group="wrong-time"),
            record(6, phase="before", group="wrong-time"),
            record(7, phase="before", group="incomplete"),
            record(8, phase="before", group="ambiguous"),
            record(9, "off", "off", phase="after", group="ambiguous"),
            record(10, "off", "off", phase="after", group="ambiguous"),
        ]
        result = self.summarize_records(*rows)["synthetic"]["comparisons"]
        self.assertEqual((result["rounds"], result["matched"]), (5, 1))
        self.assertEqual(result["records"]["attempts"], 10)

    def test_conflicting_identifiers_exclude_both_copies(self):
        same_image = record(2)
        same_image["result"]["items"][0]["observation"].update(
            evidence_id="fixture-image-1", evidence_ref="frame/fixture-image-1")
        same_task = record(4)
        same_task["task_id"] = same_task["result"]["items"][0]["observation"]["task_id"] = "fixture-task-3"
        result = self.summarize_records(record(1), same_image, record(3), same_task, record(5))
        self.assertEqual(result["duplicates"], 4)
        self.assertEqual(result["synthetic"]["samples"]["attempts"], 1)

    def test_dropping_duplicate_after_attempts_does_not_make_a_round_match(self):
        duplicate = record(3, "off", "off", phase="after", group="x")
        result = self.summarize_records(
            record(1, phase="before", group="x"), record(2, "off", "off", phase="after", group="x"),
            duplicate, duplicate)
        self.assertEqual(result["duplicates"], 2)
        self.assertEqual(result["synthetic"]["comparisons"]["matched"], 0)

    def test_malformed_or_inconsistent_records_are_counted_without_data_disclosure(self):
        (self.root / "bad.json").write_text("private contents", encoding="utf-8")
        (self.root / "duplicate.json").write_text('{"x":1,"x":2}', encoding="utf-8")
        inconsistent = record(2)
        inconsistent["result"]["status"] = "passed"
        future = record(3)
        future["received_at_ms"] = 99999
        result = self.summarize_records(
            record(1, mode="live", source="simulated-pineacam"), inconsistent, future,
            record(4, phase="after"), record(5, "unknown"), {}, [])
        self.assertEqual(result["files"], 9)
        self.assertEqual(result["invalid"], 9)
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["live"]["samples"]["attempts"], 0)
        self.assertIsNone(result["synthetic"]["samples"]["model_ms"]["min"])

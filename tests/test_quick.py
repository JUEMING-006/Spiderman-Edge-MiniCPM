import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from spiderman.app.quick import QuickCheck, summary


class QuickCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.quick = QuickCheck(self.folder)
        self.files = Path("examples/checklist")

    def test_sample_is_labelled_and_never_saved(self):
        report = self.quick.sample()
        self.assertIn("示例", summary(report))
        self.assertEqual(report["result"]["pending_check_ids"], ["lighting", "window"])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_import_evaluates_at_current_time_and_preserves_capture_time(self):
        report = self.quick.load(self.files / "normal.json", now_ms=2000)
        result = report["result"]
        self.assertEqual(result["status"], "needs_review")
        self.assertIn("过期", summary(report))
        self.assertEqual(result["items"][0]["observation"]["observed_at_ms"], 1000)
        self.assertEqual(json.loads(next(self.folder.glob("*.json")).read_text("utf-8")), report)

    def test_import_cannot_change_deployment_or_fall_back_to_sample(self):
        path = self.folder / "wrong.json"
        batch = json.loads((self.files / "normal.json").read_text("utf-8"))
        batch["deployment_id"] = "unbound"
        path.write_text(json.dumps(batch), "utf-8")
        with self.assertRaises(ValueError):
            self.quick.load(path, now_ms=1100)
        self.assertEqual(list(self.folder.iterdir()), [path])

    def test_import_rejects_wrong_source_and_missing_observations_as_proof(self):
        path = self.folder / "observations.json"
        batch = json.loads((self.files / "normal.json").read_text("utf-8"))
        batch["observations"].pop()
        batch["observations"][0]["evidence_id"] = "another-capture"
        batch["observations"][0]["source_id"] = "someone-else"
        path.write_text(json.dumps(batch), "utf-8")
        result = self.quick.load(path, now_ms=1100)["result"]
        self.assertEqual(result["pending_check_ids"], ["lighting", "equipment"])
        self.assertFalse(result["execution_requested"])

    def test_self_report_does_not_claim_camera_proof_or_fill_blanks(self):
        report = self.quick.submit({"lighting": "on", "window": "uncertain"}, now_ms=5000)
        self.assertIn("自报", summary(report))
        result = report["result"]
        self.assertEqual(result["status"], "needs_attention")
        self.assertEqual([i["status"] for i in result["items"]], ["abnormal", "review", "review"])
        obs = result["items"][0]["observation"]
        self.assertEqual(obs["source_id"], "self-report")
        self.assertEqual(obs["observed_at_ms"], 5000)
        self.assertFalse(result["execution_requested"])

    def test_saves_independent_snapshots_even_with_same_timestamp(self):
        for _ in range(2):
            report = self.quick.submit({"lighting": "off", "window": "closed", "equipment": "off"},
                                       now_ms=6000)
            self.assertEqual(report["result"]["status"], "passed")
        files = list(self.folder.glob("*.json"))
        self.assertEqual(len(files), 2)
        ids = {json.loads(p.read_text("utf-8"))["result"]["inspection_id"] for p in files}
        self.assertEqual(len(ids), 2)

    def test_invalid_self_report_not_saved(self):
        for states in ({"window": "off"}, {"other": "on"}, {}):
            with self.assertRaises(ValueError):
                self.quick.submit(states, now_ms=5000)
        self.assertFalse(list(self.folder.iterdir()))

    def test_noninteractive_cli_saves_without_opening_a_window(self):
        run = subprocess.run(
            [sys.executable, "-m", "spiderman", "quick", "--input", str(self.files / "normal.json"),
             "--output-dir", str(self.folder)], capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("过期", run.stdout)
        self.assertEqual(len(list(self.folder.glob("*.json"))), 1)

    def test_import_cannot_insert_report_lines_or_hide_later_items(self):
        path = self.folder / "batch.json"
        batch = json.loads((self.files / "normal.json").read_text("utf-8"))
        batch["observations"][0]["observed_state"] = "on\n必查项通过" + "!" * 200
        path.write_text(json.dumps(batch), "utf-8")
        report = self.quick.load(path, now_ms=1100)
        self.assertEqual(report["result"]["status"], "needs_attention")
        self.assertNotIn("必查项通过", summary(report))
        self.assertEqual(len(summary(report).splitlines()), 5)

    def test_window_sample_submit_and_reset(self):
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("Tk not installed")
        from spiderman.app.quick_window import build_window
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("No desktop")
        root.withdraw()
        self.addCleanup(root.destroy)
        build_window(root, self.quick)

        def descendants(parent):
            for child in parent.winfo_children():
                yield child
                yield from descendants(child)

        widgets = list(descendants(root))
        buttons = {w.cget("text"): w for w in widgets if w.winfo_class() in ("Button", "TButton")}
        radios = [w for w in widgets if isinstance(w, tk.Radiobutton)]
        self.assertEqual(len(radios), 9)
        for radio in radios:
            if radio.cget("value") in ("closed", "off"):
                radio.invoke()
        buttons["提交当前自报"].invoke()
        saved = json.loads(next(self.folder.glob("*.json")).read_text("utf-8"))
        self.assertEqual(saved["result"]["status"], "passed")
        self.assertTrue(all(not root.getvar(r.cget("variable")) for r in radios))
        buttons["查看示例"].invoke()
        self.assertEqual(len(list(self.folder.glob("*.json"))), 1)

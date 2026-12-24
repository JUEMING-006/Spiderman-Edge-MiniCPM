from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from spiderman.__main__ import main
from spiderman.app.acceptance import acceptance_report
from spiderman.mocks.feishu_replay import replay_message
from spiderman.mocks.lamp_faults import exercise_faults


class AcceptanceTests(unittest.TestCase):
    def test_default_trials_use_temporary_data_and_never_claim_field_success(self):
        with patch("spiderman.app.acceptance.summarize") as field:
            report, passed = acceptance_report()
        field.assert_not_called()
        self.assertTrue(passed)
        self.assertIn("未提供现场检查记录", report)
        self.assertIn("未提供现场工作流数据库", report)
        self.assertIn("SQLite 中完整的复核记录 | 3 / 3", report)
        self.assertEqual(report.count("| 通过 |"), 5)

    def test_selected_local_data_is_read_only_and_anonymous(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = root / "private.sqlite"
        replay_message(db, "检查", case_id="private-case", at_ms=1000, lamp="on")
        (root / "private-name.json").write_text("{}", encoding="utf-8")
        before = db.read_bytes()
        report, passed = acceptance_report(reports=root, database=db)
        self.assertEqual(db.read_bytes(), before)
        self.assertTrue(passed)
        self.assertIn("无效文件 1 份", report)
        self.assertIn("现场待办 0 条", report)
        self.assertIn("模拟待办 1 条", report)
        self.assertIn("均获平台接受 0 轮", report)
        self.assertIn("均已登记手机实收 0 轮", report)
        self.assertNotIn("private", report)

    def test_failed_fault_fails_cli_even_if_aggregate_flag_is_wrong(self):
        faults = exercise_faults()
        faults["cases"]["duplicate_callback"]["passed"] = False
        with (patch("spiderman.app.acceptance.exercise_faults", return_value=faults),
              patch("sys.argv", ["spiderman", "acceptance"]), redirect_stdout(StringIO()) as output):
            self.assertEqual(main(), 1)
        self.assertIn("离线回归未通过", output.getvalue())
        self.assertIn("重开数据库后不重复执行 | 未通过", output.getvalue())

    def test_cli_creates_report_and_preserves_prior_copy(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "notes" / "report.md"
        with (patch("sys.argv", ["spiderman", "acceptance", "--output", str(path)]),
              patch("spiderman.app.acceptance.acceptance_report", return_value=("合成回放", True))):
            self.assertEqual(main(), 0)
            self.assertEqual(path.read_text("utf-8"), "合成回放")
            path.write_text("原始记录", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                main()
            self.assertEqual(path.read_text("utf-8"), "原始记录")

"""Offline wake gate and fixed local-fact queries for the XiaoXun assistant."""
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace
import unittest

from board.edge.wake_assistant import (
    AssistantEventLedger,
    AssistantFacts,
    LocalAssistant,
    WakeConfig,
    WakeGate,
    parse_intent,
)
from board.edge.service import Monitor


NOW = 1_700_000_000_000


def facts(**changes):
    value = AssistantFacts(
        now_ms=NOW,
        status_text="未设防 · 相机关闭",
        people_available=True,
        people_count=1,
        hazards_available=True,
        active_hazards=(),
        archive_available=True,
        events_available=True,
        records=(
            {
                "kind": "fire", "state": "transient",
                "display_state": "疑似火焰 · 短暂候选，未确认",
                "first_observed_ms": NOW - 120_000,
            },
            {
                "kind": "smoke", "state": "confirmed",
                "display_state": "疑似烟雾 · 待核实",
                "first_observed_ms": NOW - 1_000_000,
            },
        ),
        events=(
            {"kind": "person", "state": "closed",
             "observed_ms": NOW - 60_000},
            {"kind": "more", "state": "closed",
             "observed_ms": NOW - 600_001},
        ),
        inspection={
            "observed_ms": NOW - 30_000,
            "candidate": "疑似屏幕内容",
            "brightness": 203,
            "latency_ms": 1030,
        },
    )
    value.__dict__.update(changes)
    return value


class WakeGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = WakeGate(WakeConfig(
            threshold=0.75, consecutive_hits=3, max_gap_ms=300,
            utterance_timeout_ms=6000, cooldown_ms=2000,
        ))

    def test_requires_consecutive_probability_and_rejects_single_spike(self):
        self.assertFalse(self.gate.observe(0.74, 0, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 100, enabled=True))
        self.assertFalse(self.gate.observe(0.10, 200, enabled=True))
        self.assertFalse(self.gate.observe(0.95, 300, enabled=True))
        self.assertFalse(self.gate.observe(0.95, 500, enabled=True))
        triggered = self.gate.observe(0.95, 700, enabled=True)
        self.assertTrue(triggered)
        self.assertEqual(self.gate.state, "listening")
        self.assertTrue(self.gate.wake_id)

    def test_gap_resets_hits_and_finished_wake_has_cooldown(self):
        for at in (0, 100):
            self.assertFalse(self.gate.observe(0.9, at, enabled=True))
        self.assertFalse(self.gate.observe(0.9, 500, enabled=True))
        self.assertFalse(self.gate.observe(0.9, 600, enabled=True))
        self.assertTrue(self.gate.observe(0.9, 700, enabled=True))
        self.assertTrue(self.gate.finish(1000))
        self.assertEqual(self.gate.state, "idle")
        self.assertFalse(self.gate.observe(0.99, 1500, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 1600, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 1700, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 2900, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 3000, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 3100, enabled=True))
        self.assertTrue(self.gate.observe(0.99, 3200, enabled=True))

    def test_privacy_or_resource_conflict_clears_pending_and_listening(self):
        self.gate.observe(0.9, 0, enabled=True)
        self.gate.observe(0.9, 100, enabled=True)
        self.assertFalse(self.gate.observe(0.99, 200, enabled=False))
        self.assertEqual(self.gate.state, "idle")
        self.assertFalse(self.gate.observe(0.99, 300, enabled=True))
        self.assertFalse(self.gate.observe(0.99, 400, enabled=True))
        self.assertTrue(self.gate.observe(0.99, 500, enabled=True))
        self.assertFalse(self.gate.observe(0.0, 600, enabled=False))
        self.assertEqual(self.gate.state, "idle")
        self.assertEqual(self.gate.last_code, "disabled")

    def test_utterance_timeout_is_bounded(self):
        for at in (0, 100, 200):
            self.gate.observe(0.9, at, enabled=True)
        self.assertEqual(self.gate.state, "listening")
        self.assertTrue(self.gate.tick(6200))
        self.assertEqual(self.gate.state, "idle")
        self.assertEqual(self.gate.last_code, "timeout")
        self.assertFalse(self.gate.finish(6300))

    def test_clock_regression_fails_closed_and_clears_listening(self):
        for at in (0, 100, 200):
            self.gate.observe(0.9, at, enabled=True)
        self.assertEqual(self.gate.state, "listening")
        self.assertFalse(self.gate.observe(0.99, 199, enabled=True))
        self.assertEqual(self.gate.state, "idle")
        self.assertEqual(self.gate.last_code, "clock_regressed")
        self.assertIsNone(self.gate.wake_id)


class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.assistant = LocalAssistant(recent_window_ms=600_000)

    def test_parses_only_fixed_queries_from_natural_examples(self):
        examples = {
            "小巡，刚刚有发生什么吗？": "recent_anomaly",
            "小巡，刚才有啥动静": "recent_anomaly",
            "小巡 今天有什么异常情况吗": "unsupported_day",
            "小巡，刚刚有人来吗？": "people_recent",
            "刚才有人来过吗": "people_recent",
            "现在有人吗": "current_people",
            "现在什么状态": "current_status",
            "最近有火焰吗": "hazard_status",
            "刚才智能分析结果是什么": "latest_inspection",
            "不用了，谢谢": "dismiss",
            "帮我打开摄像头": "unknown",
        }
        for text, expected in examples.items():
            with self.subTest(text=text):
                self.assertEqual(parse_intent(text).name, expected)

    def test_recent_anomaly_reads_only_bounded_local_records(self):
        value = facts()
        before = deepcopy(asdict(value))
        answer = self.assistant.answer("小巡，刚刚有发生什么吗？", value)
        self.assertIn("最近 10 分钟", answer)
        self.assertIn("2 条", answer)
        self.assertIn("人员变化", answer)
        self.assertNotIn("疑似烟雾", answer)
        self.assertNotIn("确认发生", answer)
        self.assertEqual(asdict(value), before)

    def test_today_is_not_silently_reduced_to_ten_minutes(self):
        answer = self.assistant.answer(
            "小巡 今天有什么异常情况吗", facts())
        self.assertIn("只能查询最近 10 分钟", answer)
        self.assertIn("不能可靠回答“今天”", answer)
        self.assertNotIn("没有新增异常", answer)

    def test_people_answer_never_claims_operator_identity(self):
        answer = self.assistant.answer("小巡，刚刚有人来吗？", facts())
        self.assertIn("当前画面检测到 1 人", answer)
        self.assertIn("身份未确认", answer)
        self.assertIn("本次启动后的本地事件", answer)
        self.assertIn("1 条人员变化记录", answer)
        self.assertNotIn("您在我面前", answer)
        self.assertNotIn("就是您", answer)

        unavailable = self.assistant.answer(
            "现在有人吗", facts(people_available=False, people_count=None))
        self.assertIn("人员检测不可用", unavailable)
        self.assertIn("身份未确认", unavailable)

    def test_hazard_inspection_and_status_use_sanitized_fixed_forms(self):
        hazard = self.assistant.answer(
            "最近有火焰吗",
            facts(active_hazards=("fire",), hazards_available=True),
        )
        self.assertIn("当前检测到疑似火焰候选", hazard)
        self.assertIn("仍需人工核实", hazard)

        inspection = self.assistant.answer(
            "刚才智能分析结果是什么", facts())
        self.assertIn("最近一次巡检", inspection)
        self.assertIn("疑似屏幕内容", inspection)
        self.assertIn("不会自动解除预警", inspection)
        self.assertNotIn("现场已确认", inspection)

        status = self.assistant.answer(
            "状态", facts(status_text="未设防\x00\n相机关闭"))
        self.assertIn("未设防 相机关闭", status)
        self.assertNotIn("\x00", status)

        unknown = self.assistant.answer(
            "最近有火焰吗",
            facts(active_hazards=("fire",), hazards_available=False),
        )
        self.assertIn("此前仍有未解除的疑似火焰候选", unknown)
        self.assertIn("当前检测源不可用", unknown)
        self.assertNotIn("没有风险", unknown)

    def test_missing_sources_are_distinct_from_no_events_and_unknown_has_no_action(self):
        unavailable = self.assistant.answer(
            "最近有什么异常",
            facts(archive_available=False, records=(), events_available=False, events=()))
        self.assertIn("本地留证和事件记录暂不可用", unavailable)
        self.assertNotIn("没有异常", unavailable)

        empty = self.assistant.answer(
            "最近有什么异常", facts(records=(), events=()))
        self.assertIn("没有新增异常", empty)

        unknown = self.assistant.answer("帮我打开摄像头", facts())
        self.assertIn("不会自动拍照、上传或改变权限", unknown)

    def test_bounded_event_ledger_records_only_real_watch_event_kinds(self):
        ledger = AssistantEventLedger(max_events=2)
        self.assertEqual(ledger.record(
            ("person", "cover", "unknown", "up"), NOW - 1000), 3)
        self.assertEqual(ledger.record(("less",), NOW), 1)
        rows = ledger.snapshot()
        self.assertEqual([row["kind"] for row in rows], ["up", "less"])
        rows[0]["kind"] = "mutated"
        self.assertEqual(ledger.snapshot()[0]["kind"], "up")
        ledger.clear()
        self.assertEqual(ledger.snapshot(), [])

    def test_same_fire_candidate_is_not_counted_twice_across_adapters(self):
        value = facts(
            records=({
                "kind": "fire", "first_observed_ms": NOW - 1_500,
                "display_state": "疑似火焰 · 观察中",
            },),
            events=({"kind": "fire", "observed_ms": NOW - 1_000},),
        )
        answer = self.assistant.answer("小巡，最近有什么异常", value)
        self.assertIn("1 条异常或变化记录", answer)
        self.assertNotIn("2 条", answer)

    def test_history_clear_removes_in_process_assistant_events(self):
        monitor = object.__new__(Monitor)
        monitor.assistant_events = AssistantEventLedger()
        monitor.assistant_events.record(("person",), NOW - 1000)
        monitor.archive = None
        sent = []
        monitor.send = sent.append
        monitor._clear_history()
        self.assertEqual(monitor.assistant_events.snapshot(), [])
        self.assertIn("已清空本次事件记录", sent[-1])

    def test_monitor_adapter_is_read_only_and_answers_through_normal_text_output(self):
        calls = []

        class Events:
            def snapshot(self):
                return [{"kind": "person", "observed_ms": NOW - 1000}]

            def active(self):
                raise AssertionError("historical active events are not current detector state")

        class Archive:
            available = True

            def list_records(self):
                calls.append(("records", "all"))
                return [{"kind": "fire", "state": "transient",
                         "display_state": "疑似火焰 · 观察中",
                         "first_observed_ms": NOW - 1000}]

        monitor = object.__new__(Monitor)
        sent = []
        monitor.local_assistant = LocalAssistant()
        monitor.archive = Archive()
        monitor.auto_events = Events()
        monitor.assistant_events = AssistantEventLedger()
        monitor.assistant_events.record(("person",), NOW - 1000)
        monitor.watch = SimpleNamespace(gates={})
        monitor.detectors = SimpleNamespace(people=object(), world=object())
        monitor.inspection = SimpleNamespace(last=SimpleNamespace(
            observed=NOW - 500, finding="静物轮廓可辨", light=120))
        monitor.count = 1
        monitor._assistant_people_available = True
        monitor._assistant_hazards_available = True
        monitor._assistant_detection_wall_ms = NOW
        monitor.fault = False
        monitor.access = None
        monitor.wall_clock = lambda: NOW
        monitor.status = lambda: "未设防 · 相机关闭"
        monitor.send = sent.append

        self.assertTrue(Monitor.is_builtin_command("小巡，刚刚有发生什么吗？"))
        self.assertEqual(monitor.assistant_facts().active_hazards, ())
        calls.clear()
        answer = monitor.answer_local_question("小巡，刚刚有人来吗？")
        self.assertEqual(sent, [answer])
        self.assertIn("当前画面检测到 1 人，身份未确认", answer)
        self.assertIn("1 条人员变化记录", answer)
        self.assertEqual(calls, [("records", "all")])

    def test_monitor_reports_event_source_failure_instead_of_no_records(self):
        class BrokenEvents:
            def snapshot(self):
                raise OSError("synthetic source failure")

        monitor = object.__new__(Monitor)
        monitor.local_assistant = LocalAssistant()
        monitor.archive = SimpleNamespace(available=False)
        monitor.assistant_events = BrokenEvents()
        monitor.watch = SimpleNamespace(gates={})
        monitor.detectors = SimpleNamespace(people=object(), world=object())
        monitor.inspection = None
        monitor.count = 0
        monitor.fault = False
        monitor.access = None
        monitor.wall_clock = lambda: NOW
        monitor.status = lambda: "未设防 · 相机关闭"
        monitor.send = lambda text: None

        facts_value = monitor.assistant_facts()
        self.assertFalse(facts_value.events_available)
        answer = monitor.local_assistant.answer(
            "小巡，刚刚有人来吗？", facts_value)
        self.assertIn("本地人员事件暂不可用", answer)
        self.assertNotIn("没有新增人员变化记录", answer)


if __name__ == "__main__":
    unittest.main()

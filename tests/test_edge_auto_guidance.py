"""Offline checks that model observations change the human next-step advice."""
import json
from types import SimpleNamespace
import unittest

from board.edge.auto_events import (
    AutoEvents,
    event_next_step,
    event_recapture_text,
    event_status_card,
    event_status_text,
    event_summary,
)
from tests.test_edge_auto_events import FakeClock, JPEG, JPEG2, frame_sample


class AutoGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(400000)
        self.events = AutoEvents("cam1", clock=self.clock.mono, wall_clock=self.clock.wall)

    def open_event(self):
        event, reason = self.events.open_event(
            "fire", frame_sample(self.clock, task="t-guidance", evidence="e-guidance"),
            people_clear=True)
        self.assertEqual(reason, "ok")
        return event

    @staticmethod
    def observation(candidate, evidence=(), uncertainty=""):
        return SimpleNamespace(candidate=candidate, evidence=tuple(evidence),
                               uncertainty=uncertainty, model="fixture", version="anomaly-v1")

    def record(self, event, candidate, evidence=(), uncertainty=""):
        notice = self.events.notice_analysis(event.id, self.clock.now, lambda: True)
        self.assertIsNotNone(notice)
        self.assertTrue(self.events.record_analysis(
            event.id, self.observation(candidate, evidence, uncertainty),
            attempt=notice.options["attempt"], now_ms=self.clock.now))

    def test_no_model_result_keeps_human_verification_and_pending(self):
        event = self.open_event()
        step = event_next_step(event)
        self.assertIn("模型尚无有效观察", step)
        self.assertIn("先人工核实现场", step)
        self.assertIn("不会自动解除预警", step)
        text = event_summary(event)
        self.assertIn("模型分析", text)
        self.assertIn("待核实", text)
        card = json.dumps(event_status_card(event, "123456"), ensure_ascii=False)
        self.assertIn("模型分析", card)
        self.assertIn("待核实", card)

    def test_four_valid_candidates_produce_distinct_actionable_guidance(self):
        cases = (
            ("疑似屏幕内容", ("可见显示器边框", "可见发光区域"), "",
             "优先核对屏幕周边及现场", "不能仅凭该观察取消提醒"),
            ("疑似现场火焰", ("可见发光区域",), "",
             "立即人工核实现场", "不要等待复拍或模型结果"),
            ("未见明确火焰", ("无可见发光区域",), "",
             "继续核对现场及周边", "不能证明风险已排除"),
            ("无法判断", (), "依据不足",
             "检查机位、光线或连接", "暂不依据该结果作判断"),
        )
        steps = set()
        for index, (candidate, evidence, uncertainty, first, second) in enumerate(cases):
            with self.subTest(candidate=candidate):
                self.clock.now = 500000 + index * 10000
                events = AutoEvents("cam1", clock=self.clock.mono, wall_clock=self.clock.wall)
                event, _ = events.open_event(
                    "fire", frame_sample(self.clock, task=f"t-{index}", evidence=f"e-{index}"),
                    people_clear=True)
                notice = events.notice_analysis(event.id, self.clock.now, lambda: True)
                self.assertTrue(events.record_analysis(
                    event.id, self.observation(candidate, evidence, uncertainty),
                    attempt=notice.options["attempt"], now_ms=self.clock.now))
                step = event_next_step(event)
                self.assertIn("下一步：", step)
                self.assertIn(first, step)
                self.assertIn(second, step)
                self.assertIn("不会自动解除预警", step)
                for unavailable in ("申请同源复拍", "等待同源复拍", "申请复查"):
                    self.assertNotIn(unavailable, step)
                steps.add(step)
                summary = event_summary(event)
                self.assertIn("模型分析", summary)
                self.assertIn("不会自动解除预警", summary)
                card = json.dumps(event_status_card(event, "123456"), ensure_ascii=False)
                self.assertIn("模型分析", card)
                self.assertEqual(event.state, "active")
                self.assertEqual(event.conclusion, "")
                self.assertNotIn("已安全", step)
                self.assertNotIn("已解除", step)
        self.assertEqual(len(steps), 4)

    def test_recapture_uses_latest_valid_observation_for_next_step(self):
        event = self.open_event()
        self.record(event, "疑似现场火焰", ("可见发光区域",))
        first_step = event_next_step(event)
        self.assertIn("立即人工核实现场", first_step)
        self.assertTrue(self.events.recover(event.id, self.clock.now))
        self.clock.now += 5000
        token, reason = self.events.request_recapture(event.id, self.clock.now)
        self.assertEqual(reason, "ok")
        self.clock.now += 200
        sample = frame_sample(self.clock, observed=self.clock.now - 100,
                              task="t-guidance-recap", evidence="e-guidance-recap", jpeg=JPEG2)
        ok, reason = self.events.complete_recapture(
            event.id, sample, people_clear=True, token=token)
        self.assertTrue(ok, reason)
        waiting_step = event_next_step(event)
        self.assertIn("尚无第二次有效模型观察", waiting_step)
        self.assertIn("先人工对照新图与现场", waiting_step)
        self.assertIn("不会自动解除预警", waiting_step)
        for unavailable in ("申请同源复拍", "等待同源复拍", "申请复查"):
            self.assertNotIn(unavailable, waiting_step)
        self.assertTrue(self.events.record_recapture_analysis(
            event.id, self.observation("未见明确火焰", ("无可见发光区域",)),
            now_ms=self.clock.now))
        second_step = event_next_step(event)
        self.assertIn("结合复拍新证据", second_step)
        self.assertIn("继续核对现场及周边", second_step)
        self.assertNotIn("立即人工核实现场", second_step)
        self.assertIn("不会自动解除预警", second_step)
        text = event_summary(event)
        self.assertIn("疑似现场火焰", text)
        status_text = event_status_text(event)
        self.assertIn("疑似现场火焰", status_text)
        self.assertIn("不会自动解除预警", status_text)
        self.assertIn("模型分析", json.dumps(event_status_card(event, "123456"), ensure_ascii=False))
        self.assertEqual(event.state, "recovered")
        self.assertEqual(event.conclusion, "")
        self.assertEqual(event.photo, JPEG)
        self.assertEqual(event.recapture_photo, JPEG2)

    def test_malformed_untrusted_analysis_mapping_fails_closed_without_crashing(self):
        event = self.open_event()
        event.analysis = {
            "candidate": ["not-a-candidate"],
            "evidence": None,
            "extra_uncertainty": {"unexpected": True},
        }
        step = event_next_step(event)
        self.assertIn("先人工核实现场", step)
        self.assertIn("暂不依据该结果作判断", step)
        self.assertIn("不会自动解除预警", step)
        for renderer in (event_summary, event_status_text):
            text = renderer(event)
            self.assertIn("无法判断", text)
            self.assertIn("不会自动解除预警", text)
        card = json.dumps(event_status_card(event, "123456"), ensure_ascii=False)
        self.assertIn("无法判断", card)
        self.assertNotIn("not-a-candidate", card)
        self.assertNotIn("unexpected", card)


if __name__ == "__main__":
    unittest.main()

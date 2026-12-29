"""Synthetic event bursts only. No hardware, model or outside endpoint."""
import unittest

from board.edge.studio_analysis import assessment, attention_label, observe, recent


class SignalTests(unittest.TestCase):
    def test_urgent_first_turn_requires_fresh_enabled_watch(self):
        snap = dict(online=True, privacy=False, fault=False, mode="armed", camera=True,
                    captured_monotonic=200, recent_signals=(("smoke", 100),))
        self.assertEqual(attention_label(snap, 201), "疑似烟雾")
        for change in (dict(privacy=True), dict(online=False), dict(fault=True),
                       dict(mode="unarmed"), dict(camera=False), dict(captured_monotonic=190),
                       dict(recent_signals=(("person", 199),)), dict(recent_signals=(("fire", 80),))):
            self.assertFalse(attention_label({**snap, **change}, 201))
        snap.update(recent_signals=(), hazards_available=True, active_hazards=("fire",),
                    detected_monotonic=199)
        self.assertEqual(attention_label(snap, 201), "疑似火焰")
        snap.update(detected_monotonic=190)
        self.assertFalse(attention_label(snap, 201))
        snap.update(recent_signals=(("cover", 200),), active_hazards=("secret",))
        self.assertEqual(attention_label(snap, 201), "镜头疑似遮挡")
        snap.update(recent_signals=(("smoke", 199), ("fire", 200), ("cover", 200)))
        self.assertEqual(attention_label(snap, 201), "疑似火焰和烟雾")

    def test_bursts_bound_memory_and_expire_by_observation_time(self):
        signals = ()
        kinds = ("fire", "smoke", "person", "cover", "up", "down", "more", "less")
        for i in range(5000):
            signals = observe(signals, kinds, i)
        self.assertEqual(16, len(signals))
        self.assertTrue(all(at >= 4998 for _, at in signals))
        self.assertEqual(signals, observe(signals, kinds, 4999))
        self.assertEqual(8, len(recent(signals, 5119)))
        self.assertEqual((), recent(signals, 5119.01))
        self.assertEqual((("cover", 1),), observe(signals, ("cover",), 1))

    def test_simultaneous_and_sequential_are_different(self):
        signals = observe((), ("fire", "smoke"), 10)
        self.assertIn("同时", assessment(signals))
        signals = observe(signals, ("fire",), 11)
        self.assertNotIn("同时", assessment(signals))
        self.assertNotIn("同时", assessment((), ("fire", "smoke")))
        self.assertIn("优先", assessment(signals))

    def test_person_light_and_cover_have_no_identity_or_alarm_conclusion(self):
        signals = observe((), ("up", "private text"), 0)
        self.assertIn("照明", assessment(signals))
        signals = observe(signals, ("person", "person"), 1)
        self.assertNotIn("多次", assessment(signals))
        self.assertIn("身份未知", assessment(signals))
        signals = observe(signals, ("less",), 2)
        self.assertIn("多次", assessment(signals))
        signals = observe(signals, ("cover",), 3)
        self.assertIn("人数待核实", assessment(signals))
        self.assertNotIn("private", str(signals))

    def test_corrupt_future_or_extra_signals_do_not_pass_the_voice_boundary(self):
        for values in ([("fire", 0)], (("fire", True),), (("smoke", float("nan")),),
                       (("fire", 11),), (("free-text", 0),), (("fire", 1),) * 17):
            with self.assertRaises(ValueError):
                recent(values, 10)

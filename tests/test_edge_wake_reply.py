"""Speech responses from synthetic snapshots. No microphone or network."""
from pathlib import Path
from types import SimpleNamespace
from importlib.util import find_spec
from unittest.mock import Mock
import threading
import time
import unittest
from zipfile import ZipFile

from board.edge.wake_assistant import AssistantFacts, VerifiedAssistant
from board.edge.speech_wake import MaixSpeechRuntime
from board.edge.wake_reply import ReplyPlayer, spoken_parts, BANK
from tools.generate_wake_audio import PHRASES

NOW = 1_800_000_000_000


class WakeReplyTests(unittest.TestCase):
    def test_spoken_segments_have_even_active_level_and_peak_headroom(self):
        from array import array
        import math
        with ZipFile(BANK) as bank:
            for name in PHRASES:
                x = array("h", bank.read(name))
                power = [sum(v*v for v in x[i:i+320])/320 for i in range(0, len(x)-319, 320)]
                active = [p for p in power if p >= max(power)*.01]
                level = 10 * math.log10(sum(active)/len(active)/32768**2)
                self.assertLessEqual(max(map(abs, x)), 28500, name)
                self.assertTrue(-17.6 <= level <= -15.4, (name, level))

    def test_empty_ring_is_not_the_end_of_physical_playback(self):
        events = []
        audio, stop = Mock(), Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = lambda t: events.append(("settle", t)) or False
        audio.drain.side_effect = lambda **kw: events.append("drain") or True
        audio.stop.side_effect = lambda: events.append("reset")
        self.assertTrue(ReplyPlayer(audio).play(("ack",), stop))
        self.assertEqual(events, ["drain", ("settle", .2), "reset"])
        pcm = b"".join(c.args[0] for c in audio.write.call_args_list)
        self.assertTrue(pcm.endswith(bytes(12288)))

    @unittest.skipUnless(find_spec("PIL"), "board display")
    def test_button_requires_live_grant_and_text_matches_local_summary(self):
        from board.edge.service import Monitor
        from board.edge.panel import Panel
        from contextlib import nullcontext
        runtime = MaixSpeechRuntime(Mock())
        grant = SimpleNamespace(enabled=True, error="")
        sent = []
        m = Monitor("fixture", nullcontext, Mock(), sent.append,
                    wake_access=grant, wake_runtime=runtime)
        self.addCleanup(m.close)
        m._wake_started = True
        runtime._state = "idle"
        panel = Panel.__new__(Panel)
        panel.draft = None
        self.assertEqual(panel.hit(m, 400, 240), "ask")
        grant.enabled = False
        panel.tap(m, "ask")
        self.assertFalse(runtime._wake_pending)
        grant.enabled = True
        panel.tap(m, "ask")
        self.assertTrue(runtime._wake_pending)
        runtime._state = "answering"
        self.assertTrue(m._schedule_wake_answer("最近有什么异常"))
        self.assertTrue(runtime._reply_event.wait(2))
        self.assertEqual(runtime._parts, ("none",))
        for _ in range(50):
            if sent:
                break
            time.sleep(.01)
        self.assertIn("没有新增异常", sent[0])

    def test_short_keyword_score_and_noise(self):
        runtime = MaixSpeechRuntime(Mock())
        runtime._on_kws([0.000001], 1)
        self.assertFalse(runtime._wake_pending)
        runtime._on_kws([0.143], 1)
        self.assertTrue(runtime._wake_pending)

    def test_old_listening_grant_does_not_authorize_audible_replies(self):
        from board.edge.wake_access import WakeAccess
        from tempfile import TemporaryDirectory
        import json
        with TemporaryDirectory() as root:
            grant = WakeAccess(Path(root), "fixture")
            grant.save(True)
            data = json.loads(grant.path.read_bytes())
            data["version"] = "edge-wake-1"
            grant.path.write_text(json.dumps(data), "utf8")
            current = WakeAccess(Path(root), "fixture")
            self.assertFalse(current.enabled)
            self.assertFalse(current.error)

    def test_bank_contains_only_reviewed_phrases(self):
        with ZipFile(BANK) as bank:
            self.assertEqual(sorted(bank.namelist()), sorted(PHRASES))
            for name in PHRASES:
                data = bank.read(name)
                self.assertTrue(6000 < len(data) <= 180000 and len(data) % 2 == 0, name)
                self.assertTrue(any(data))

    def test_same_event_deduplicated_and_counts_change(self):
        facts = AssistantFacts(NOW, records=({"kind":"fire", "first_observed_ms": NOW-2000},),
                               events=({"kind":"fire", "observed_ms": NOW-1500},))
        assistant = VerifiedAssistant()
        intent, text = assistant.resolve("最近有什么异常", facts)
        self.assertIn("1 条", text)
        self.assertEqual(spoken_parts(intent, facts), ("recent", "n1", "fire", "verify"))
        facts.events += ({"kind":"cover", "observed_ms": NOW},)
        self.assertEqual(spoken_parts(intent, facts), ("recent", "n2", "cover", "verify"))
        facts.events = ()
        facts.archive_available = facts.events_available = False
        self.assertEqual(spoken_parts(intent, facts), ("unavailable",))

    def test_never_speaks_transcript_or_model_prose(self):
        language = Mock()
        language.interpret.return_value = {"intent":"current_status", "speak":"secret"}
        facts = AssistantFacts(NOW, status_text="未设防 · 相机关闭")
        intent, _ = VerifiedAssistant(language=language).resolve("陌生问题", facts)
        self.assertEqual(spoken_parts(intent, facts), ("unknown",))
        language.interpret.assert_called_once()
        self.assertEqual(spoken_parts("current_status", facts), ("disarmed",))
        self.assertEqual(spoken_parts("current_people", facts), ("people_off",))
        self.assertEqual(spoken_parts("people_recent", facts), ("people_none",))
        self.assertEqual(spoken_parts("hazard_status", facts), ("hazard_off",))
        self.assertEqual(spoken_parts("unsupported_day", facts), ("day",))

    def test_stop_cancels_audio_and_missing_bank_falls_back(self):
        audio = Mock()
        stop = threading.Event()
        audio.write.side_effect = lambda _: stop.set()
        self.assertFalse(ReplyPlayer(audio).play(("ack",), stop))
        audio.stop.assert_called_once()
        audio.reset_mock()
        self.assertFalse(ReplyPlayer(audio, Path("missing.bank")).play(("ack",), threading.Event()))
        audio.write.assert_not_called()

    def test_touch_only_works_on_idle_listener(self):
        runtime = MaixSpeechRuntime(Mock())
        self.assertFalse(runtime.ask())
        runtime._state = "idle"
        self.assertTrue(runtime.ask())
        self.assertTrue(runtime._wake_pending)
        self.assertFalse(runtime.ask())

    def test_before_recording_and_after_recognition_with_no_self_trigger(self):
        order = []
        runtime = MaixSpeechRuntime(Mock(), reply=Mock())
        runtime._models_present = lambda: True
        runtime._open_kws = lambda: object()
        runtime._run_kws = lambda s: order.append("listen")
        runtime._release_decoders = lambda s: order.append("released") or True
        runtime._recognize = lambda: (order.append("record") or ("transcript", "状态"))
        def play(parts, stop):
            order.append(parts)
            if parts != ("ack",):
                stop.set()
            return True
        runtime.reply.play.side_effect = play
        runtime.start()
        try:
            end = time.monotonic() + 2
            while time.monotonic() < end:
                for kind, _ in runtime.drain():
                    if kind == "woke":
                        self.assertTrue(runtime.begin_utterance())
                    if kind == "transcript":
                        self.assertTrue(runtime.give_reply(("disarmed",)))
                if runtime._stop_event.wait(.01):
                    break
            self.assertEqual(order, ["listen", "released", ("ack",), "record", ("disarmed",)])
        finally:
            runtime.stop()
        self.assertFalse(runtime.give_reply(("disarmed",)))

"""Synthetic integration of automatic inspection in Monitor, Link and cards."""
import copy
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from board.edge.auto_policy import AutoPolicy
from board.edge.incident_archive import (
    IncidentArchive, record_markers, record_detail_text,
)
from board.edge.auto_events import event_summary
from board.edge.o5_tools import LiveStudioReader
from board.edge.permissions import Access, Policy
from board.edge.service import Commands, HistoryCard, Link, Menu, Monitor, private_control
from spiderman.agent.minicpm import AnomalyObservation
from spiderman.notifications.feishu_output import Receipt
from spiderman.notifications.feishu_scope import Scope
from tests.test_edge_remote import CONFIG, FakeCamera, FakeLease, message, sample

JPEG = b"\xff\xd8\xffauto-event\xff\xd9"


def frame(observed, *, source="cam1", hazards=(), **extra):
    values = dict(hazards=tuple(hazards))
    values.update(extra)
    values.setdefault("jpeg", JPEG)
    return sample(observed=observed, source=source, **values)


class FakeWatch:
    def __init__(self, source="cam1", cam=None, calibrated=False):
        self.reference = (100, 0, 10) if calibrated else None
        self.gates = {k: type("G", (), {"active": False})() for k in ("fire", "smoke", "cover")}
        self.people = type("P", (), {"stable": 0})()
        self.status = "已设防" if calibrated else "正在校准，请保持画面稳定"
        self.frames = 0
        self.fed = 0
        self.fire_returned = False
        self.events_override = None

    def feed(self, sample, boxes, now, *, hazards=(), hazards_available=True):
        self.fed += 1
        if self.events_override is not None:
            events, self.events_override = self.events_override, None
            return events
        fire = "fire" in hazards
        if fire:
            self.gates["fire"].active = True
            if self.reference is None:
                self.frames = 0
                self.status = "疑似烟火，请核实，尚未设防"
                return ()
            if not self.fire_returned:
                self.fire_returned = True
                return ("fire",)
            return ()
        self.gates["fire"].active = False
        self.fire_returned = False
        if self.reference is None:
            if not boxes and getattr(sample, "clear", False):
                self.frames += 1
                if self.frames >= 6:
                    self.reference = (100, 0, 10)
                    self.status = "已设防"
            return ()
        return ()


class FakeAutoModel:
    def __init__(self):
        self.check = Mock(return_value=None)
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.error = None
        self.observation = AnomalyObservation(
            candidate="疑似屏幕内容", evidence=("可见显示器边框", "可见发光区域"),
            uncertainty="", model="MiniCPM-V-4.7-1B", version="anomaly-v1")

    def inspect_anomaly(self, jpeg, valid):
        self.calls.append(bytes(jpeg))
        self.started.set()
        self.release.wait(3)
        if self.error is not None:
            raise self.error
        if not valid():
            raise TimeoutError
        return self.observation


class FakeAnnouncer:
    def __init__(self):
        self.busy = None
        self.muted = False
        self.announced = []
        self.stopped = []
        self.resets = 0
        self.state = {"last": None}

    def announce(self, event_id, kind):
        if self.muted or (callable(self.busy) and self.busy()):
            self.state["last"] = {"event_id": event_id, "kind": kind,
                                  "result": "skipped_busy" if self.busy and self.busy() else "skipped_muted"}
            return False
        self.announced.append((event_id, kind))
        self.state["last"] = {"event_id": event_id, "kind": kind, "result": "played",
                              "reason": "completed", "heard": "unverified"}
        return True

    def mute(self, value=True):
        self.muted = bool(value)
        if value:
            self.stop("muted")

    def stop(self, reason=""):
        self.stopped.append(reason)

    def reset(self):
        self.resets += 1
        self.muted = False
        self.state = {"last": None}


class AutoMonitorCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.camera, self.lease = FakeCamera(), FakeLease()
        self.sent, self.notices, self.photos = [], [], Mock()
        self.announcer = FakeAnnouncer()
        self.model = FakeAutoModel()
        self.now = 1_000_000
        self.read_value = frame(self.now)
        self.read = Mock(side_effect=lambda cam, source: self.read_value)
        self.watch_patch = patch("board.edge.service.EdgeWatch", FakeWatch)
        self.watch_patch.start()
        self.addCleanup(self.watch_patch.stop)
        self.access = Access(self.home, CONFIG)
        self.archive = IncidentArchive(self.home, self.access.binding)
        self.addCleanup(self.archive.flush)
        self.monitor = Monitor(
            "cam1", self.camera.cm, self.read, self.sent.append, photo=self.photos,
            live_factory=Mock(), menu=None, access=self.access, lease=self.lease.cm,
            auto_model=self.model, announcer=self.announcer, notice=self.notices.append,
            wall_clock=lambda: self.now, archive=self.archive,
        )
        self.addCleanup(self.monitor.close)
        self.monitor.save_policy(Policy(allowed=("回图", "连线", "喊话", "现场回话"),
                                        standby=True))
        self.monitor._open_camera()
        self.watch = FakeWatch(calibrated=True)
        self.monitor.watch = self.watch
        self.monitor.started = self.now
        self.monitor.auto_events.start_round()

    # -- helpers --------------------------------------------------------------
    def auto(self, **kwargs):
        self.monitor.save_auto_policy(AutoPolicy(**kwargs))

    def sample_at(self, observed, *, hazards=(), **extra):
        return frame(observed, hazards=hazards, **extra)

    def feed(self, sample=None, *, now=None, step=True):
        if now is not None:
            self.now = now
        self.read_value = sample or frame(self.now)
        before = len(self.sent)
        self.monitor.step(lambda: self.now)
        return self.sent[before:]

    def fire(self, *, now=None, **sample_kwargs):
        if now is not None:
            self.now = now
        return self.feed(frame(self.now, hazards=("fire",), **sample_kwargs), step=True)

    def release_model(self, finish_now, *, sample_kwargs=None):
        """Let a blocked worker finish, then feed a fresh frame to recover."""
        self.model.release.set()
        job = self.monitor._auto_job
        if job and job.get("worker"):
            job["worker"].join(2)
        self.now = finish_now
        self.read_value = frame(self.now, **(sample_kwargs or {}))
        self.monitor.step(lambda: self.now)
        return job

    def active_event(self):
        events = self.monitor.auto_events.active("fire")
        self.assertTrue(events)
        return events[0]

    def event_notices(self, event_id, kind=None):
        return [n for n in self.notices if n.event_id == event_id
                and (kind is None or n.kind == kind)]

    def clean(self, start, count=6, step=100):
        for i in range(count):
            self.now = start + i * step
            self.feed(frame(self.now))


class AutoCaptureNotificationTests(AutoMonitorCase):
    def test_voice_rechecks_local_alert_after_occlusion_and_history_clear(self):
        self.auto()
        self.monitor.detectors = SimpleNamespace(world=object(), people=object())
        self.watch.status = "疑似遮挡"
        for gate in self.watch.gates.values():
            gate.count = 0
        self.watch.events_override = ("cover",)
        self.feed()
        reader = LiveStudioReader(self.home, self.access.binding, "cam1",
                                  self.monitor.tool_snapshot)
        for path in ("/device", "/brief"):
            answer = reader.query(path)
            self.assertIn("疑似遮挡", answer)
            self.assertIn("烟火情况未知", answer)
            self.assertNotIn("未检出烟火", answer)
        captured = self.monitor.tool_snapshot()["captured_monotonic"]
        self.monitor._clear_history()
        self.assertEqual(captured, self.monitor.tool_snapshot()["captured_monotonic"])
        self.assertNotIn("近两分钟提示", reader.query("/device"))
        self.assertFalse(self.monitor.tool_snapshot()["recent_signals"])
        self.assertFalse(self.model.calls)

    def test_local_triage_reuses_original_notice_and_clears_with_watch(self):
        self.auto()
        self.watch.events_override = ("cover",)
        self.feed()
        self.watch.events_override = ("fire", "smoke")
        messages = self.feed(now=self.now + 1000)
        self.assertEqual(1, len(messages))
        self.assertIn("烟火同时", messages[0])
        self.assertIn("遮挡", messages[0])
        self.assertTrue(self.monitor.tool_snapshot()["recent_signals"])
        self.assertFalse(self.model.calls)
        self.assertFalse(self.notices)
        self.monitor.close()
        self.assertFalse(self.monitor.tool_snapshot().get("recent_signals"))

    def test_trigger_card_preserves_local_context_without_second_message(self):
        self.auto(capture=True, feishu=True)
        self.watch.events_override = ("fire", "smoke")
        self.feed(frame(self.now, hazards=("fire", "smoke")))
        event = self.active_event()
        cards = self.event_notices(event.id, "card")
        self.assertEqual(1, len(cards))
        self.assertIn("烟火同时", cards[0].payload["elements"][0]["text"]["content"])
        self.assertFalse(self.model.calls)
        self.assertFalse(any("烟火同时" in item for item in self.sent))

    def test_default_closed_old_grants_never_create_auto_notice_or_model_call(self):
        self.fire(now=self.now)
        self.assertEqual(self.notices, [])
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.announcer.announced, [])
        self.assertEqual(self.camera.closes, 0)
        self.assertTrue(self.watch.gates["fire"].active)
        self.assertTrue(any("疑似火焰" in text for text in self.sent))
        self.assertEqual(self.photos.call_count, 0)

    def test_auto_summary_shows_recapture_map_and_diagnostic_reason_and_scores(self):
        self.auto(**{k: getattr(AutoPolicy.standard(), k)
                     for k in ("capture", "feishu", "map", "recapture",
                               "recapture_map", "safe_recapture")})
        summary = self.monitor.auto_summary()
        self.assertIn("复拍再传MAP开", summary)
        self.assertIn("安全补采开", summary)
        self.fire(now=self.now, person_candidate=True, clear=True)
        event = self.active_event()
        self.assertEqual(event.capture_reason, "person_candidate")
        diagnostic = self.monitor.auto_diagnostic()
        self.assertIn("人员候选", diagnostic)
        self.assertIn("检测分数", diagnostic)
        self.assertNotIn("自动诊断", self.monitor._summary())

    def test_armed_auto_watch_always_exposes_detector_scores_in_summary(self):
        self.auto(capture=True, map=True)
        self.monitor.detectors = SimpleNamespace(
            people=object(), errors=[],
            last={"person_max": 0.31, "person_box_max": 0.0,
                  "fire_max": 0.42, "smoke_max": 0.0})
        self.feed(frame(self.now))
        diagnostic = self.monitor.auto_diagnostic()
        self.assertIn("自动诊断", diagnostic)
        self.assertIn("人=0.31", diagnostic)
        self.assertIn("框=0.00", diagnostic)
        self.assertIn("火=0.42", diagnostic)
        self.assertIn("烟=0.00", diagnostic)
        self.assertNotIn("阻断=", diagnostic)
        self.assertNotIn(diagnostic, self.monitor._summary())

    def test_ordinary_events_coalesce_cooldown_but_fire_is_immediate(self):
        self.watch.events_override = ("person",)
        self.feed(frame(self.now))
        first = [x for x in self.sent if "请核实现场" in x]
        self.assertEqual(len(first), 1)
        self.assertIn("疑似有人", first[0])
        # Rapid person/less/person flicker within the cooldown is suppressed.
        for delta, kind in ((300, "less"), (300, "person")):
            self.now += delta
            self.watch.events_override = (kind,)
            self.feed(frame(self.now))
            if kind == "less":
                self.assertIn("人数减少", self.monitor.recent)
        self.assertEqual(len([x for x in self.sent if "请核实现场" in x]), 1)
        # Fire is urgent and is never held back by the ordinary cooldown.
        self.now += 700
        self.watch.events_override = ("fire",)
        self.feed(frame(self.now, hazards=("fire",)))
        self.assertIn("疑似火焰", self.sent[-1])
        # After cooldown another ordinary event is delivered.
        self.now += 16000
        self.watch.events_override = ("person",)
        self.feed(frame(self.now))
        self.assertIn("疑似有人", self.sent[-1])

    def test_text_only_fire_waits_for_safe_recapture_then_analyzes_once(self):
        """A low-confidence person on the trigger frame must not permanently
        lock the event out of authorized safety-gated recapture."""
        self.auto(capture=True, map=True, safe_recapture=True)
        self.fire(now=self.now, person_candidate=True, clear=True)
        event = self.active_event()
        self.assertIsNone(event.photo)
        self.assertEqual(event.capture_reason, "person_candidate")
        self.assertEqual(self.model.calls, [])
        self.assertFalse(any(n.kind == "photo" for n in self.event_notices(event.id)))
        # Still-unsafe frames never become the supplement image.
        self.watch.events_override = ("fire",)
        self.now += 100
        self.feed(frame(self.now, hazards=("fire",), person_candidate=True, clear=True))
        self.assertFalse(event.safe_recapture_used)
        self.assertIsNone(self.monitor._auto_job)
        # Person candidate clears while the fire gate remains active.
        self.watch.events_override = ("fire",)
        self.now += 300
        self.feed(frame(self.now, hazards=("fire",), person_candidate=False, clear=True))
        self.assertEqual(event.safe_recapture_used, True)
        self.assertIsNotNone(event.photo)
        self.assertIsNotNone(self.monitor._auto_job)
        self.assertEqual(self.model.calls, [])
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(event.analysis["candidate"], "疑似屏幕内容")
        self.assertEqual(event.state, "active")
        self.assertEqual(event.capture_reason, "person_candidate")
        self.assertTrue(event.safe_recapture_used)
        summary = event_summary(event)
        self.assertIn("模型分析", summary)
        self.assertIn("触发时间", summary)
        # A second unsafe or clear frame must never create another analysis.
        self.watch.events_override = ("fire",)
        self.now += 300
        self.feed(frame(self.now, hazards=("fire",), person_candidate=False, clear=True))
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(len(self.model.calls), 1)

    def test_safe_recapture_runs_for_persistent_fire_without_environment_reference(self):
        self.auto(capture=True, map=True, safe_recapture=True)
        self.watch.reference = None
        self.watch.gates["fire"].active = True
        self.watch.events_override = ("fire",)
        self.feed(frame(self.now, hazards=("fire",), person_candidate=True, clear=True))
        event = self.active_event()
        self.assertIsNone(event.photo)
        self.assertFalse(event.safe_recapture_used)
        self.now += 300
        self.feed(frame(self.now, hazards=("fire",), person_candidate=False, clear=True))
        self.assertTrue(event.safe_recapture_used)
        self.assertIsNotNone(event.photo)
        self.assertIsNotNone(self.monitor._auto_job)
        self.assertIsNone(self.watch.reference)

    def test_local_archive_records_short_fire_cue_without_any_outbound_or_model(self):
        base = 1_700_000_000_000
        self.now = base
        self.auto(record=True, retain_images=False)
        self.watch.events_override = ()
        self.feed(frame(self.now, hazards=("fire",)))
        self.now += 100
        self.feed(frame(self.now))
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "transient")
        self.assertIn("短暂候选，未确认", records[0]["display_state"])
        self.assertEqual(records[0]["missing_reason"], "images_not_authorized")
        self.assertEqual(self.notices, [])
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.photos.call_count, 0)

    def test_local_archive_associates_event_and_recovers_with_privately_stored_images(self):
        base = 1_700_000_100_000
        self.now = base
        self.auto(record=True, retain_images=True)
        for _ in range(3):
            self.feed(frame(self.now))
            self.now += 500
        self.feed(frame(self.now, hazards=("fire",)))
        event = self.active_event()
        self.now += 200
        self.feed(frame(self.now, hazards=("fire",)))
        self.now += 100
        self.feed(frame(self.now))
        self.now += 5100
        self.feed(frame(self.now))
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["event_id"], event.id)
        self.assertEqual(record["state"], "recovered")
        self.assertIn("first", record["roles"])
        self.assertIn("recovery", record["roles"])
        self.assertTrue(record["comparison"]["reliable"])
        self.assertEqual(self.notices, [])
        self.assertEqual(self.model.calls, [])

    def test_safe_recapture_not_granted_never_uses_clear_frame(self):
        self.auto(capture=True, map=True)
        self.fire(now=self.now, person_candidate=True, clear=True)
        event = self.active_event()
        self.assertIsNone(event.photo)
        self.watch.events_override = ("fire",)
        self.now += 500
        self.feed(frame(self.now, hazards=("fire",), person_candidate=False, clear=True))
        self.assertFalse(event.safe_recapture_used)
        self.assertIsNone(event.photo)
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(self.model.calls, [])

    def test_feishu_only_same_event_same_trigger_jpeg_no_map(self):
        self.auto(capture=True, feishu=True)
        self.fire(now=self.now)
        event = self.active_event()
        cards = self.event_notices(event.id, "card")
        photos = self.event_notices(event.id, "photo")
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(photos), 1)
        self.assertEqual(photos[0].payload, JPEG)
        self.assertEqual(cards[0].event_id, event.id)
        self.assertIn(event.id, str(cards[0].payload))
        self.assertTrue(all(n.permitted() for n in cards + photos))
        self.assertEqual(event.deliveries["feishu_card"].status, "pending")
        self.assertEqual(event.deliveries["feishu_photo"].status, "pending")
        # MAP is not authorized or called.
        self.assertEqual(self.model.calls, [])
        self.assertEqual(event.deliveries["map_analysis"].status, "skipped")
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(self.camera.closes, 0)
        # A continuing fire frame does not create another event/photo/voice.
        self.now += 100
        self.feed(frame(self.now, hazards=("fire",)))
        self.assertEqual(len(self.monitor.auto_events.active("fire")), 1)
        self.assertEqual(len(self.event_notices(event.id, "photo")), 1)

    def test_map_only_no_feishu_photo_or_card_image(self):
        self.auto(capture=True, map=True)
        self.fire(now=self.now)
        event = self.active_event()
        self.assertEqual(event.deliveries["feishu_photo"].status, "skipped")
        self.assertEqual(event.deliveries["map_analysis"].status, "pending")
        self.assertIsNotNone(self.monitor._auto_job)
        self.assertEqual([n for n in self.notices if n.kind == "photo"], [])
        # step 2 releases the camera and starts exactly one MAP request
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.model.started.wait(1)
        self.assertEqual(self.model.calls, [JPEG])
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(self.lease.exits, 1)
        self.assertEqual(self.monitor.status().split(" · ")[0], "自动分析中")

    def test_missing_map_key_keeps_text_and_feishu_photo_but_skips_analysis(self):
        self.auto(capture=True, feishu=True, map=True)
        self.model.check.side_effect = OSError("synthetic missing key")
        self.fire(now=self.now)
        event = self.active_event()
        self.assertEqual(self.model.calls, [])
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(event.deliveries["map_analysis"].status, "skipped")
        self.assertEqual(event.deliveries["map_analysis"].detail, "map_key_missing")
        self.assertTrue(self.event_notices(event.id, "card"))
        self.assertTrue(self.event_notices(event.id, "photo"))
        self.assertEqual(self.announcer.announced, [])
        self.assertEqual(self.camera.closes, 0)

    def test_people_and_person_detector_unavailable_keep_text_but_block_images(self):
        for kwargs in (dict(boxes=((1, 2, 3, 4),), clear=False),
                       dict(person_candidate=True, clear=True),
                       dict(people_available=False, clear=False)):
            with self.subTest(kwargs=kwargs):
                self.setUp()
                self.auto(capture=True, feishu=True, map=True, voice=True)
                self.fire(now=self.now, **kwargs)
                event = self.active_event()
                self.assertIsNone(event.photo)
                self.assertEqual(self.event_notices(event.id, "photo"), [])
                self.assertTrue(self.event_notices(event.id, "card"))
                self.assertEqual(event.deliveries["feishu_photo"].status, "skipped")
                self.assertEqual(event.deliveries["map_analysis"].status, "skipped")
                self.assertEqual(self.model.calls, [])
                self.assertEqual(self.announcer.announced, [(event.id, "fire")])

    def test_source_mismatch_or_stale_frame_blocks_capture_but_keeps_event_text(self):
        self.auto(capture=True, feishu=True)
        self.now = 1_000_000
        self.feed(frame(self.now, source="other", hazards=("fire",)))
        event = self.active_event()
        self.assertIsNone(event.photo)
        self.assertTrue(self.event_notices(event.id, "card"))
        self.assertEqual(self.event_notices(event.id, "photo"), [])
        self.assertEqual(event.capture_reason, "source_mismatch")

    def test_voice_priority_events_once_and_phone_controls(self):
        self.auto(voice=True)
        self.fire(now=self.now)
        self.assertEqual(len(self.announcer.announced), 1)
        voice_id, kind = self.announcer.announced[0]
        self.assertEqual(kind, "fire")
        self.assertIn(":fire:", voice_id)
        # Voice-only permission does not create an event photo/card or model task.
        self.assertEqual(self.notices, [])
        self.assertEqual(self.monitor.auto_events.snapshot(), [])
        self.now += 100
        self.monitor.step(lambda: self.now)
        # other locally confirmed kinds create separate event keys, no shared cooldown
        for kind in ("cover", "person", "more"):
            self.watch.events_override = (kind,)
            self.now += 100
            self.feed(frame(self.now))
        self.assertEqual([k for _, k in self.announcer.announced],
                         ["fire", "cover", "person", "more"])
        self.monitor.command("停止播报", self.now)
        self.assertTrue(self.monitor.auto_policy.voice_paused)
        self.assertTrue(self.announcer.muted)
        self.assertIn("muted", self.announcer.stopped)
        self.monitor.command("恢复播报", self.now + 10)
        self.assertFalse(self.monitor.auto_policy.voice_paused)
        self.assertFalse(self.announcer.muted)
        self.monitor.local_toggle_auto_voice()
        self.assertTrue(self.monitor.auto_policy.voice_paused)
        self.assertTrue(self.announcer.muted)
        self.monitor.local_toggle_auto_voice()
        self.assertFalse(self.monitor.auto_policy.voice_paused)
        self.assertFalse(self.announcer.muted)
        # manual live audio preempts/owns the speaker
        self.monitor.live_factory = lambda notify, **kw: type(
            "L", (), {"purpose": "speak", "flags": "P", "grant": type("G", (), {"used": True})(),
                      "closed": threading.Event(), "stop": lambda self: None,
                      "thread": type("T", (), {"start": lambda self: None})()})()
        self.monitor.command("语音喊话", self.now + 20)
        self.assertIn("manual", self.announcer.stopped)

    def announcer_policy(self):
        return AutoPolicy(voice=True)

    def test_pause_and_resume_outgoing_clear_pending_and_cannot_widen(self):
        self.auto(capture=True, feishu=True, map=True)
        self.fire(now=self.now)
        event = self.active_event()
        self.monitor.command("暂停自动外发", self.now + 10)
        self.assertTrue(self.monitor.auto_policy.feishu_paused)
        self.assertTrue(self.monitor.auto_policy.map_paused)
        self.assertTrue(self.monitor.auto_policy.capture)
        self.assertIsNotNone(event.cancelled_at)
        self.assertIsNone(event.photo)
        self.assertEqual(self.model.calls, [])
        self.monitor.command("恢复自动外发", self.now + 20)
        self.assertFalse(self.monitor.auto_policy.feishu_paused)
        self.assertFalse(self.monitor.auto_policy.map_paused)
        # restoring never enlarges to unrequested channels
        self.assertFalse(self.monitor.auto_policy.voice or self.monitor.auto_policy.recapture)
        # phone pause on an ungranted channel is rejected harmlessly
        self.auto(capture=True)
        self.monitor.command("暂停自动外发", self.now + 30)
        self.assertFalse(self.monitor.auto_policy.feishu_paused)
        self.assertTrue(any("没有可调整" in text for text in self.sent[-2:]))

    def test_edge_v3_menu_and_callback_accept_auto_controls(self):
        self.auto(capture=True, feishu=True, voice=True)
        menus = []
        self.monitor.menu = menus.append
        self.monitor.show_status()
        menu = menus[-1]
        self.assertIn("更多", menu.actions)
        self.monitor.command("更多", self.now + 1)
        menu = menus[-1]
        self.assertIn("暂停自动外发", menu.actions)
        self.assertIn("停止播报", menu.actions)
        self.assertIn("自动值守", menu.summary)
        self.assertIn("自动值守　开 · 抓拍·飞书图·语音", menu.summary)
        self.assertNotIn("事件抓拍关", menu.summary)
        data = json.loads(Path("examples/feishu/edge-action-v3.json").read_text("utf8"))
        value = data["event"]["action"]["value"]
        value.update(version="edge-v3", command="暂停自动外发", code="fixture-only")
        now = int(data["header"]["create_time"])
        binding = dict(app_id="cli_example", tenant_key="test",
                       scope=Scope("ou_test", "oc_test", "p2p", "edge", "watch"),
                       now_ms=now, max_age_ms=30000)
        mid, at, command, code = private_control(data, version="edge-v3", **binding)
        self.assertEqual((command, code, at), ("暂停自动外发", "fixture-only", now))
        self.assertTrue(mid)


class AutoAnalysisTests(AutoMonitorCase):
    def setUp(self):
        super().setUp()
        self.model.release.clear()
        self.auto(capture=True, map=True, feishu=True)

    def test_release_camera_model_once_observation_supplement_and_recalibrate(self):
        self.fire(now=self.now)
        event = self.active_event()
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(self.lease.enters, 1)
        # next step closes camera AND releases busy marker before touching MAP
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertEqual(self.camera.closes, 1)
        self.assertEqual(self.lease.exits, 1)
        self.assertEqual(self.monitor.owner, None)
        self.assertEqual(self.monitor.cam, None)
        self.assertEqual(self.monitor.lease_owner, None)
        self.assertTrue(self.model.started.wait(1))
        self.assertEqual(self.model.calls, [JPEG])
        # while worker is alive no camera read/restart and no second request; commands blocked
        self.read.reset_mock()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertEqual(self.read.call_count, 0)
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(len(self.model.calls), 1)
        self.monitor.command("拍照", self.now + 1)
        self.assertTrue(any("取景暂停" in text for text in self.sent[-3:]))
        self.assertEqual(self.photo.call_count if False else self.photos.call_count, 0)
        # let model return; step records observation, marks accepted, reopens camera
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(self.camera.opens, 2)
        self.assertEqual(self.lease.enters, 2)
        self.assertEqual(self.model.calls, [JPEG])
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(event.analysis["candidate"], "疑似屏幕内容")
        self.assertEqual(event.deliveries["map_analysis"].status, "accepted")
        updates = [n for n in self.event_notices(event.id, "card") if n.options.get("update")]
        self.assertTrue(updates)
        self.assertIn("疑似屏幕内容", str(updates[-1].payload))
        self.assertIn("待核实", str(updates[-1].payload))
        # new watch calibrates for six clean frames; it is not immediately "已设防"
        self.assertIsNone(self.monitor.watch.reference)
        self.assertNotIn("已设防", self.monitor.status().split("\n")[0])
        self.clean(self.now + 100, count=6)
        self.assertIsNotNone(self.monitor.watch.reference)
        self.assertEqual(self.monitor.watch.status, "已设防")
        self.assertGreater(self.monitor.last_auto_gap_ms, 0)
        # first evidence/observed remains unchanged
        self.assertEqual(event.observed_ms, 1_000_000)

    def test_recovery_validates_frame_after_slow_camera_reopen(self):
        self.fire(now=self.now)
        event = self.active_event()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)

        def slow_read(cam, source):
            # Real camera open + skip_frames takes longer than one main-loop tick.
            self.now += 1500
            return frame(self.now)

        self.read.side_effect = slow_read
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertIsNotNone(self.monitor.watch)
        self.assertIsNone(self.monitor._auto_job)
        self.assertNotIn("值守中断", self.monitor.status())
        self.assertEqual(event.state, "active")
        self.assertEqual(event.deliveries["map_analysis"].status, "accepted")

    def test_recalibrating_watch_with_fire_in_frame_does_not_recover_or_duplicate(self):
        self.fire(now=self.now)
        event = self.active_event()
        # After a resume, the new watch's gate is inactive until enough frames.
        self.watch.gates["fire"].active = False
        sample = frame(self.now + 100, hazards=("fire",))
        self.monitor._advance_auto_events(sample, self.now + 100, ())
        self.assertEqual(event.state, "active")
        self.assertEqual(len(self.monitor.auto_events.active("fire")), 1)
        self.assertEqual(len(self.announcer.announced), 0)

    def test_duplicate_fire_while_recalibrating_does_not_spam_calibration_menu(self):
        self.auto(capture=True, map=False, feishu=False, voice=False)
        menus = []
        self.monitor.menu = menus.append
        self.fire(now=self.now)
        self.assertTrue(self.monitor.auto_events.active("fire"))
        self.watch.reference = None
        self.watch.events_override = ("fire",)
        self.now += 100
        self.feed(frame(self.now, hazards=("fire",)))
        self.assertFalse(any("环境待校准" in item.summary for item in menus))

    def test_calibration_completion_updates_existing_status_card_in_place(self):
        menus = []
        self.monitor.menu = menus.append
        self.watch.reference = None
        for _ in range(6):
            self.now += 100
            self.feed(frame(self.now))
        self.assertTrue(menus)
        self.assertTrue(all(item.patch for item in menus))

    def test_model_timeout_marks_uncertain_and_recovers_without_retry(self):
        self.model.release.clear()
        self.model.error = TimeoutError("synthetic timeout")
        self.fire(now=self.now)
        event = self.active_event()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(event.analysis["candidate"], "无法判断")
        self.assertIn("模型超时", event.analysis["extra_uncertainty"])
        self.assertEqual(event.deliveries["map_analysis"].status, "failed")
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(self.camera.opens, 2)
        updates = [n for n in self.event_notices(event.id, "card") if n.options.get("update")]
        self.assertTrue(updates)
        self.assertIn("待核实", str(updates[-1].payload))
        self.assertNotIn("已解除", str(updates[-1].payload))

    def test_late_result_after_17_seconds_is_marked_expired_not_applied(self):
        self.fire(now=self.now)
        event = self.active_event()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.now += 17_001
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(event.analysis["candidate"], "无法判断")
        self.assertIn("结果过期", event.analysis["extra_uncertainty"])
        self.assertEqual(event.deliveries["map_analysis"].status, "failed")
        self.assertEqual(event.deliveries["map_analysis"].detail, "expired")
        self.assertEqual(self.camera.opens, 2)

    def test_policy_change_during_analysis_discards_result_and_recovers_camera(self):
        self.model.release.clear()
        self.fire(now=self.now)
        event = self.active_event()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.now += 50
        self.read_value = frame(self.now)
        self.monitor.save_policy(Policy(allowed=("回图",), standby=True))
        self.assertIsNone(self.monitor._auto_job)
        self.assertIsNotNone(self.monitor.owner)
        self.assertEqual(self.camera.opens, 2)
        self.assertIsNotNone(event.cancelled_at)
        self.assertEqual(event.deliveries["map_analysis"].status, "skipped")
        self.model.release.set()
        time.sleep(0.02)
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(event.analysis, None)
        self.assertEqual(self.camera.opens, 2)

    def test_release_failure_never_calls_model_and_stops_armed_state(self):
        self.fire(now=self.now)
        self.camera.release_error = True
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertEqual(self.model.calls, [])
        self.assertTrue(self.monitor.fault)
        self.assertIsNone(self.monitor.watch)
        self.assertEqual(self.monitor._auto_job, None)
        self.assertNotIn("已设防", self.monitor.status())
        self.assertIs(self.monitor.auto_policy, self.monitor.auto_policy)
        self.assertFalse(self.monitor.auto_policy.any_granted)

    def test_worker_timeout_that_cannot_be_confirmed_never_reopens_camera(self):
        self.model.release.clear()
        self.fire(now=self.now)
        event = self.active_event()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.monitor._auto_job["deadline"] = time.monotonic() - 1
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.camera.opens, 1)
        self.assertIsNone(self.monitor.watch)
        self.assertIn("值守中断", self.monitor.status())
        self.assertEqual(event.deliveries["map_analysis"].status, "failed")
        self.model.release.set()
        self.model.started.wait(1)
        time.sleep(0.02)
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertEqual(self.camera.opens, 1, "late result must not reopen camera")

    def test_recovery_frame_failure_reports_interruption_not_armed(self):
        self.fire(now=self.now)
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.read.side_effect = OSError("synthetic read failure")
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertIsNone(self.monitor.watch)
        self.assertIn("值守中断", self.monitor.status())
        self.assertEqual(self.camera.closes, self.camera.opens)
        self.assertEqual(self.lease.exits, self.lease.enters)

    def test_privacy_or_disarm_during_analysis_discards_late_result(self):
        self.model.release.clear()
        self.fire(now=self.now)
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.monitor.command("关闭值守", self.now + 10)
        self.model.release.set()
        self.model.started.wait(1)
        time.sleep(0.02)
        self.now += 200
        self.monitor.step(lambda: self.now)
        self.assertEqual(self.camera.opens, 1)
        self.assertEqual(self.model.calls, [JPEG])
        self.assertIsNone(self.monitor.watch)
        self.assertFalse(self.monitor.auto_policy.any_granted)
        self.assertEqual(self.monitor.auto_events.snapshot(), [])


class AutoRecaptureAndCallbackTests(AutoMonitorCase):
    def setUp(self):
        super().setUp()
        self.model.release.set()
        self.auto(capture=True, feishu=True, map=True, recapture=True, voice=True)

    def trigger_and_recover(self):
        self.fire(now=self.now)
        event = self.active_event()
        # release + analysis worker
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        # six clean frames establish the new baseline and mark recovery
        start = self.now + 100
        self.clean(start, count=6)
        self.assertEqual(event.state, "recovered")
        return event, start + 5 * 100

    def test_recapture_after_five_seconds_same_source_new_evidence_and_separate_observation(self):
        event, recovered_at = self.trigger_and_recover()
        # before 5 seconds no new evidence; wait a little
        self.now = recovered_at + 200
        self.feed(frame(self.now, jpeg=b"\xff\xd8\xfftoo-early\xff\xd9"))
        self.assertNotEqual(event.recapture.status, "observed")
        # at/after recovery+5000 requests a task; next frame becomes new evidence
        self.now = recovered_at + 5000
        self.feed(frame(self.now, jpeg=b"\xff\xd8\xffearly\xff\xd9"))
        self.assertEqual(event.recapture.status, "requested")
        self.now += 100
        self.feed(frame(self.now, jpeg=JPEG))
        self.assertEqual(event.recapture.status, "observed")
        self.assertNotEqual(event.recapture_observed_ms, event.observed_ms)
        self.assertNotEqual(event.recapture_evidence_id, event.evidence_id)
        self.assertNotEqual(event.recapture_task_id, event.task_id)
        self.assertGreater(event.recapture_observed_ms, recovered_at)
        self.assertEqual(event.analysis["candidate"], "疑似屏幕内容")
        self.assertIsNone(event.recapture_analysis)
        notices = self.event_notices(event.id, "photo")
        self.assertTrue(any(n.options.get("photo") == "recapture" for n in notices))
        updates = [n for n in self.event_notices(event.id, "card") if n.options.get("update")]
        self.assertTrue(any("不会自动解除预警" in str(n.payload) for n in updates))

    def test_recapture_cancelled_by_recurrence_or_person(self):
        event, recovered_at = self.trigger_and_recover()
        self.now = recovered_at + 100
        self.feed(frame(self.now, boxes=((1, 2, 3, 4),), clear=False))
        self.assertEqual(event.recapture.status, "cancelled")
        self.assertNotEqual(event.recapture_photo, JPEG)
        self.now += 100
        self.feed(frame(self.now))
        self.assertEqual(event.recapture.status, "cancelled")

    def test_map_only_recapture_never_sends_either_photo_to_private_chat(self):
        self.auto(capture=True, feishu=False, map=True, recapture=True, recapture_map=True)
        self.assertTrue(self.access.policy.enabled("回图"))
        event, recovered_at = self.trigger_and_recover()
        self.feed(frame(recovered_at + 5000), now=recovered_at + 5000)
        self.feed(frame(recovered_at + 5100), now=recovered_at + 5100)
        self.assertEqual(event.recapture.status, "observed")
        self.assertTrue(self.monitor._auto_job["recapture"])
        self.assertEqual(self.event_notices(event.id, "photo"), [])
        self.assertFalse(self.monitor._auto_event_permitted(event.id, "recapture"))

    def test_recovery_refreshes_card_once_even_without_recapture(self):
        self.auto(capture=True, feishu=True, map=True)
        event, at = self.trigger_and_recover()
        updates = self.event_notices(event.id, "card")
        self.assertIn("已消退", str(updates[-1].payload))
        self.clean(at + 100, count=3)
        self.assertEqual(len(self.event_notices(event.id, "card")), len(updates))

    def test_recapture_map_runs_separate_single_observation_and_keeps_first(self):
        self.auto(capture=True, feishu=True, map=True, recapture=True, recapture_map=True)
        event, recovered_at = self.trigger_and_recover()
        rec_jpeg = b"\xff\xd8\xffrecapture-map\xff\xd9"
        self.model.observation = AnomalyObservation(
            candidate="未见明确火焰", evidence=("无可见发光区域",), uncertainty="",
            model="MiniCPM-V-4.7-1B", version="anomaly-v1")
        self.now = recovered_at + 5000
        self.feed(frame(self.now, jpeg=b"\xff\xd8\xfffirst-after-wait\xff\xd9"))
        self.now += 100
        self.feed(frame(self.now, jpeg=rec_jpeg))
        self.assertEqual(event.recapture.status, "observed")
        self.assertIsNotNone(self.monitor._auto_job)
        self.assertTrue(self.monitor._auto_job["recapture"])
        self.assertEqual(self.model.calls[-1], JPEG)
        # next step releases camera/lease, then the recapture inference starts
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.assertEqual(self.model.calls[-1], rec_jpeg)
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(self.camera.closes, 2)
        self.assertEqual(self.lease.exits, 2)
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(event.analysis["candidate"], "疑似屏幕内容")
        self.assertEqual(event.recapture_analysis["candidate"], "未见明确火焰")
        self.assertEqual(event.deliveries["recapture_map"].status, "accepted")
        self.assertIsNone(self.monitor._auto_job)
        self.assertEqual(self.camera.opens, 3)
        updates = [n for n in self.event_notices(event.id, "card") if n.options.get("update")]
        self.assertTrue(any("疑似屏幕内容" in str(n.payload) for n in updates))

    def test_offline_closed_loop_uses_model_guidance_and_recapture_without_voice(self):
        # One-round authorization for automatic analysis + recapture only:
        # no voice, no auto-sent private-chat photos, and no hardware involved.
        self.auto(capture=True, map=True, recapture=True, recapture_map=True)
        self.fire(now=self.now)
        event = self.active_event()
        self.assertIsNotNone(self.monitor._auto_job)
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.event_notices(event.id, "photo"), [])
        # Automatic release + one first-frame model call. The fake model is
        # synthetic; only the production scheduling and advice rules are under test.
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.assertEqual(self.model.calls, [JPEG])
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(event.analysis["candidate"], "疑似屏幕内容")
        first_update = [n for n in self.event_notices(event.id, "card")
                        if n.options.get("update")][-1]
        first_text = json.dumps(first_update.payload, ensure_ascii=False)
        self.assertIn("疑似屏幕内容", first_text)
        self.assertIn("不会自动解除预警", first_text)
        self.assertNotIn("已安全", first_text)
        self.assertEqual(self.announcer.announced, [])
        # Human registers handling, then the agent waits for a clean recovery.
        start = self.now + 100
        self.clean(start, count=6)
        recovered_at = start + 5 * 100
        handled_at = recovered_at + 100
        result = self.monitor.handle_event_command(
            "我来处理", event.id, "ou_test", handled_at)
        self.assertTrue(result.ok)
        self.assertEqual(event.handled_at, handled_at)
        self.assertEqual(event.conclusion, "")
        # New model observation for the second frame differs from the first.
        self.model.observation = AnomalyObservation(
            candidate="未见明确火焰", evidence=("无可见发光区域",), uncertainty="",
            model="MiniCPM-V-4.7-1B", version="anomaly-v1")
        recapture_at = recovered_at + 5000
        self.now = recapture_at
        self.feed(frame(self.now, jpeg=b"\xff\xd8\xffwait-for-new-frame\xff\xd9"))
        self.assertEqual(event.recapture.status, "requested")
        recapture_jpeg = b"\xff\xd8\xffclosed-loop-recapture\xff\xd9"
        self.now += 100
        self.feed(frame(self.now, jpeg=recapture_jpeg))
        self.assertEqual(event.recapture.status, "observed")
        self.assertIsNotNone(self.monitor._auto_job)
        self.assertTrue(self.monitor._auto_job["recapture"])
        # The recapture job is queued but has not released the camera or called
        # the model yet; the next monitor step performs both automatically.
        self.assertEqual(self.model.calls, [JPEG])
        self.model.started.clear()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.assertIsNone(self.monitor.cam)
        self.assertIsNone(self.monitor.lease_owner)
        self.monitor._auto_job["worker"].join(2)
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(self.model.calls[-1], recapture_jpeg)
        # Let the second observation return and reopen for recalibration.
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertIsNone(self.monitor._auto_job)
        self.assertIsNotNone(self.monitor.cam)
        self.assertIsNotNone(self.monitor.lease_owner)
        self.assertIsNone(self.monitor.watch.reference)
        self.assertNotIn("已设防", self.monitor.status().split("\n")[0])
        self.assertEqual(self.camera.closes, 2)
        self.assertEqual(self.camera.opens, 3)
        self.assertEqual(self.lease.exits, 2)
        self.assertEqual(len(self.model.calls), 2)
        self.assertEqual(event.analysis["candidate"], "疑似屏幕内容")
        self.assertEqual(event.recapture_analysis["candidate"], "未见明确火焰")
        self.assertEqual(event.state, "recovered")
        self.assertEqual(event.handled_at, handled_at)
        self.assertEqual(event.conclusion, "")
        # Map-only mode never sends either photo to the private chat. Once the
        # individual analysis delivery claims have consumed the frames, raw
        # bytes are not retained as a fallback preview.
        self.assertEqual(self.event_notices(event.id, "photo"), [])
        self.assertIsNone(event.photo)
        self.assertIsNone(event.recapture_photo)
        self.assertNotEqual(event.task_id, event.recapture_task_id)
        self.assertNotEqual(event.evidence_id, event.recapture_evidence_id)
        self.assertGreater(event.recapture_observed_ms, event.observed_ms)
        final_update = [n for n in self.event_notices(event.id, "card")
                        if n.options.get("update")][-1]
        final_text = json.dumps(final_update.payload, ensure_ascii=False)
        self.assertIn("疑似屏幕内容", final_text)
        self.assertIn("不会自动解除预警", final_text)
        self.assertIn("待核实", final_text)
        self.assertNotIn("已安全", final_text)
        self.assertEqual(self.announcer.announced, [])

    def test_fire_still_present_after_analysis_does_not_create_duplicate_event(self):
        self.model.release.clear()
        self.fire(now=self.now)
        event = self.active_event()
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.model.release.set()
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertIsNone(self.monitor.watch.reference)
        # Flame is still visible while the new watch is calibrating: no second event/voice/model.
        for i in range(8):
            self.now += 100
            self.feed(frame(self.now, hazards=("fire",)))
        self.assertEqual(len(self.monitor.auto_events.active("fire")), 1)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(len(self.announcer.announced), 1)
        self.assertIsNone(self.monitor.watch.reference)
        # Clean frames calibrate and recover the original event.
        self.clean(self.now + 100, count=6)
        self.assertIsNotNone(self.monitor.watch.reference)
        self.assertEqual(event.state, "recovered")
        # A genuinely new fire after recovery creates a new ID and new alert.
        self.now += 100
        self.feed(frame(self.now, hazards=("fire",)))
        self.assertEqual(len(self.monitor.auto_events.active("fire")), 1)
        newer = self.active_event()
        self.assertNotEqual(newer.id, event.id)
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(len(self.announcer.announced), 2)
        self.assertEqual(self.announcer.announced[-1], (newer.id, "fire"))

    def test_handled_at_delays_recapture_until_after_handler_time(self):
        event, recovered_at = self.trigger_and_recover()
        handled = recovered_at + 100
        result = self.monitor.handle_event_command("我来处理", event.id, "ou_test", handled)
        self.assertTrue(result.ok)
        self.assertEqual(event.handled_at, handled)
        self.assertIn("我来处理", "我来处理")
        self.assertTrue(any("登记处理人" in t for t in self.sent))
        # after recovery+5000 but before handled? here recovered+5000 > handled; test handled after wait:
        event.handled_at = recovered_at + 5200  # synthetic late handler record
        self.now = recovered_at + 5000
        self.feed(frame(self.now))
        self.assertNotEqual(event.recapture.status, "observed")
        # early next frame before handled is rejected and cancels? complete_recapture checks handled only when requested;
        # request_recapture won't request before handled_at.
        self.assertNotEqual(event.recapture.status, "requested")

    def test_handler_registered_after_request_waits_for_frame_after_handler(self):
        event, recovered_at = self.trigger_and_recover()
        self.now = recovered_at + 5000
        self.feed(frame(self.now))
        self.assertEqual(event.recapture.status, "requested")
        handled = self.now + 50
        self.monitor.handle_event_command("我来处理", event.id, "ou_test", handled)
        # A frame captured at/before handled_at must not be cancelled; wait for a
        # later frame after handling instead.
        self.now = handled
        self.feed(frame(self.now))
        self.assertEqual(event.recapture.status, "requested")
        self.now = handled + 10
        self.feed(frame(self.now))
        self.assertEqual(event.recapture.status, "observed")
        self.assertGreater(event.recapture_observed_ms, handled)

    def bound_card(self):
        self.auto(capture=True, feishu=True)
        self.assertFalse(any("疑似火焰" in line for line in self.fire()))
        event = self.active_event()
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, is_connected=lambda: True)
        link.output.send_card.return_value = Receipt("accepted", "om_first")
        card, = self.event_notices(event.id, "card")
        link.deliver_one(0, time.monotonic(), card)
        self.monitor._queue_auto_update(event.id)
        update = self.event_notices(event.id, "card")[-1]
        self.assertTrue(update.options["update"])
        return link, update

    def test_status_patches_only_matching_card_without_reissuing_buttons(self):
        link, update = self.bound_card()
        entry = link.event_cards[update.options["code"]]
        original = entry.copy()
        link.output.update_card.return_value = Receipt("accepted", "om_first")
        link.deliver_one(0, time.monotonic(), update)
        link.output.update_card.assert_called_once_with("om_first", update.payload)
        self.assertEqual(entry, original)
        entry["event"] = "EV-00000000" if entry["event"] != "EV-00000000" else "EV-11111111"
        link.deliver_one(0, time.monotonic(), update)
        entry.update(original, expires=0)
        link.deliver_one(0, time.monotonic(), update)
        entry.update(original, generation=2)
        link.deliver_one(0, time.monotonic(), update)
        entry.update(original)
        self.monitor.close()
        link.deliver_one(0, time.monotonic(), update)
        link.output.update_card.assert_called_once()
        link.output.send_card.assert_called_once()
        link.output.send_text.assert_not_called()

    def test_rejected_patch_replaces_card_but_unknown_keeps_original_controls(self):
        link, update = self.bound_card()
        code = update.options["code"]
        link.output.update_card.return_value = Receipt("unknown")
        link.deliver_one(0, time.monotonic(), update)
        self.assertIn("疑似火焰", link.output.send_text.call_args.args[1])
        self.assertEqual(link.event_cards[code]["message_id"], "om_first")
        link.output.send_card.assert_called_once()
        link.output.update_card.return_value = Receipt("failed")
        link.output.send_card.return_value = Receipt("accepted", "om_second")
        link.deliver_one(0, time.monotonic(), update)
        self.assertEqual(link.event_cards[code]["message_id"], "om_second")
        self.assertEqual(link.output.send_card.call_count, 2)

    def test_fire_text_retained_if_card_cannot_be_queued(self):
        self.auto(capture=True, feishu=True)
        self.monitor.notice = lambda item: False
        self.assertTrue(any("疑似火焰" in line for line in self.fire()))

    def test_rejected_initial_card_sends_one_numbered_warning_without_controls(self):
        self.auto(capture=True, feishu=True)
        self.fire()
        event = self.active_event()
        card, = self.event_notices(event.id, "card")
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, is_connected=lambda: True)
        link.output.send_card.return_value = Receipt("failed")
        link.output.send_text.return_value = Receipt("accepted", "om_text")
        link.deliver_one(0, time.monotonic(), card)
        link.output.send_text.assert_called_once()
        text = link.output.send_text.call_args.args[1]
        self.assertIn("疑似火焰", text)
        self.assertNotIn("申请复查", text)
        self.assertFalse(link.event_cards)

    def test_event_callback_link_roundtrip_and_old_cards_rejected(self):
        # Build real Link/Commands with fake Feishu output and synthetic event notice.
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, reconnected_at=0, is_connected=lambda: True)
        link.output.send_card.return_value = Receipt("accepted", "om_event_1")
        link.output.send_text.return_value = Receipt("accepted", "om_text_1")
        link.output.send_photo.return_value = Receipt("accepted", "om_photo_1")
        commands = Commands(CONFIG, ":memory:", 0)
        self.addCleanup(commands.db.close)
        self.monitor.menu = link.send
        self.monitor.notice = link.notice
        self.fire(now=self.now)
        event = self.active_event()
        # deliver queued card then photo; event card binding stored
        delivered = []
        while not link.outbox.empty():
            generation, start, item = link.outbox.get_nowait()
            delivered.append(item.kind if hasattr(item, "kind") else type(item).__name__)
            link.deliver_one(generation, start, item)
        self.assertIn("card", delivered)
        self.assertIn("photo", delivered)
        self.assertEqual(event.deliveries["feishu_card"].status, "accepted")
        self.assertEqual(event.deliveries["feishu_photo"].status, "accepted")
        self.assertEqual(link.output.send_photo.call_count, 1)
        code, entry = next(iter(link.event_cards.items()))
        self.assertEqual(entry["event"], event.id)
        # use the committed synthetic callback shape
        data = json.loads(Path("examples/feishu/auto-event-v1.json").read_text("utf8"))
        data["header"].update(event_id="evt_btn_1", create_time=str(self.now + 10))
        data["event"]["operator"]["open_id"] = "ou_test"
        data["event"]["context"]["open_message_id"] = entry["message_id"]
        value = data["event"]["action"]["value"]
        value.update(version="event-v1", command="我来处理", code=code, event=event.id)
        self.assertEqual(link.receive_button(data)["type"], "info")
        self.now += 10
        link.poll(commands, self.monitor, self.now)
        self.assertEqual(event.handled_at, self.now)
        self.assertTrue(any("登记处理人" in text for text in self.sent))
        # replay same callback event id is ignored
        count = len(self.sent)
        link.receive(data)
        self.now += 10
        link.poll(commands, self.monitor, self.now)
        self.assertEqual(len(self.sent), count)
        # Another valid action on the same bound event is processed.
        other = copy.deepcopy(data)
        other["header"].update(event_id="evt_btn_2", create_time=str(self.now + 10))
        other["event"]["action"]["value"]["command"] = "误报"
        self.assertEqual(link.receive_button(other)["type"], "info")
        self.now += 10
        link.poll(commands, self.monitor, self.now)
        self.assertEqual(event.conclusion, "误报")
        # Wrong actor or expired callback is rejected by full validation, without side effects.
        before = event.conclusion
        wrong = copy.deepcopy(other)
        wrong["header"].update(event_id="evt_btn_3", create_time=str(self.now + 10))
        wrong["event"]["operator"]["open_id"] = "ou_other"
        wrong["event"]["action"]["value"]["command"] = "已核实"
        link.receive(wrong)
        self.now += 10
        link.poll(commands, self.monitor, self.now)
        self.assertEqual(event.conclusion, before)
        old = copy.deepcopy(other)
        old["header"].update(event_id="evt_btn_4", create_time=str(self.now - 120000))
        link.receive(old)
        self.now += 10
        link.poll(commands, self.monitor, self.now)
        self.assertEqual(event.conclusion, before)
        # old card after reconnect has no binding
        link.event_cards.clear()
        self.assertIn("warning", link.receive_button({**data, "event": {
            **data["event"], "context": {**data["event"]["context"],
                                          "open_message_id": entry["message_id"]}}})["type"])

    def test_event_command_conclusion_review_and_status_no_autoclose(self):
        self.fire(now=self.now)
        event = self.active_event()
        for command, expected in (("查看状态", "状态"), ("我来处理", "登记处理人"),
                                  ("申请复查", "复查"), ("已核实", "人工结论")):
            self.monitor.handle_event_command(command, event.id, "ou_test", self.now + 5)
            self.assertTrue(any(expected in text for text in self.sent[-3:]))
        self.assertEqual(event.handled_by, "绑定用户")
        self.assertEqual(event.conclusion, "已核实")
        self.assertEqual(event.state, "active")
        self.assertTrue(any("待核实" in text for text in self.sent[-5:]))
        result = self.monitor.handle_event_command("停止播报", event.id, "ou_test", self.now + 6)
        self.assertEqual(result.action, "mute")
        self.assertIn("event_stopped", self.announcer.stopped)
        self.assertEqual(event.state, "active")
        self.assertEqual(event.conclusion, "已核实")

    def test_event_card_rejects_wrong_version_forwarded_and_old_message(self):
        link, update = self.bound_card()
        code = update.options["code"]
        entry = link.event_cards[code]
        data = json.loads(Path("examples/feishu/auto-event-v1.json").read_text("utf8"))
        data["header"].update(event_id="evt_reject_1", create_time=str(self.now + 10))
        data["event"]["operator"]["open_id"] = "ou_test"
        data["event"]["context"]["open_message_id"] = entry["message_id"]
        data["event"]["action"]["value"].update(version="event-v1", command="我来处理",
                                                code=code, event=update.event_id)
        wrong_version = copy.deepcopy(data)
        wrong_version["event"]["action"]["value"]["version"] = "event-v2"
        self.assertEqual(link.receive_button(wrong_version)["type"], "warning")
        forwarded = copy.deepcopy(data)
        forwarded["event"]["context"]["open_message_id"] = "om_other"
        self.assertEqual(link.receive_button(forwarded)["type"], "warning")
        old_message = copy.deepcopy(data)
        old_message["event"]["context"]["open_message_id"] = "om_old"
        self.assertEqual(link.receive_button(old_message)["type"], "warning")
        other_event = copy.deepcopy(data)
        other_event["event"]["action"]["value"]["event"] = "EV-00000000"
        self.assertEqual(link.receive_button(other_event)["type"], "warning")


class IncidentHistoryAndBackfillTests(AutoMonitorCase):
    def test_history_cards_click_patch_same_card_and_navigate(self):
        from tests.test_edge_remote import message as feishu_message
        self.now = 1_700_000_200_000
        for at, kind in ((self.now - 2000, "fire"), (self.now - 1000, "smoke")):
            sample = frame(at, hazards=(kind,))
            self.archive.observe(
                sample, now_ms=at, round_id="round-history", source="cam1",
                grant_version=1, armed=True, calibrated=True,
                allow_record=True, allow_images=False,
                people={"clear": True, "available": True, "person_candidate": False,
                        "boxes": (), "stable": 0, "obstructed": False, "frame_ok": True},
                scores={"fire_max": 0.8 if kind == "fire" else 0.0,
                        "smoke_max": 0.7 if kind == "smoke" else 0.0},
                fire_active=False, smoke_active=False,
                hazards_available=True, event_id=None)
        self.archive.flush()
        records = self.archive.recent_records(10)
        self.assertEqual([record["kind"] for record in records], ["smoke", "fire"])
        read_calls = self.read.call_count
        model_calls = list(self.model.calls)
        photo_calls = self.photos.call_count
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, reconnected_at=0)
        link.output.is_connected.return_value = True
        link.output.send_card.return_value = Receipt("accepted", "om_history_1")
        link.output.update_card.return_value = Receipt("accepted", "om_history_1")
        link.output.send_text.return_value = Receipt("accepted", "om_text")
        commands = Commands(CONFIG, ":memory:", 0)
        self.addCleanup(commands.db.close)
        self.monitor.menu = link.send
        link.receive(feishu_message("查看留证", at=self.now))
        link.poll(commands, self.monitor, self.now)
        first = link.outbox.get_nowait()[2]
        self.assertIsInstance(first, HistoryCard)
        self.assertFalse(first.patch)
        self.assertIn("本地留证 · 共 2 条", first.summary)
        self.assertNotIn("EV-", first.summary)
        self.assertNotIn("INC-", first.summary)
        labels = [button[0] for button in first.buttons]
        self.assertTrue(labels[0].startswith("1. "))
        self.assertTrue(labels[1].startswith("2. "))
        self.assertEqual(labels[-1], "返回状态")
        self.assertEqual(first.records, (records[0]["id"], records[1]["id"]))
        link.deliver_one(0, time.monotonic(), first)
        self.assertEqual(link.status_message_id, "om_history_1")
        self.assertIsNone(link.sent_menu)
        self.assertIsNotNone(link.sent_history)

        def callback(command, record, event_id, at):
            data = json.loads(
                Path("examples/feishu/edge-action-v3.json").read_text("utf8"))
            data["header"].update(event_id=event_id, create_time=str(at))
            data["event"]["context"]["open_message_id"] = link.sent_history.message_id
            data["event"]["action"]["value"].update(
                version="history-v1", command=command,
                code=link.sent_history.code, record=record)
            return data

        bad = callback("查看", "INC-00000000", "evt_h_bad", self.now + 5)
        self.assertEqual(link.receive_button(bad)["type"], "warning")
        link.receive(bad)
        link.poll(commands, self.monitor, self.now + 5)
        self.assertTrue(link.outbox.empty())
        forwarded = callback("查看", records[0]["id"], "evt_h_forward", self.now + 6)
        forwarded["event"]["context"]["open_message_id"] = "om_other"
        self.assertEqual(link.receive_button(forwarded)["type"], "warning")
        link.receive(forwarded)
        link.poll(commands, self.monitor, self.now + 6)
        self.assertTrue(link.outbox.empty())

        data = callback("查看", records[1]["id"], "evt_h_view", self.now + 10)
        self.assertEqual(link.receive_button(data)["type"], "info")
        link.poll(commands, self.monitor, self.now + 10)
        detail = link.outbox.get_nowait()[2]
        self.assertIsInstance(detail, HistoryCard)
        self.assertTrue(detail.patch)
        self.assertIn("留证详情", detail.summary)
        self.assertIn("首帧", detail.summary)
        self.assertNotIn(records[1]["id"], detail.summary)
        labels = [button[0] for button in detail.buttons]
        self.assertIn("上一条", labels)
        self.assertNotIn("下一条", labels)
        self.assertIn("返回列表", labels)
        self.assertIn("返回状态", labels)
        link.deliver_one(0, time.monotonic(), detail)
        self.assertEqual(link.output.send_card.call_count, 1)
        self.assertEqual(link.output.update_card.call_args.args[0], "om_history_1")
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 15)
        self.assertTrue(link.outbox.empty())

        data = callback("上一条", records[0]["id"], "evt_h_prev", self.now + 20)
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 20)
        previous = link.outbox.get_nowait()[2]
        self.assertIsInstance(previous, HistoryCard)
        self.assertTrue(previous.patch)
        self.assertIn("留证详情", previous.summary)
        labels = [button[0] for button in previous.buttons]
        self.assertIn("下一条", labels)
        self.assertNotIn("上一条", labels)
        link.deliver_one(0, time.monotonic(), previous)

        data = callback("返回列表", "", "evt_h_list", self.now + 30)
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 30)
        back = link.outbox.get_nowait()[2]
        self.assertIsInstance(back, HistoryCard)
        self.assertTrue(back.patch)
        self.assertIn("本地留证 · 共 2 条", back.summary)
        link.deliver_one(0, time.monotonic(), back)

        data = callback("返回状态", "", "evt_h_status", self.now + 40)
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 40)
        status = link.outbox.get_nowait()[2]
        self.assertIsInstance(status, Menu)
        self.assertTrue(status.patch)
        link.deliver_one(0, time.monotonic(), status)
        self.assertEqual(link.output.send_card.call_count, 1)
        self.assertGreaterEqual(link.output.update_card.call_count, 4)
        self.assertEqual(link.output.update_card.call_args.args[0], "om_history_1")
        self.assertIsNone(link.sent_history)
        self.assertEqual(self.read.call_count, read_calls)
        self.assertEqual(self.model.calls, model_calls)
        self.assertEqual(self.photos.call_count, photo_calls)

    def test_history_empty_single_and_missing_record_safe(self):
        self.now = 1_700_000_200_000
        cards = []
        self.monitor.menu = cards.append
        self.monitor.command("查看留证", self.now)
        empty = cards[-1]
        self.assertIsInstance(empty, HistoryCard)
        self.assertEqual(empty.summary, "本地留证：暂无记录。")
        self.assertEqual([button[0] for button in empty.buttons], ["返回状态"])
        sample = frame(self.now - 1000, hazards=("fire",))
        self.archive.observe(
            sample, now_ms=self.now - 1000, round_id="round-history",
            source="cam1", grant_version=1, armed=True, calibrated=True,
            allow_record=True, allow_images=False,
            people={"clear": True, "available": True, "person_candidate": False,
                    "boxes": (), "stable": 0, "obstructed": False, "frame_ok": True},
            scores={"fire_max": 0.8, "smoke_max": 0.0},
            fire_active=False, smoke_active=False,
            hazards_available=True, event_id=None)
        self.archive.flush()
        rid = self.archive.list_records()[0]["id"]
        self.monitor.command("查看留证", self.now + 1)
        one = cards[-1]
        self.assertIn("本地留证 · 共 1 条", one.summary)
        self.assertEqual(len(one.buttons), 2)
        self.assertTrue(one.buttons[0][0].startswith("1. "))
        self.monitor.handle_history_command("查看", rid, self.now + 2)
        detail = cards[-1]
        self.assertTrue(detail.patch)
        labels = [button[0] for button in detail.buttons]
        self.assertNotIn("上一条", labels)
        self.assertNotIn("下一条", labels)
        self.assertIn("返回列表", labels)
        self.assertIn("返回状态", labels)
        self.archive.clear_history()
        self.monitor.handle_history_command("查看", rid, self.now + 3)
        missing = cards[-1]
        self.assertIsInstance(missing, HistoryCard)
        self.assertIn("未找到该留证记录或已清空", missing.summary)
        self.assertIn("本地留证：暂无记录。", missing.summary)

    def test_history_patch_unknown_does_not_duplicate_card_and_failed_falls_back(self):
        from tests.test_edge_remote import message as feishu_message
        self.now = 1_700_000_200_000
        sample = frame(self.now - 1000, hazards=("fire",))
        self.archive.observe(
            sample, now_ms=self.now - 1000, round_id="round-history",
            source="cam1", grant_version=1, armed=True, calibrated=True,
            allow_record=True, allow_images=False,
            people={"clear": True, "available": True, "person_candidate": False,
                    "boxes": (), "stable": 0, "obstructed": False, "frame_ok": True},
            scores={"fire_max": 0.8, "smoke_max": 0.0},
            fire_active=False, smoke_active=False,
            hazards_available=True, event_id=None)
        self.archive.flush()
        rid = self.archive.list_records()[0]["id"]
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, reconnected_at=0)
        link.output.is_connected.return_value = True
        link.output.send_card.return_value = Receipt("accepted", "om_history_1")
        link.output.update_card.return_value = Receipt("unknown")
        link.output.send_text.return_value = Receipt("accepted", "om_text")
        commands = Commands(CONFIG, ":memory:", 0)
        self.addCleanup(commands.db.close)
        self.monitor.menu = link.send
        link.receive(feishu_message("查看留证", at=self.now))
        link.poll(commands, self.monitor, self.now)
        first = link.outbox.get_nowait()[2]
        link.deliver_one(0, time.monotonic(), first)
        self.assertEqual(link.output.send_card.call_count, 1)

        def callback(event_id, at):
            data = json.loads(
                Path("examples/feishu/edge-action-v3.json").read_text("utf8"))
            data["header"].update(event_id=event_id, create_time=str(at))
            data["event"]["context"]["open_message_id"] = link.sent_history.message_id
            data["event"]["action"]["value"].update(
                version="history-v1", command="查看",
                code=link.sent_history.code, record=rid)
            return data

        data = callback("evt_h_unknown", self.now + 10)
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 10)
        detail = link.outbox.get_nowait()[2]
        link.deliver_one(0, time.monotonic(), detail)
        self.assertEqual(link.output.send_card.call_count, 1)
        self.assertEqual(link.output.send_text.call_count, 1)
        self.assertIn("刷新未确认", link.output.send_text.call_args.args[1])
        self.assertEqual(link.status_message_id, "om_history_1")
        self.assertEqual(link.sent_history.message_id, "om_history_1")

        link.output.update_card.return_value = Receipt("failed")
        link.output.send_card.return_value = Receipt("accepted", "om_history_2")
        data = callback("evt_h_failed", self.now + 20)
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 20)
        detail = link.outbox.get_nowait()[2]
        link.deliver_one(0, time.monotonic(), detail)
        self.assertEqual(link.output.send_card.call_count, 2)
        self.assertEqual(link.status_message_id, "om_history_2")
        self.assertEqual(link.sent_history.message_id, "om_history_2")

    def test_fire_voice_repeats_twice_while_active_and_stops_on_recovery(self):
        self.auto(capture=True, voice=True)
        self.fire(now=self.now)
        event = self.active_event()
        self.assertEqual(len(self.announcer.announced), 1)
        for _ in range(2):
            self.now += 5000
            self.feed(frame(self.now, hazards=("fire",)))
        self.assertEqual(len(self.announcer.announced), 3)
        self.assertEqual(self.announcer.announced[0], (event.id, "fire"))
        self.assertTrue(self.announcer.announced[1][0].startswith(event.id + "#r1"))
        self.assertTrue(self.announcer.announced[2][0].startswith(event.id + "#r2"))
        self.now += 5000
        self.feed(frame(self.now, hazards=("fire",)))
        self.assertEqual(len(self.announcer.announced), 3)

    def test_smoke_voice_announces_and_repeats_while_gate_active(self):
        self.auto(capture=True, voice=True)
        self.watch.gates["smoke"].active = True
        self.watch.events_override = ("smoke",)
        self.feed(frame(self.now, hazards=("smoke",)))
        self.assertEqual(len(self.announcer.announced), 1)
        self.assertEqual(self.announcer.announced[0][1], "smoke")
        self.now += 5000
        self.feed(frame(self.now, hazards=("smoke",)))
        self.assertEqual(len(self.announcer.announced), 2)
        self.assertEqual(self.announcer.announced[1][1], "smoke")
        self.watch.gates["smoke"].active = False
        self.now += 5000
        self.feed(frame(self.now, hazards=("smoke",)))
        self.assertEqual(len(self.announcer.announced), 2)

    def test_text_status_creates_new_card_and_card_button_patches_original(self):
        from tests.test_edge_remote import message as feishu_message
        self.now = 1_700_000_400_000
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, reconnected_at=0)
        link.output.is_connected.return_value = True
        link.output.send_card.side_effect = [Receipt("accepted", "om_1"),
                                             Receipt("accepted", "om_2")]
        link.output.update_card.return_value = Receipt("accepted", "om_2")
        link.output.send_text.return_value = Receipt("accepted", "om_text")
        commands = Commands(CONFIG, ":memory:", 0)
        self.addCleanup(commands.db.close)
        self.monitor.menu = link.send
        link.receive(feishu_message("状态", at=self.now))
        link.poll(commands, self.monitor, self.now)
        first = link.outbox.get_nowait()[2]
        self.assertIsInstance(first, Menu)
        self.assertFalse(first.patch)
        link.deliver_one(0, time.monotonic(), first)
        self.assertEqual(link.status_message_id, "om_1")
        link.receive(feishu_message("状态", at=self.now + 1000))
        link.poll(commands, self.monitor, self.now + 1000)
        second = link.outbox.get_nowait()[2]
        self.assertIsInstance(second, Menu)
        self.assertFalse(second.patch)
        link.deliver_one(0, time.monotonic(), second)
        self.assertEqual(link.output.send_card.call_count, 2)
        self.assertEqual(link.status_message_id, "om_2")
        link.output.update_card.assert_not_called()
        data = json.loads(Path("examples/feishu/edge-action-v3.json").read_text("utf8"))
        data["header"].update(event_id="evt_more_1", create_time=str(self.now + 2000))
        data["event"]["context"]["open_message_id"] = link.sent_menu.message_id
        data["event"]["action"]["value"].update(
            version="edge-v3", command="更多", code=link.sent_menu.code)
        link.receive(data)
        link.poll(commands, self.monitor, self.now + 2000)
        third = link.outbox.get_nowait()[2]
        self.assertIsInstance(third, Menu)
        self.assertTrue(third.patch)
        link.deliver_one(0, time.monotonic(), third)
        self.assertEqual(link.output.send_card.call_count, 2)
        self.assertEqual(link.output.update_card.call_args.args[0], "om_2")

    def test_history_view_and_clear_never_capture_send_or_call_model(self):
        self.now = 1_700_000_200_000
        self.auto(capture=True, feishu=True, record=True)
        self.fire(now=self.now)
        event = self.active_event()
        self.archive.flush()
        records = self.archive.list_records()
        self.assertEqual(len(records), 1)
        rid = records[0]["id"]
        self.assertEqual(records[0]["missing_reason"], "images_not_authorized")
        read_calls = self.read.call_count
        model_calls = list(self.model.calls)
        photo_calls = self.photos.call_count
        notice_count = len(self.notices)
        sent_before = len(self.sent)
        for text in ("查看留证", "留证详情 1", f"留证详情 {rid}"):
            self.monitor.command(text, self.now + 10)
        output = "\n".join(self.sent[sent_before:])
        self.assertIn("本地留证", output)
        self.assertIn("首帧", output)
        self.assertIn("缺图：未授权本地留图", output)
        self.assertNotIn(rid, output)
        self.assertNotIn("EV-", output)
        self.assertNotIn(str(self.archive.folder), output)
        self.assertNotIn("first.jpg", output)
        self.assertEqual(self.read.call_count, read_calls)
        self.assertEqual(self.model.calls, model_calls)
        self.assertEqual(self.photos.call_count, photo_calls)
        self.assertEqual(len(self.notices), notice_count)
        self.assertEqual(event.state, "active")
        before_retain = (self.monitor.auto_policy.record,
                         self.monitor.auto_policy.retain_images)
        self.monitor.command("清空本地留证", self.now + 20)
        self.assertIn("已清空本地留证", self.sent[-1])
        self.assertIn("不改变留图或自动外发授权", self.sent[-1])
        self.assertEqual(self.archive.list_records(), [])
        self.assertEqual((self.monitor.auto_policy.record,
                          self.monitor.auto_policy.retain_images), before_retain)
        self.feed(frame(self.now + 100))
        self.archive.flush()
        self.assertEqual(self.archive.list_records(), [])

    def test_delivery_backfill_human_and_recovered_card_update(self):
        self.now = 1_700_000_300_000
        self.auto(capture=True, feishu=True, map=True, voice=True,
                  record=True, retain_images=True)
        for at in (self.now - 1500, self.now - 1000, self.now - 500):
            self.feed(frame(at), now=at)
        self.now += 500
        self.fire(now=self.now)
        event = self.active_event()
        link = Link(CONFIG["chat_id"])
        link.output = Mock(disconnects=0, is_connected=lambda: True)
        link.output.send_card.return_value = Receipt("accepted", "om_event_1")
        link.output.send_photo.return_value = Receipt("accepted", "om_photo_1")
        link.output.send_text.return_value = Receipt("accepted", "om_text_1")
        for item in list(self.notices):
            if item.kind in ("card", "photo"):
                link.deliver_one(0, time.monotonic(), item)
        self.now += 100
        self.monitor.step(lambda: self.now)
        self.assertTrue(self.model.started.wait(1))
        self.monitor._auto_job["worker"].join(2)
        self.now += 100
        self.read_value = frame(self.now)
        self.monitor.step(lambda: self.now)
        self.assertEqual(event.deliveries["map_analysis"].status, "accepted")
        self.archive.flush()
        record = self.archive.list_records()[0]
        self.assertEqual(record["id"], self.archive._by_event[event.id])
        self.assertEqual(record["deliveries"]["record"], "written")
        self.assertEqual(record["deliveries"]["feishu_card"], "accepted")
        self.assertEqual(record["deliveries"]["feishu_photo"], "accepted")
        self.assertEqual(record["deliveries"]["map_analysis"], "returned")
        self.assertEqual(record["deliveries"]["voice"], "played")
        detail = record_detail_text(record)
        self.assertIn("通知：平台已受理", detail)
        self.assertIn("飞书图片：平台已受理", detail)
        self.assertIn("模型：已返回", detail)
        self.assertNotIn("用户已确认", detail)
        self.monitor.handle_event_command("我来处理", event.id, "ou_test", self.now + 5)
        self.monitor.handle_event_command("已核实", event.id, "ou_test", self.now + 6)
        self.archive.flush()
        record = self.archive.find_record(record["id"])
        self.assertEqual([item["action"] for item in record["human_actions"]],
                         ["我来处理", "已核实"])
        self.assertEqual(record["human_actions"][0]["at_ms"], self.now + 5)
        self.assertNotIn("ou_test", json.dumps(record, ensure_ascii=False))
        self.assertIn("人工登记：已核实", record_markers(record))
        self.assertEqual(event.state, "active")
        start = self.now + 100
        for i in range(8):
            self.now = start + i * 1000
            self.feed(frame(self.now))
        self.archive.flush()
        record = self.archive.find_record(record["id"])
        self.assertEqual(record["state"], "recovered")
        self.assertTrue(record["comparison"]["reliable"])
        updates = [n for n in self.event_notices(event.id, "card")
                   if n.options.get("update")]
        self.assertTrue(updates)
        self.assertTrue(any("已消退" in str(n.payload) for n in updates))
        self.assertTrue(any("不自动解除预警" in str(n.payload) for n in updates))
        self.assertEqual(event.state, "recovered")
        self.assertNotEqual(event.state, "closed")


if __name__ == "__main__":
    unittest.main()

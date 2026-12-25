"""Offline M2/M5 tests for automatic-inspection events and event-v1 cards."""
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from board.edge.auto_events import (
    ANALYSIS_CANDIDATES,
    AutoEvents,
    AutoNotice,
    DELIVERY_CHANNELS,
    channels,
    event_analysis_text,
    event_recapture_text,
    event_status_card,
    event_summary,
)
from board.edge.auto_policy import AutoPolicy
from board.edge.permissions import Policy
from spiderman.notifications.feishu_scope import Scope
from spiderman.notifications.watch_card import (
    EVENT_ACTIONS,
    EVENT_VERSION,
    HISTORY_ACTIONS,
    HISTORY_VERSION,
    event_card,
    history_card,
    private_action,
    private_control,
    private_event_control,
    private_history_control,
    watch_card,
)


JPEG = b"\xff\xd8\xff\xe0synthetic-full-panorama\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xe0synthetic-recapture-frame\xff\xd9"


class FakeClock:
    def __init__(self, now=100000):
        self.now = now

    def wall(self):
        return self.now / 1000.0

    def mono(self):
        return self.now / 1000.0


def frame_sample(clock, *, observed=None, source="cam1", task=None, evidence=None,
                 jpeg=JPEG, clear=True, boxes=(), people_available=True,
                 person_candidate=False, stable_people=0, **extra):
    if observed is None:
        observed = clock.now - 100
    if task is None:
        task = "task-" + str(self_or_seq(clock, "task"))
    if evidence is None:
        evidence = "evid-" + str(self_or_seq(clock, "evidence"))
    frame = SimpleNamespace(source_id=source, observed_at_ms=observed,
                            task_id=task, evidence_id=evidence)
    values = dict(frame=frame, jpeg=jpeg, clear=clear, boxes=boxes,
                  people_available=people_available,
                  person_candidate=person_candidate,
                  stable_people=stable_people)
    values.update(extra)
    return SimpleNamespace(**values)


def self_or_seq(clock, name):
    counts = getattr(clock, "_counts", None)
    if counts is None:
        counts = {"task": 0, "evidence": 0}
        clock._counts = counts
    counts[name] += 1
    return counts[name]


def safe_people(**overrides):
    value = {"clear": True, "available": True, "person_candidate": False,
             "boxes": (), "stable": 0, "frame_ok": True, "source_ok": True}
    value.update(overrides)
    return value


class AutoEventTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.events = AutoEvents("cam1", clock=self.clock.mono,
                                 wall_clock=self.clock.wall)
        self.binding = dict(
            app_id="cli_example", tenant_key="test", max_age_ms=60000,
            scope=Scope("ou_test", "oc_test", "p2p", "edge", "watch"),
        )

    def open_fire(self, events=None, *, observed=None, people_clear=True, **kwargs):
        events = events or self.events
        if observed is None:
            observed = self.clock.now - 100
        sample = frame_sample(self.clock, observed=observed, **kwargs)
        return events.open_event("fire", sample, people_clear=people_clear)

    def open_event(self, **kwargs):
        event, reason = self.open_fire(**kwargs)
        self.assertIsNotNone(event, reason)
        self.assertEqual(reason, "ok")
        return event

    def record_analysis(self, event, candidate, evidence, uncertainty="",
                        extra=()):
        notice = self.events.notice_analysis(
            event.id, self.clock.now, lambda: True)
        self.assertIsNotNone(notice)
        result = {"candidate": candidate, "evidence": list(evidence),
                  "uncertainty": uncertainty}
        if extra:
            result["extra_uncertainty"] = list(extra)
        self.assertTrue(self.events.record_analysis(
            event.id, result, attempt=notice.options["attempt"],
            now_ms=self.clock.now))
        return event.analysis

    def test_screen_candidate_requires_visible_screen_evidence(self):
        event = self.open_event()
        analysis = self.record_analysis(
            event, "疑似屏幕内容", ("可见发光区域",), "")
        self.assertEqual(analysis["candidate"], "无法判断")
        self.assertIn("依据不足", analysis["extra_uncertainty"])
        self.assertEqual(event.state, "active")

    def test_screen_candidate_with_conflicting_or_unclear_evidence_is_unknown(self):
        cases = (
            dict(candidate="疑似屏幕内容",
                 evidence=("可见显示器边框", "证据冲突"), uncertainty=""),
            dict(candidate="疑似屏幕内容",
                 evidence=("可见显示器边框",), uncertainty="证据冲突"),
            dict(candidate="疑似屏幕内容",
                 evidence=("可见显示器边框",), uncertainty="画面不清晰"),
            dict(candidate="疑似屏幕内容",
                 evidence=("可见显示器边框",), uncertainty="无法判断来源"),
            dict(candidate="疑似屏幕内容",
                 evidence=("可见显示器边框", "无可见屏幕依据"), uncertainty=""),
        )
        for index, case in enumerate(cases):
            with self.subTest(case=index):
                clock = FakeClock(200000 + index * 10000)
                events = AutoEvents("cam1", wall_clock=clock.wall,
                                    clock=clock.mono)
                event, _ = events.open_event(
                    "fire", frame_sample(clock, task=f"t-screen-{index}",
                                         evidence=f"e-screen-{index}"),
                    people_clear=True)
                notice = events.notice_analysis(event.id, clock.now, lambda: True)
                self.assertTrue(events.record_analysis(
                    event.id, dict(case), attempt=notice.options["attempt"],
                    now_ms=clock.now))
                self.assertEqual(event.analysis["candidate"], "无法判断")
                self.assertIn("依据不足",
                              event.analysis["extra_uncertainty"] +
                              (event.analysis["uncertainty"],))
                text = event_summary(event)
                self.assertIn("无法判断", text)
                self.assertIn("待核实", text)
                for claim in ("已安全", "确认安全", "已解除", "已结案"):
                    self.assertNotIn(claim, text)

    def test_scene_fire_keeps_warning_even_with_uncertainty(self):
        event = self.open_event()
        analysis = self.record_analysis(
            event, "疑似现场火焰", ("可见发光区域",), "画面不清晰")
        self.assertEqual(analysis["candidate"], "疑似现场火焰")
        self.assertIn("画面不清晰", analysis["uncertainty"])
        self.assertEqual(event.state, "active")
        text = event_summary(event)
        self.assertIn("疑似现场火焰", text)
        self.assertIn("不会自动解除预警", text)

    def test_no_flame_with_unclear_or_conflicting_evidence_is_unknown(self):
        cases = (
            dict(uncertainty="画面不清晰", evidence=("无可见发光区域",)),
            dict(uncertainty="证据冲突", evidence=("无可见发光区域",)),
            dict(uncertainty="无法判断来源", evidence=("无可见发光区域",)),
            dict(uncertainty="依据不足", evidence=()),
        )
        for index, case in enumerate(cases):
            with self.subTest(case=index):
                clock = FakeClock(300000 + index * 10000)
                events = AutoEvents("cam1", wall_clock=clock.wall,
                                    clock=clock.mono)
                event, _ = events.open_event(
                    "fire", frame_sample(clock, task=f"t-none-{index}",
                                         evidence=f"e-none-{index}"),
                    people_clear=True)
                notice = events.notice_analysis(event.id, clock.now, lambda: True)
                self.assertTrue(events.record_analysis(
                    event.id, dict(candidate="未见明确火焰", **case),
                    attempt=notice.options["attempt"], now_ms=clock.now))
                self.assertEqual(event.analysis["candidate"], "无法判断")
                self.assertIn("待核实", event_summary(event))

    def test_unique_id_dedupe_and_reset(self):
        event = self.open_event()
        self.assertRegex(event.id, r"^EV-[0-9a-f]{8}$")
        self.assertEqual(event.kind, "fire")
        self.assertEqual(event.source, "cam1")
        self.assertEqual(event.round_id, self.events.round_id)
        again, reason = self.open_fire()
        self.assertIsNone(again)
        self.assertEqual(reason, "duplicate_active")
        # Re-running the same active frame or recalibrating by retrying the
        # detector does not clear the active-kind dedupe.
        again, reason = self.open_fire(observed=self.clock.now - 50)
        self.assertIsNone(again)
        self.assertEqual(reason, "duplicate_active")
        smoke_event = frame_sample(self.clock)
        smoke, reason = self.events.open_event("smoke", smoke_event, people_clear=True)
        self.assertIsNone(smoke)
        self.assertEqual(reason, "unsupported_kind")
        old_id, old_round = event.id, self.events.round_id
        new_round = self.events.reset()
        self.assertNotEqual(new_round, old_round)
        self.assertEqual(self.events.active(), ())
        self.assertIsNone(self.events.get(old_id))
        self.assertEqual(self.events.snapshot(), [])
        late = self.events.handle_event(old_id, "我来处理", "ou_test", self.clock.now)
        self.assertFalse(late.ok)
        second = self.open_event()
        self.assertNotEqual(second.id, old_id)
        self.assertEqual(second.round_id, new_round)

    def test_snapshot_keeps_latest_ten_summaries_without_jpeg(self):
        ids = []
        base = self.clock.now
        for i in range(12):
            self.clock.now = base + i * 10000
            event = self.open_event(observed=self.clock.now - 100,
                                    task=f"task-snap-{i}",
                                    evidence=f"evid-snap-{i}",
                                    jpeg=b"\xff\xd8\xff\xe0" + str(i).encode() + b"\xff\xd9")
            ids.append(event.id)
            self.assertTrue(self.events.recover(event.id, self.clock.now - 50))
        snap = self.events.snapshot()
        self.assertEqual(len(snap), 10)
        self.assertEqual([item["id"] for item in snap], ids[-10:])
        encoded = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("synthetic-full-panorama", encoded)
        self.assertNotIn("jpeg", encoded.lower())
        for item in snap:
            self.assertNotIn("photo", item)
            self.assertNotIn("recapture_photo", item)
            self.assertTrue(item["photo_available"])
        def no_bytes(value):
            if isinstance(value, dict):
                return all(no_bytes(k) and no_bytes(v) for k, v in value.items())
            if isinstance(value, (list, tuple)):
                return all(no_bytes(v) for v in value)
            return not isinstance(value, (bytes, bytearray))
        self.assertTrue(no_bytes(snap))

    def test_open_rejections_and_text_only_alert_route(self):
        cases = [
            (dict(source="other"), "source_mismatch"),
            (dict(source_ok=False), "source_mismatch"),
            (dict(observed=self.clock.now - 2001), "frame_stale"),
            (dict(observed=self.clock.now + 1), "frame_time_future"),
            (dict(jpeg=b"not-a-jpeg"), "invalid_jpeg"),
            (dict(clear=False), "people_not_clear"),
            (dict(people_available=False), "people_detection_unavailable"),
            (dict(person_candidate=True), "person_candidate"),
            (dict(boxes=((1, 2, 3, 4),)), "people_present"),
            (dict(stable_people=1), "stable_people_not_zero"),
            (dict(task=""), "invalid_evidence"),
            (dict(evidence=""), "invalid_evidence"),
        ]
        for index, (overrides, expected) in enumerate(cases):
            with self.subTest(index=index, expected=expected):
                clock = FakeClock()
                events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
                build = {"task": f"task-reject-{index}",
                         "evidence": f"evid-reject-{index}"}
                build.update({k: v for k, v in overrides.items()
                              if k != "source_ok"})
                sample = frame_sample(clock, **build)
                source_ok = overrides.get("source_ok", True)
                event, reason = events.open_event(
                    "fire", sample, people_clear=overrides.get("clear", True),
                    people_available=overrides.get("people_available", True),
                    person_candidate=overrides.get("person_candidate", False),
                    source_ok=source_ok,
                    stable_people=overrides.get("stable_people", 0),
                )
                self.assertIsNone(event)
                self.assertEqual(reason, expected)
                self.assertEqual(events.snapshot(), [])
        # A rejected photo does not remove the text-only warning route.
        mixed = frame_sample(self.clock, clear=False, boxes=((1, 2, 3, 4),),
                             task="task-mixed", evidence="evid-mixed")
        event, reason = self.events.open_event("fire", mixed, people_clear=False)
        self.assertIsNone(event)
        self.assertEqual(reason, "people_present")
        text_event, reason = self.events.open_text_event(
            "fire", mixed, reason=reason, observed_ms=self.clock.now - 100)
        self.assertEqual(reason, "ok")
        self.assertIsNotNone(text_event)
        self.assertIsNone(text_event.photo)
        self.assertEqual(text_event.capture_reason, "people_present")
        duplicate, reason = self.events.open_text_event("fire", mixed)
        self.assertIsNone(duplicate)
        self.assertEqual(reason, "duplicate_active")
        self.assertIsNone(self.events.take_photo(
            text_event.id, self.clock.now, lambda: True)[0])
        notice = self.events.notice_text(text_event.id, permitted=lambda: True)
        self.assertIsNotNone(notice)
        self.assertIn("疑似火焰", notice.payload)
        self.assertIn("待核实", notice.payload)

    def test_frame_age_zero_and_two_second_boundaries(self):
        for observed, expected in ((self.clock.now, "ok"),
                                   (self.clock.now - 2000, "ok"),
                                   (self.clock.now - 2001, "frame_stale"),
                                   (self.clock.now + 1, "frame_time_future")):
            with self.subTest(observed=observed):
                clock = FakeClock()
                events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
                sample = frame_sample(clock, observed=observed,
                                      task=f"t-bound-{observed}",
                                      evidence=f"e-bound-{observed}")
                event, reason = events.open_event("fire", sample, people_clear=True)
                if expected == "ok":
                    self.assertIsNotNone(event)
                    self.assertEqual(reason, "ok")
                    self.assertTrue(events.take_photo(
                        event.id, clock.now, lambda: True)[0])
                else:
                    self.assertIsNone(event)
                    self.assertEqual(reason, expected)
        # take_photo checks the original observed time, not the call time of day.
        for now_ms, expected in ((99999, "frame_time_future"), (100000, "ok"),
                                 (102000, "ok"), (102001, "frame_stale")):
            with self.subTest(take_at=now_ms):
                clock = FakeClock(100000)
                events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
                event, _ = events.open_event(
                    "fire", frame_sample(clock, observed=100000,
                                         task=f"t-take-{now_ms}",
                                         evidence=f"e-take-{now_ms}"),
                    people_clear=True,
                )
                jpeg, reason = events.take_photo(event.id, now_ms, lambda: True)
                if expected == "ok":
                    self.assertEqual(jpeg, JPEG)
                    self.assertEqual(reason, "ok")
                else:
                    self.assertIsNone(jpeg)
                    self.assertEqual(reason, expected)

    def _channel_args(self, event, auto, access=None, **overrides):
        values = dict(policy=auto, access_policy=access or Policy(("回图",)),
                      armed=True, online=True, map_key_available=True,
                      now_ms=self.clock.now, people_state=safe_people(),
                      other_task=False)
        values.update(overrides)
        return channels(event, **values)

    def test_channel_authorization_combinations_are_independent(self):
        event = self.open_event()
        default = self._channel_args(event, AutoPolicy())
        for name in ("capture", "feishu", "map", "recapture", "recapture_map", "voice"):
            self.assertFalse(default[name][0], name)
        self.assertEqual(default["capture"][1], "capture_not_granted")
        # Old access grants alone never synthesize automatic grants.
        legacy = Policy(("回图", "连线", "喊话"), legacy=True)
        old = self._channel_args(event, AutoPolicy(), access=legacy)
        for name in ("capture", "feishu", "map", "recapture", "recapture_map", "voice"):
            self.assertFalse(old[name][0], name)

        only_feishu = self._channel_args(
            event, AutoPolicy(capture=True, feishu=True),
            access=Policy(("回图",)), map_key_available=False)
        self.assertTrue(only_feishu["capture"][0])
        self.assertTrue(only_feishu["feishu"][0])
        self.assertFalse(only_feishu["map"][0])
        self.assertFalse(only_feishu["voice"][0])

        only_map = self._channel_args(
            event, AutoPolicy(capture=True, map=True), access=Policy())
        self.assertTrue(only_map["map"][0])
        self.assertFalse(only_map["feishu"][0])
        self.assertEqual(only_map["feishu"][1], "feishu_not_granted_or_paused")
        self.assertTrue(only_map["capture"][0])

        both = self._channel_args(
            event, AutoPolicy(capture=True, feishu=True, map=True),
            access=Policy(("回图",)))
        self.assertTrue(both["feishu"][0])
        self.assertTrue(both["map"][0])
        missing_photo_grant = self._channel_args(
            event, AutoPolicy(capture=True, feishu=True), access=Policy())
        self.assertFalse(missing_photo_grant["feishu"][0])
        self.assertEqual(missing_photo_grant["feishu"][1], "photo_permission_missing")

    def test_privacy_armed_online_key_other_task_and_frame_gates(self):
        event = self.open_event()
        full = AutoPolicy(capture=True, feishu=True, map=True, voice=True)
        privacy = self._channel_args(
            event, full, access=Policy(("回图",), privacy=True))
        for name in ("capture", "feishu", "map", "recapture", "recapture_map", "voice"):
            self.assertFalse(privacy[name][0])
            self.assertEqual(privacy[name][1], "privacy")
        disarmed = self._channel_args(event, full, armed=False)
        for name in ("capture", "feishu", "map", "recapture", "recapture_map", "voice"):
            self.assertFalse(disarmed[name][0])
            self.assertEqual(disarmed[name][1], "not_armed")
        offline = self._channel_args(event, full, online=False)
        self.assertFalse(offline["feishu"][0])
        self.assertEqual(offline["feishu"][1], "offline")
        self.assertFalse(offline["map"][0])
        self.assertEqual(offline["map"][1], "offline")
        self.assertFalse(offline["voice"][0])
        self.assertEqual(offline["voice"][1], "offline")
        self.assertTrue(offline["capture"][0])
        no_key = self._channel_args(event, full, map_key_available=False)
        self.assertFalse(no_key["map"][0])
        self.assertEqual(no_key["map"][1], "map_key_missing")
        self.assertTrue(no_key["feishu"][0])
        other_task = self._channel_args(event, full, other_task=True)
        self.assertFalse(other_task["map"][0])
        self.assertEqual(other_task["map"][1], "other_task_active")
        self.assertTrue(other_task["feishu"][0])
        stale = self._channel_args(event, full, now_ms=event.observed_ms + 2001)
        self.assertFalse(stale["feishu"][0])
        self.assertEqual(stale["feishu"][1], "frame_stale")
        self.assertFalse(stale["map"][0])
        self.assertEqual(stale["map"][1], "frame_stale")
        self.assertTrue(self._channel_args(
            event, full, now_ms=event.observed_ms + 2000)["feishu"][0])
        future = self._channel_args(event, full, now_ms=event.observed_ms - 1)
        self.assertEqual(future["feishu"][1], "frame_time_future")
        # Released image bytes close both image routes.
        self.assertTrue(self.events.release_photo(event.id))
        released = self._channel_args(event, full)
        self.assertFalse(released["feishu"][0])
        self.assertFalse(released["map"][0])
        self.assertEqual(released["feishu"][1], "no_event_photo")

    def test_phone_pause_bits_only_tighten_existing_grants(self):
        event = self.open_event()
        full = AutoPolicy(capture=True, feishu=True, map=True, recapture=True,
                          recapture_map=True, voice=True)
        paused = full.remote_outgoing(True)
        decisions = self._channel_args(event, paused)
        self.assertTrue(decisions["capture"][0])
        self.assertFalse(decisions["feishu"][0])
        self.assertFalse(decisions["map"][0])
        self.assertFalse(decisions["recapture"][0])
        self.assertFalse(decisions["recapture_map"][0])
        self.assertTrue(decisions["voice"][0])
        voice_paused = paused.remote_voice(True)
        self.assertFalse(self._channel_args(event, voice_paused)["voice"][0])
        # Resuming only restores the original grant, never adds capture or
        # turns a previously missing grant into a new one.
        narrow = AutoPolicy(feishu=True, map=True, voice=True)
        self.assertEqual(narrow.remote_outgoing(False), narrow)
        self.assertEqual(narrow.remote_voice(False), narrow)
        self.assertFalse(self._channel_args(event, narrow)["feishu"][0])
        self.assertFalse(self._channel_args(event, narrow)["map"][0])
        self.assertTrue(self._channel_args(event, narrow)["voice"][0])
        local_off = full.local(capture=False)
        self.assertFalse(self._channel_args(
            event, local_off, access=Policy(("回图",)))["capture"][0])

    def test_people_states_block_images_and_model_but_keep_text_and_voice(self):
        event = self.open_event()
        auto = AutoPolicy(capture=True, feishu=True, map=True, voice=True)
        cases = [
            ({"clear": False, "available": True, "boxes": ()}, "people_not_clear"),
            ({"clear": True, "available": True, "person_candidate": True},
             "person_candidate"),
            ({"clear": True, "available": True, "boxes": ((1, 2, 3, 4),)},
             "people_present"),
            ({"clear": True, "available": True, "stable": 1},
             "stable_people_not_zero"),
            ({"clear": True, "available": False},
             "people_detection_unavailable"),
            ({"clear": True, "frame_ok": False}, "frame_mismatch"),
            ({"clear": True, "source_ok": False}, "source_mismatch"),
            ({"clear": True, "obstructed": True}, "occluded"),
        ]
        for state, reason in cases:
            with self.subTest(reason=reason):
                decisions = self._channel_args(event, auto, people_state=state)
                self.assertFalse(decisions["feishu"][0])
                self.assertFalse(decisions["map"][0])
                self.assertEqual(decisions["feishu"][1], reason)
                self.assertEqual(decisions["map"][1], reason)
                self.assertTrue(decisions["capture"][0])
                self.assertTrue(decisions["voice"][0])
        unknown = self._channel_args(event, auto, people_state={})
        self.assertEqual(unknown["feishu"][1], "people_unknown")
        self.assertEqual(unknown["map"][1], "people_unknown")
        # Mixed person + fire still has a text warning/card route.
        mixed_clock = FakeClock(120000)
        mixed_events = AutoEvents("cam1", wall_clock=mixed_clock.wall,
                                  clock=mixed_clock.mono)
        mixed = frame_sample(mixed_clock, clear=False, person_candidate=True,
                             task="t-person-text", evidence="e-person-text")
        text_event, reason = mixed_events.open_text_event(
            "fire", mixed, reason="person_candidate")
        self.assertEqual(reason, "ok")
        notice = mixed_events.notice_text(text_event.id, permitted=lambda: True)
        self.assertIsNotNone(notice)
        self.assertIn("待核实", notice.payload)
        self.assertIsNone(mixed_events.notice_photo(
            text_event.id, self.clock.now, lambda: True))

    def test_people_also_block_recapture_channels(self):
        event = self.open_event()
        self.assertTrue(self.events.recover(event.id, self.clock.now - 50))
        full = AutoPolicy(capture=True, feishu=True, map=True, recapture=True,
                          recapture_map=True, voice=True)
        blocked = self._channel_args(
            event, full, people_state={"clear": True, "available": True,
                                       "person_candidate": True})
        self.assertFalse(blocked["recapture"][0])
        self.assertEqual(blocked["recapture"][1], "person_candidate")
        self.assertFalse(blocked["recapture_map"][0])
        self.assertEqual(blocked["recapture_map"][1], "person_candidate")
        self.assertTrue(blocked["voice"][0])
        allowed = self._channel_args(
            event, full, now_ms=self.clock.now,
            people_state=safe_people())
        self.assertTrue(allowed["recapture"][0])
        self.assertTrue(allowed["recapture_map"][0])

    def test_original_photo_independent_claims_no_retry_and_release(self):
        event = self.open_event(observed=self.clock.now - 100)
        first, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="feishu")
        self.assertEqual(first, JPEG)
        self.assertEqual(reason, "ok")
        # The other route can claim the same single copy concurrently.
        second, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="map")
        self.assertIs(second, first)
        self.assertEqual(reason, "ok")
        # Each route is at-most-once.
        none, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="feishu")
        self.assertIsNone(none)
        self.assertEqual(reason, "photo_already_taken")
        token_fe = self.events.delivery_token(event.id, "feishu_photo")
        token_map = self.events.delivery_token(event.id, "map_analysis")
        self.assertTrue(token_fe and token_map and token_fe != token_map)
        self.assertFalse(self.events.mark_delivery(
            event.id, "feishu_photo", "accepted", attempt="wrong-token"))
        state = self.events.get(event.id)
        self.assertEqual(state.deliveries["feishu_photo"].status, "pending")
        self.assertEqual(state.deliveries["map_analysis"].status, "pending")
        self.assertTrue(self.events.mark_delivery(
            event.id, "feishu_photo", "accepted", "platform_ok",
            at=self.clock.now + 10, attempt=token_fe))
        self.assertEqual(state.deliveries["feishu_photo"].status, "accepted")
        self.assertEqual(state.deliveries["map_analysis"].status, "pending")
        self.assertIsNone(state.deliveries["feishu_photo"].confirmed_at)
        self.assertIsNotNone(state.photo)  # map still pending/terminal not reached
        self.assertTrue(self.events.mark_user_confirmed(
            event.id, "feishu_photo", at=self.clock.now + 20))
        self.assertEqual(state.deliveries["feishu_photo"].confirmed_at,
                         self.clock.now + 20)
        self.assertTrue(self.events.mark_delivery(
            event.id, "map_analysis", "unknown", "timeout",
            at=self.clock.now + 30, attempt=token_map))
        # Both image destinations are terminal: the single JPEG is gone.
        self.assertIsNone(state.photo)
        none, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="feishu")
        self.assertIsNone(none)
        self.assertIn(reason, ("no_event_photo", "photo_already_taken"))
        # Stale/duplicate terminal callbacks cannot overwrite the result.
        self.assertFalse(self.events.mark_delivery(
            event.id, "feishu_photo", "failed", attempt=token_fe))
        self.assertFalse(self.events.mark_delivery(
            event.id, "map_analysis", "accepted", attempt=token_map))
        self.assertEqual(state.deliveries["feishu_photo"].status, "accepted")
        self.assertEqual(state.deliveries["map_analysis"].status, "unknown")

    def test_direct_take_photo_permission_release_and_skipped_route(self):
        event = self.open_event()
        none, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: False)
        self.assertIsNone(none)
        self.assertEqual(reason, "not_permitted")
        self.assertIsNotNone(event.photo)
        jpeg, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="feishu")
        self.assertEqual(jpeg, JPEG)
        self.assertTrue(self.events.release_photo(event.id, channel="feishu"))
        self.assertIsNone(event.photo)
        none, reason = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="photo")
        self.assertIsNone(none)
        self.assertEqual(reason, "no_event_photo")
        # If the other destination is marked skipped, the last image route
        # reaching terminal releases the stored bytes.
        self.assertTrue(self.events.recover(event.id, self.clock.now))
        second = self.open_event(
            observed=self.clock.now - 50, task="t-skip", evidence="e-skip",
            jpeg=JPEG2)
        self.assertTrue(self.events.mark_delivery(
            second.id, "map_analysis", "skipped", "not_granted"))
        self.assertIsNotNone(second.photo)
        token = self.events.begin_delivery(second.id, "feishu_photo")
        self.assertIsNotNone(token)
        self.assertTrue(self.events.mark_delivery(
            second.id, "feishu_photo", "accepted", attempt=token))
        self.assertIsNone(second.photo)

    def test_clear_pending_revokes_tokens_photos_and_late_results(self):
        event = self.open_event()
        text_token = self.events.begin_delivery(event.id, "feishu_text")
        card_token = self.events.begin_delivery(event.id, "feishu_card")
        photo, _ = self.events.take_photo(
            event.id, self.clock.now, lambda: True, channel="feishu")
        self.assertEqual(photo, JPEG)
        photo_token = self.events.delivery_token(event.id, "feishu_photo")
        self.assertTrue(self.events.mark_delivery(
            event.id, "feishu_text", "accepted", attempt=text_token))
        self.assertTrue(self.events.mark_delivery(
            event.id, "voice", "skipped", "no_grant"))
        cleared = self.events.clear_pending("disconnected", now_ms=self.clock.now + 5)
        self.assertGreaterEqual(cleared, 2)
        self.assertEqual(event.state, "closed")
        self.assertIsNotNone(event.cancelled_at)
        self.assertIsNone(event.photo)
        self.assertEqual(event.deliveries["feishu_text"].status, "accepted")
        self.assertEqual(event.deliveries["feishu_card"].status, "skipped")
        self.assertEqual(event.deliveries["feishu_photo"].status, "skipped")
        self.assertEqual(event.deliveries["voice"].status, "skipped")
        self.assertFalse(self.events.mark_delivery(
            event.id, "feishu_card", "accepted", attempt=card_token))
        self.assertFalse(self.events.mark_delivery(
            event.id, "feishu_photo", "accepted", attempt=photo_token))
        self.assertFalse(self.events.record_analysis(
            event.id, {"candidate": "疑似现场火焰",
                       "evidence": ["可见发光区域"], "uncertainty": ""}))
        blocked = self.events.handle_event(
            event.id, "我来处理", "ou_test", self.clock.now + 10)
        self.assertFalse(blocked.ok)
        status = self.events.handle_event(
            event.id, "查看状态", "ou_test", self.clock.now + 10)
        self.assertTrue(status.ok)
        # A new event can start; old tokens/round cannot overwrite it.
        self.clock.now += 10000
        new_event = self.open_event(task="t-new-after-clear",
                                    evidence="e-new-after-clear", jpeg=JPEG2)
        self.assertNotEqual(new_event.id, event.id)
        self.assertEqual(new_event.deliveries["feishu_card"].status, "pending")
        self.assertFalse(self.events.mark_delivery(
            event.id, "feishu_card", "accepted", attempt=card_token))
        self.assertFalse(self.events.mark_delivery(
            new_event.id, "feishu_card", "accepted", attempt=card_token))
        self.assertEqual(new_event.deliveries["feishu_card"].status, "pending")
        # reset() wipes old records and in-flight claims completely.
        self.events.take_photo(new_event.id, self.clock.now, lambda: True)
        self.events.reset()
        self.assertEqual(self.events.snapshot(), [])
        self.assertIsNone(self.events.get(new_event.id))

    def test_delivery_channels_independent_and_confirmation_separate(self):
        event = self.open_event()
        tokens = {}
        for channel in ("feishu_text", "feishu_card", "map_analysis", "voice"):
            tokens[channel] = self.events.begin_delivery(event.id, channel)
            self.assertIsNotNone(tokens[channel])
        self.assertTrue(self.events.mark_delivery(
            event.id, "feishu_text", "accepted", "platform_accepted",
            attempt=tokens["feishu_text"]))
        self.assertEqual(event.deliveries["feishu_text"].status, "accepted")
        self.assertIsNone(event.deliveries["feishu_text"].confirmed_at)
        self.assertFalse(self.events.mark_user_confirmed(
            event.id, "feishu_card"))
        self.assertTrue(self.events.mark_user_confirmed(event.id, "feishu_text"))
        self.assertEqual(event.deliveries["feishu_card"].status, "pending")
        self.assertEqual(event.deliveries["map_analysis"].status, "pending")
        self.assertTrue(self.events.mark_delivery(
            event.id, "feishu_card", "failed", "card_rejected",
            attempt=tokens["feishu_card"]))
        self.assertTrue(self.events.mark_delivery(
            event.id, "map_analysis", "unknown", "timeout",
            attempt=tokens["map_analysis"]))
        self.assertTrue(self.events.mark_delivery(
            event.id, "voice", "accepted", "played",
            attempt=tokens["voice"]))
        self.assertEqual(
            [event.deliveries[name].status for name in
             ("feishu_text", "feishu_card", "map_analysis", "voice")],
            ["accepted", "failed", "unknown", "accepted"],
        )
        # No automatic retry/attempt starts on an already attempted channel.
        self.assertIsNone(self.events.begin_delivery(event.id, "map_analysis"))
        self.assertEqual(event.deliveries["map_analysis"].attempts, 1)
        snap = self.events.snapshot()[0]
        self.assertNotIn("token", json.dumps(snap))
        for channel in DELIVERY_CHANNELS:
            self.assertIn(channel, snap["deliveries"])
            self.assertNotIn("token", snap["deliveries"][channel])

    def test_old_round_result_cannot_touch_new_event(self):
        old = self.open_event(task="t-old", evidence="e-old")
        token = self.events.begin_delivery(old.id, "map_analysis")
        old_round = self.events.round_id
        self.events.start_round()
        self.clock.now += 5000
        new = self.open_event(task="t-new-round", evidence="e-new-round", jpeg=JPEG2)
        self.assertNotEqual(new.id, old.id)
        self.assertNotEqual(new.round_id, old_round)
        self.assertFalse(self.events.mark_delivery(
            old.id, "map_analysis", "accepted", attempt=token, round_id=old_round))
        self.assertFalse(self.events.record_analysis(
            old.id, {"candidate": "疑似现场火焰",
                     "evidence": ["可见发光区域"], "uncertainty": ""},
            round_id=old_round, attempt=token))
        self.assertFalse(self.events.mark_delivery(
            new.id, "map_analysis", "accepted", attempt=token, round_id=old_round))
        self.assertFalse(self.events.mark_delivery(
            new.id, "map_analysis", "accepted", attempt=token))
        self.assertEqual(new.deliveries["map_analysis"].status, "pending")
        self.assertIsNone(new.analysis)

    def test_recapture_wait_cancel_token_and_new_evidence(self):
        event = self.open_event(observed=self.clock.now - 100)
        first_snapshot = (event.observed_ms, event.task_id, event.evidence_id,
                          event.photo)
        self.assertTrue(self.events.recover(event.id, self.clock.now))
        recovered_at = event.recovered_at
        self.assertEqual(event.recapture.status, "waiting")
        # Automatic request must wait five seconds after recovery.
        self.clock.now = recovered_at + 4999
        token, reason = self.events.request_recapture(event.id, self.clock.now)
        self.assertIsNone(token)
        self.assertEqual(reason, "recapture_wait")
        self.clock.now = recovered_at + 5000
        token, reason = self.events.request_recapture(event.id, self.clock.now)
        self.assertEqual(reason, "ok")
        self.assertIsNotNone(token)
        self.assertEqual(event.recapture.status, "requested")
        again, reason = self.events.request_recapture(event.id, self.clock.now)
        self.assertIsNone(again)
        self.assertEqual(reason, "recapture_pending")
        self.assertFalse(self.events.cancel_recapture(
            event.id, "recurrence", token="wrong-token"))
        self.assertEqual(event.recapture.status, "requested")
        self.assertTrue(self.events.cancel_recapture(
            event.id, "recurrence", token=token, now_ms=self.clock.now + 10))
        self.assertEqual(event.recapture.status, "cancelled")
        self.assertEqual(event.recapture.cancel_reason, "recurrence")
        old, reason = self.events.request_recapture(event.id, self.clock.now + 20)
        self.assertIsNone(old)
        self.assertEqual(reason, "recapture_cancelled")
        cancelled_sample = frame_sample(
            self.clock, observed=self.clock.now + 100,
            task="t-cancel-recap", evidence="e-cancel-recap", jpeg=JPEG2)
        self.clock.now += 200
        ok, reason = self.events.complete_recapture(
            event.id, cancelled_sample, people_clear=True, token=token)
        self.assertFalse(ok)
        self.assertEqual(reason, "recapture_not_requested")

        # Fresh event succeeds with same-source, new-task/new-evidence frame.
        self.clock.now += 1000
        event2 = self.open_event(task="t-recap-2", evidence="e-recap-2")
        self.assertTrue(self.events.recover(event2.id, self.clock.now))
        self.clock.now += 5000
        token2, reason = self.events.request_recapture(
            event2.id, self.clock.now, permitted=lambda: True)
        self.assertEqual(reason, "ok")
        self.clock.now += 200
        observed2 = self.clock.now - 100
        # Wrong token must not complete or cancel the active task.
        bad_sample = frame_sample(
            self.clock, observed=observed2, task="t-recap-2-new",
            evidence="e-recap-2-new", jpeg=JPEG2)
        ok, reason = self.events.complete_recapture(
            event2.id, bad_sample, people_clear=True, token="stale")
        self.assertFalse(ok)
        self.assertEqual(reason, "stale_token")
        self.assertEqual(event2.recapture.status, "requested")
        good_sample = frame_sample(
            self.clock, observed=observed2, task="t-recap-2-new",
            evidence="e-recap-2-new", jpeg=JPEG2)
        ok, reason = self.events.complete_recapture(
            event2.id, good_sample, people_clear=True, token=token2)
        self.assertTrue(ok, reason)
        self.assertEqual(event2.state, "recovered")
        self.assertEqual(event2.recapture.status, "observed")
        self.assertEqual(event2.recapture_observed_ms, observed2)
        self.assertEqual(event2.recapture_task_id, "t-recap-2-new")
        self.assertEqual(event2.recapture_evidence_id, "e-recap-2-new")
        self.assertEqual(event2.recapture_photo, JPEG2)
        self.assertNotEqual(event2.task_id, event2.recapture_task_id)
        self.assertNotEqual(event2.evidence_id, event2.recapture_evidence_id)
        self.assertEqual(event2.photo, JPEG)  # original never overwritten
        self.assertLess(event2.observed_ms, event2.recapture_observed_ms)
        self.assertEqual((event2.task_id, event2.evidence_id),
                         ("t-recap-2", "e-recap-2"))
        self.assertEqual(event.recapture.status, "cancelled")  # first untouched
        self.assertEqual(first_snapshot[0], event.observed_ms)

    def test_recapture_rejects_early_handled_source_reused_and_people(self):
        cases = ("before_recovery", "before_handled", "source_mismatch",
                 "reused_evidence", "person_candidate")
        for index, expected in enumerate(cases):
            with self.subTest(expected=expected):
                clock = FakeClock(200000 + index * 20000)
                events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
                sample = frame_sample(clock, observed=clock.now - 100,
                                      task=f"t-r-{index}", evidence=f"e-r-{index}")
                event, _ = events.open_event("fire", sample, people_clear=True)
                events.recover(event.id, clock.now - 50)
                manual = expected == "before_recovery"
                if manual:
                    clock.now += 1
                else:
                    clock.now += 5100
                request_time = clock.now
                token, reason = events.request_recapture(
                    event.id, request_time, manual=manual)
                self.assertEqual(reason, "ok")
                if expected == "before_recovery":
                    observed = event.recovered_at
                elif expected == "before_handled":
                    clock.now += 100
                    handled_at = clock.now
                    result = events.handle_event(event.id, "我来处理",
                                                 "ou_test", handled_at)
                    self.assertTrue(result.ok)
                    observed = handled_at
                else:
                    clock.now += 100
                    observed = clock.now
                kwargs = dict(observed=observed, task=f"t-new-{index}",
                              evidence=f"e-new-{index}", jpeg=JPEG2)
                people_clear = True
                if expected == "before_handled":
                    observed = event.handled_at
                elif expected == "source_mismatch":
                    kwargs["source"] = "cam2"
                elif expected == "reused_evidence":
                    kwargs["evidence"] = event.evidence_id
                elif expected == "person_candidate":
                    kwargs["person_candidate"] = True
                kwargs["observed"] = observed
                bad = frame_sample(clock, **kwargs)
                ok, reason = events.complete_recapture(
                    event.id, bad, people_clear=people_clear, token=token)
                self.assertFalse(ok)
                self.assertEqual(reason, expected)
                self.assertEqual(event.recapture.status, "cancelled")
                self.assertIsNone(event.recapture_photo)
                self.assertEqual(event.photo, JPEG)

    def test_recapture_photo_independent_routes_and_templates(self):
        event = self.open_event()
        self.assertTrue(self.events.recover(event.id, self.clock.now))
        self.clock.now += 5000
        token, _ = self.events.request_recapture(event.id, self.clock.now)
        self.clock.now += 200
        sample = frame_sample(
            self.clock, observed=self.clock.now - 100,
            task="t-recap-photo", evidence="e-recap-photo", jpeg=JPEG2)
        ok, reason = self.events.complete_recapture(
            event.id, sample, people_clear=True, token=token)
        self.assertTrue(ok, reason)
        self.assertTrue(self.events.record_recapture_analysis(
            event.id, {"candidate": "未见明确火焰",
                       "evidence": ["无可见发光区域"], "uncertainty": ""},
            now_ms=self.clock.now))
        self.assertFalse(self.events.record_recapture_analysis(
            event.id, {"candidate": "疑似现场火焰",
                       "evidence": ["可见发光区域"], "uncertainty": ""}))
        first = self.events.notice_recapture(
            event.id, self.clock.now, lambda: True)
        self.assertIsNotNone(first)
        self.assertEqual(first.kind, "photo")
        self.assertEqual(first.payload, JPEG2)
        self.assertEqual(first.options["channel"], "recapture")
        self.assertEqual(first.options["photo"], "recapture")
        second = self.events.notice_recapture(
            event.id, self.clock.now, lambda: True, for_map=True)
        self.assertIsNotNone(second)
        self.assertEqual(second.options["channel"], "recapture_map")
        self.assertIs(second.payload, first.payload)
        self.assertTrue(self.events.mark_delivery(
            event.id, "recapture", "accepted", attempt=first.options["attempt"]))
        self.assertIsNotNone(event.recapture_photo)
        self.assertTrue(self.events.mark_delivery(
            event.id, "recapture_map", "accepted", attempt=second.options["attempt"]))
        self.assertIsNone(event.recapture_photo)
        text = event_recapture_text(event)
        self.assertIn("首图", text)
        self.assertIn("复拍", text)
        self.assertIn("独立证据", text)
        self.assertIn("待核实", text)
        self.assertNotIn("已安全", text)
        self.assertNotIn("已解除", text)
        # A text-only request does not create a recapture without recovery.
        other_clock = FakeClock(300000)
        events = AutoEvents("cam1", wall_clock=other_clock.wall, clock=other_clock.mono)
        active, _ = events.open_event(
            "fire", frame_sample(other_clock, task="t-active",
                                 evidence="e-active"), people_clear=True)
        token, reason = events.request_recapture(
            active.id, other_clock.now + 10000, manual=True)
        self.assertIsNone(token)
        self.assertEqual(reason, "not_recovered")


class HistoryCardTests(unittest.TestCase):
    def setUp(self):
        self.binding = dict(
            app_id="cli_example", tenant_key="test", max_age_ms=60000,
            scope=Scope("ou_test", "oc_test", "p2p", "edge", "watch"),
        )
        self.records = ("INC-1a2b3c4d", "INC-deadbeef")
        self.sample = json.loads(
            Path("examples/feishu/auto-event-v1.json").read_text("utf8"))
        self.sample["event"]["action"]["value"] = {
            "version": HISTORY_VERSION, "code": "fixture_history_code",
            "command": "查看", "record": self.records[0],
        }

    def test_history_card_buttons_and_navigation_validation(self):
        self.assertEqual(HISTORY_VERSION, "history-v1")
        self.assertEqual(HISTORY_ACTIONS,
                         ("查看", "上一条", "下一条", "返回列表", "返回状态"))
        buttons = (
            ("查看 1", "查看", self.records[0]),
            ("下一条", "下一条", self.records[1]),
            ("返回列表", "返回列表", ""),
            ("返回状态", "返回状态", ""),
        )
        card = history_card("本地留证 · 共 2 条", "fixture_history_code", buttons)
        self.assertEqual(card["header"]["title"]["content"], "本地留证")
        self.assertEqual(card["config"], {"update_multi": True, "enable_forward": False})
        rendered = [b for e in card["elements"] if e["tag"] == "action" for b in e["actions"]]
        self.assertEqual([b["text"]["content"] for b in rendered],
                         ["查看 1", "下一条", "返回列表", "返回状态"])
        for button, expected in zip(rendered, buttons):
            self.assertEqual(button["value"], {
                "version": "history-v1", "code": "fixture_history_code",
                "command": expected[1], "record": expected[2],
            })
        for args in (
            ("", "code", (("返回列表", "返回列表", ""),)),
            ("摘要", "bad code", (("返回列表", "返回列表", ""),)),
            ("摘要", "code", ()),
            ("摘要", "code", (("查看", "查看", "INC-1234"),)),
            ("摘要", "code", (("返回列表", "返回列表", self.records[0]),)),
            ("摘要", "code", (("查看", "查看", self.records[0]),
                              ("查看", "查看", self.records[0]))),
            ("摘要", "code", (("打开网页", "打开网页", ""),)),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                history_card(*args)

    def test_history_callback_binds_message_code_and_visible_records(self):
        result = private_history_control(
            self.sample, now_ms=1100, message_id="om_example",
            code="fixture_history_code", records=self.records, **self.binding)
        self.assertEqual(result, ("om_example", 1000, "查看",
                                  "fixture_history_code", self.records[0]))
        for mutate in (
            lambda d: d["header"].update(create_time="70000"),
            lambda d: d["header"].update(create_time="1500"),
            lambda d: d["event"]["context"].update(open_message_id="om_other"),
            lambda d: d["event"]["action"].update(tag="url"),
            lambda d: d["event"]["action"]["value"].update(command="删除事件"),
            lambda d: d["event"]["action"]["value"].update(version="event-v1"),
            lambda d: d["event"]["action"]["value"].update(code="other"),
            lambda d: d["event"]["action"]["value"].update(record="INC-00000000"),
            lambda d: d["event"]["action"]["value"].update(extra=1),
            lambda d: d["event"]["action"]["value"].pop("record"),
            lambda d: d.update(schema="1.0"),
        ):
            data = json.loads(json.dumps(self.sample))
            mutate(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                private_history_control(
                    data, now_ms=1100, message_id="om_example",
                    code="fixture_history_code", records=self.records,
                    **self.binding)
        for path, value in (
            ("header", {"app_id": "cli_other"}),
            ("header", {"tenant_key": "other"}),
            ("event.operator", {"tenant_key": "other"}),
            ("event.operator", {"open_id": "ou_other"}),
            ("event.context", {"open_chat_id": "oc_other"}),
        ):
            data = json.loads(json.dumps(self.sample))
            target = data
            for key in path.split("."):
                target = target[key]
            target.update(value)
            with self.subTest(path=path, value=value), \
                    self.assertRaises(PermissionError):
                private_history_control(
                    data, now_ms=1100, message_id="om_example",
                    code="fixture_history_code", records=self.records,
                    **self.binding)
        back = json.loads(json.dumps(self.sample))
        back["event"]["action"]["value"].update(command="返回列表", record="")
        self.assertEqual(private_history_control(
            back, now_ms=1100, message_id="om_example",
            code="fixture_history_code", records=self.records, **self.binding)[2],
            "返回列表")


class EventCardTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.events = AutoEvents("cam1", wall_clock=self.clock.wall,
                                 clock=self.clock.mono)
        self.binding = dict(
            app_id="cli_example", tenant_key="test", max_age_ms=60000,
            scope=Scope("ou_test", "oc_test", "p2p", "edge", "watch"),
        )
        self.sample = json.loads(
            Path("examples/feishu/auto-event-v1.json").read_text("utf8"))

    def test_event_card_structure_and_fixed_actions(self):
        self.assertEqual(EVENT_VERSION, "event-v1")
        self.assertEqual(EVENT_ACTIONS,
                         ("我来处理", "申请复查", "停止播报", "查看状态", "已核实", "误报"))
        card = event_card("疑似火焰事件摘要", "fixture_event_code_1", "EV-1a2b3c4d")
        self.assertEqual(card["header"]["template"], "orange")
        self.assertEqual(card["header"]["title"]["content"],
                         "疑似火焰 · 待核实")
        self.assertIn("疑似火焰事件摘要", str(card))
        buttons = []
        for element in card["elements"]:
            if element["tag"] == "action":
                buttons.extend(element["actions"])
        self.assertEqual([b["value"]["command"] for b in buttons], list(EVENT_ACTIONS))
        for button in buttons:
            self.assertEqual(button["value"], {
                "version": "event-v1", "code": "fixture_event_code_1",
                "command": button["value"]["command"], "event": "EV-1a2b3c4d",
            })
        self.assertEqual(buttons[0]["value"], self.sample["event"]["action"]["value"])
        limited = event_card("摘要", "fixture_event_code_1", "EV-1a2b3c4d",
                             actions=("我来处理", "查看状态"))
        values = [b["value"]["command"] for e in limited["elements"]
                  if e["tag"] == "action" for b in e["actions"]]
        self.assertEqual(values, ["我来处理", "查看状态"])
        for args in (
            ("", "code", "EV-1a2b3c4d"),
            ("摘要", "bad code", "EV-1a2b3c4d"),
            ("摘要", "code", "EV-1234"),
            ("摘要", "code", "EV-1A2B3C4D"),
            ("摘要", "code", "EV-1a2b3c4d", ()),
            ("摘要", "code", "EV-1a2b3c4d", ("打开网页",)),
            ("摘要", "code", "EV-1a2b3c4d", ("我来处理", "我来处理")),
            ("摘要", "code", "EV-1a2b3c4d", "我来处理"),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                event_card(*args)
        with self.assertRaises(ValueError):
            AutoNotice("voice", "EV-1a2b3c4d", "x", lambda: True)

    def test_event_callback_binding_and_rejections(self):
        result = private_event_control(
            self.sample, now_ms=1100, event="EV-1a2b3c4d",
            message_id="om_example", code="fixture_event_code_1", **self.binding)
        self.assertEqual(result, ("om_example", 1000, "我来处理",
                                  "fixture_event_code_1", "EV-1a2b3c4d"))
        # Unix microseconds are accepted after normalising to milliseconds.
        base_ms = 1_700_000_000_000
        data = json.loads(json.dumps(self.sample))
        data["header"]["create_time"] = str(base_ms * 1000)
        result = private_event_control(
            data, now_ms=base_ms + 500, event="EV-1a2b3c4d",
            message_id="om_example", code="fixture_event_code_1", **self.binding)
        self.assertEqual(result[1], base_ms)
        for now_ms in (999, 61001):
            with self.subTest(now_ms=now_ms), self.assertRaises(ValueError):
                private_event_control(
                    self.sample, now_ms=now_ms, event="EV-1a2b3c4d",
                    message_id="om_example", code="fixture_event_code_1",
                    **self.binding)
        # Wrong app/tenant/actor/chat are out of scope, not merely malformed.
        for path, value in (
            ("header", {"app_id": "cli_other"}),
            ("header", {"tenant_key": "other"}),
            ("event.operator", {"tenant_key": "other"}),
            ("event.operator", {"open_id": "ou_other"}),
            ("event.context", {"open_chat_id": "oc_other"}),
        ):
            data = json.loads(json.dumps(self.sample))
            target = data
            keys = path.split(".")
            for key in keys:
                target = target[key]
            target.update(value)
            with self.subTest(path=path, value=value), \
                    self.assertRaises(PermissionError):
                private_event_control(
                    data, now_ms=1100, event="EV-1a2b3c4d",
                    message_id="om_example", code="fixture_event_code_1",
                    **self.binding)
        # Expired/future/forwarded/wrong code/event/unknown action/extra keys.
        for mutate in (
            lambda d: d["header"].update(create_time="70000"),
            lambda d: d["header"].update(create_time="1500"),
            lambda d: d["event"]["context"].update(open_message_id="om_other"),
            lambda d: d["event"]["action"].update(tag="url"),
            lambda d: d["event"]["action"]["value"].update(command="删除事件"),
            lambda d: d["event"]["action"]["value"].update(version="watch-v1"),
            lambda d: d["event"]["action"]["value"].update(version="edge-v3"),
            lambda d: d["event"]["action"]["value"].update(event="EV-deadbeef"),
            lambda d: d["event"]["action"]["value"].update(code="other"),
            lambda d: d["event"]["action"]["value"].update(extra=1),
            lambda d: d["event"]["action"]["value"].pop("event"),
            lambda d: d["event"]["action"]["value"].update(event="EV-1234"),
            lambda d: d.update(schema="1.0"),
        ):
            data = json.loads(json.dumps(self.sample))
            mutate(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                private_event_control(
                    data, now_ms=1100, event="EV-1a2b3c4d",
                    message_id="om_example", code="fixture_event_code_1",
                    **self.binding)
        # The event version is not accepted by old parsers and vice versa.
        with self.assertRaises(ValueError):
            private_control(self.sample, version="event-v1", **self.binding)
        with self.assertRaises(ValueError):
            private_action(self.sample, now_ms=1100, **self.binding)
        old = watch_card("标题", "摘要", "fixture")
        self.assertEqual(old["header"]["template"], "orange")

    def test_event_actions_handle_idempotently_and_redact_actor(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-handle", evidence="e-handle",
                                 jpeg=JPEG),
            people_clear=True, grant_version=7)
        actor = "ou_secret_actor_openid"
        handled = events.handle_event(event.id, "我来处理", actor,
                                      clock.now + 10, expected_actor_open_id=actor)
        self.assertTrue(handled.ok)
        self.assertEqual(handled.action, "")
        self.assertEqual(event.handled_at, clock.now + 10)
        self.assertEqual(event.handled_by, "绑定用户")
        self.assertNotIn(actor, json.dumps(events.snapshot(), ensure_ascii=False))
        self.assertNotIn(actor, event_summary(event))
        self.assertNotIn(actor, event_status_card(event, "fixture_card_code"))
        # Replaying the action does not move the first handler time.
        replay = events.handle_event(event.id, "我来处理", actor,
                                     clock.now + 99)
        self.assertTrue(replay.ok)
        self.assertEqual(event.handled_at, clock.now + 10)
        wrong = events.handle_event(
            event.id, "我来处理", "ou_other", clock.now + 100,
            expected_actor_open_id=actor)
        self.assertFalse(wrong.ok)
        self.assertEqual(event.handled_at, clock.now + 10)
        unknown = events.handle_event(event.id, "未知动作", actor, clock.now + 110)
        self.assertFalse(unknown.ok)
        # Conclusion registration is separate from event state/closure.
        verified = events.handle_event(event.id, "已核实", actor, clock.now + 120)
        self.assertTrue(verified.ok)
        self.assertEqual(event.conclusion, "已核实")
        self.assertEqual(event.state, "active")
        first_conclusion_at = event.conclusion_at
        replay = events.handle_event(event.id, "已核实", actor, clock.now + 200)
        self.assertTrue(replay.ok)
        self.assertEqual(event.conclusion_at, first_conclusion_at)
        changed = events.handle_event(event.id, "误报", actor, clock.now + 220)
        self.assertTrue(changed.ok)
        self.assertEqual(event.conclusion, "误报")
        self.assertEqual(event.conclusion_at, clock.now + 220)
        self.assertEqual(event.state, "active")
        # Stop broadcast only requests an upper-layer mute, never closes.
        stopped = events.handle_event(event.id, "停止播报", actor, clock.now + 230)
        self.assertTrue(stopped.ok)
        self.assertEqual(stopped.action, "mute")
        self.assertEqual(event.broadcast_stopped_at, clock.now + 230)
        repeated_stop = events.handle_event(event.id, "停止播报", actor,
                                            clock.now + 240)
        self.assertEqual(repeated_stop.action, "mute")
        self.assertEqual(event.broadcast_stopped_at, clock.now + 230)
        status = events.handle_event(event.id, "查看状态", actor, clock.now + 250)
        self.assertTrue(status.ok)
        self.assertIn("状态：", status.text)
        self.assertIn("待核实", status.text)
        self.assertIn("人工结论：误报", status.text)
        self.assertNotIn(actor, status.text)
        self.assertEqual(event.state, "active")
        # Review request on an active event is recorded but no recapture task.
        review = events.handle_event(event.id, "申请复查", actor, clock.now + 260)
        self.assertTrue(review.ok)
        self.assertEqual(review.action, "")
        self.assertEqual(event.review_requested_at, clock.now + 260)
        review2 = events.handle_event(event.id, "申请复查", actor, clock.now + 270)
        self.assertTrue(review2.ok)
        self.assertEqual(event.review_requested_at, clock.now + 260)
        # Unknown/stale event ids are safe no-ops.
        missing = events.handle_event("EV-deadbeef", "已核实", actor, clock.now)
        self.assertFalse(missing.ok)
        self.assertIsNone(missing.event_id)
        self.assertEqual(event.state, "active")

    def test_recaptured_event_review_action_and_old_event_after_reset(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        token, reason = events.request_recapture("EV-deadbeef", clock.now)
        self.assertIsNone(token)
        self.assertEqual(reason, "event_missing")
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-review", evidence="e-review"),
            people_clear=True)
        self.assertTrue(events.recover(event.id, clock.now))
        clock.now += 5000
        result = events.handle_event(
            event.id, "申请复查", "ou_test", clock.now)
        self.assertTrue(result.ok)
        self.assertEqual(result.action, "recapture")
        self.assertEqual(event.review_requested_at, clock.now)
        old_id = event.id
        events.reset()
        old = events.handle_event(old_id, "查看状态", "ou_test", clock.now)
        self.assertFalse(old.ok)
        none = events.handle_event(old_id, "我来处理", "ou_test", clock.now)
        self.assertFalse(none.ok)

    def test_fixed_templates_whitelist_and_never_claim_safe(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-template", evidence="e-template"),
            people_clear=True)
        result = events.notice_analysis(event.id, clock.now, lambda: True)
        self.assertIsNotNone(result)
        obs = SimpleNamespace(
            candidate="疑似屏幕内容",
            evidence=("可见显示器边框", "可见发光区域"),
            uncertainty="", model="fixture", version="anomaly-v1")
        self.assertTrue(events.record_analysis(
            event.id, obs, attempt=result.options["attempt"], now_ms=clock.now))
        text = event_summary(event)
        self.assertIn("待核实", text)
        self.assertIn("疑似屏幕内容", text)
        self.assertIn("可见显示器边框", text)
        for claim in ("已安全", "确认安全", "已解除", "已结案", "无风险"):
            self.assertNotIn(claim, text)
        self.assertNotIn("安全", text)
        self.assertIn("不会自动解除预警", text)
        # Screen candidate without visible screen evidence keeps pending and
        # adds the fixed insufficiency reason.
        self.assertTrue(events.recover(event.id, clock.now))
        clock.now += 3000
        event2, _ = events.open_event(
            "fire", frame_sample(clock, task="t-screen", evidence="e-screen"),
            people_clear=True)
        result2 = events.notice_analysis(event2.id, clock.now, lambda: True)
        self.assertTrue(events.record_analysis(
            event2.id, {"candidate": "疑似屏幕内容",
                        "evidence": ["仅见发光区域"], "uncertainty": ""},
            attempt=result2.options["attempt"], now_ms=clock.now))
        text2 = event_summary(event2)
        self.assertIn("依据不足", text2)
        self.assertIn("待核实", text2)
        self.assertNotIn("安全", text2)
        self.assertNotIn("已解除", text2)
        # "未见明确火焰" remains pending and is not written as a clearance.
        self.assertTrue(events.recover(event2.id, clock.now))
        clock.now += 3000
        event3, _ = events.open_event(
            "fire", frame_sample(clock, task="t-no-flame",
                                 evidence="e-no-flame"), people_clear=True)
        result3 = events.notice_analysis(event3.id, clock.now, lambda: True)
        self.assertTrue(events.record_analysis(
            event3.id, {"candidate": "未见明确火焰",
                        "evidence": ["无可见发光区域"], "uncertainty": ""},
            attempt=result3.options["attempt"], now_ms=clock.now))
        text3 = event_summary(event3)
        self.assertIn("未见明确火焰", text3)
        self.assertIn("待核实", text3)
        self.assertIn("不能据此认定现场无风险", text3)
        self.assertNotIn("安全", text3)
        self.assertNotIn("已解除", text3)
        # Raw unexpected model/provider text is never echoed.
        self.assertTrue(events.recover(event3.id, clock.now))
        clock.now += 3000
        event4, _ = events.open_event(
            "fire", frame_sample(clock, task="t-raw", evidence="e-raw"),
            people_clear=True)
        result4 = events.notice_analysis(event4.id, clock.now, lambda: True)
        sentinel = "TOPSECRET-RAW-MODEL"
        self.assertTrue(events.record_analysis(
            event4.id, {"candidate": sentinel, "evidence": [sentinel],
                        "uncertainty": sentinel},
            attempt=result4.options["attempt"], now_ms=clock.now))
        analysis = event4.analysis
        self.assertEqual(analysis["candidate"], "无法判断")
        self.assertEqual(analysis["evidence"], ())
        self.assertIn("输出超出约定范围", analysis["extra_uncertainty"])
        card4 = event_status_card(event4, "fixture_card_code")
        snapshot_text = json.dumps(events.snapshot(), ensure_ascii=False)
        for rendered in (event_summary(event4), event_analysis_text(event4),
                         json.dumps(card4, ensure_ascii=False)):
            self.assertNotIn(sentinel, rendered)
            self.assertIn("待核实", rendered)
        self.assertNotIn(sentinel, snapshot_text)

    def test_notices_and_permitted_guards(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-notice", evidence="e-notice"),
            people_clear=True)
        flag = [True]
        text = events.notice_text(event.id, permitted=lambda: flag[0])
        self.assertIsNotNone(text)
        self.assertEqual(text.kind, "text")
        self.assertEqual(text.event_id, event.id)
        self.assertIn("疑似火焰", text.payload)
        self.assertTrue(text.options["attempt"])
        self.assertEqual(text.options["version"], "event-v1")
        self.assertTrue(text.permitted())
        flag[0] = False
        self.assertFalse(text.permitted())
        flag[0] = True
        self.assertTrue(events.mark_delivery(
            event.id, "feishu_text", "accepted",
            attempt=text.options["attempt"]))
        self.assertFalse(text.permitted())  # one attempt consumed
        self.assertIsNone(events.notice_text(event.id))  # at-most-once

        others = events.notices_for_event(event.id, "fixture_event_code_1",
                                          permitted=lambda: True)
        self.assertEqual([n.kind for n in others], ["card"])
        card = others[0]
        self.assertEqual(card.options["version"], "event-v1")
        self.assertEqual(card.options["code"], "fixture_event_code_1")
        buttons = [b["value"] for e in card.payload["elements"]
                   if e["tag"] == "action" for b in e["actions"]]
        self.assertEqual(buttons[0]["event"], event.id)
        self.assertEqual(buttons[0]["version"], "event-v1")
        data = json.loads(
            Path("examples/feishu/auto-event-v1.json").read_text("utf8"))
        data["event"]["action"]["value"] = buttons[0]
        parsed = private_event_control(
            data, now_ms=1100, event=event.id,
            message_id="om_example", code="fixture_event_code_1",
            app_id="cli_example", tenant_key="test", max_age_ms=60000,
            scope=Scope("ou_test", "oc_test", "p2p", "edge", "watch"))
        self.assertEqual(parsed[2], "我来处理")
        # Updating the original status card does not consume a new attempt.
        update = events.notice_status_card(event.id, "fixture_event_code_1")
        self.assertIsNotNone(update)
        self.assertTrue(update.options.get("update"))
        self.assertNotIn("attempt", update.options)
        self.assertIn("待核实", str(update.payload))

    def test_photo_and_analysis_notices_share_copy_but_have_independent_guards(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-photo-notice",
                                 evidence="e-photo-notice"), people_clear=True)
        flag = [True]
        photo = events.notice_photo(event.id, clock.now, lambda: flag[0])
        self.assertIsNotNone(photo)
        self.assertEqual(photo.kind, "photo")
        self.assertEqual(photo.event_id, event.id)
        self.assertEqual(photo.payload, JPEG)
        self.assertEqual(photo.options["channel"], "feishu_photo")
        self.assertEqual(photo.options["photo"], "event")
        self.assertTrue(photo.permitted())
        # MAP may claim the same single copy concurrently, with its own token.
        analysis = events.notice_analysis(event.id, clock.now, lambda: flag[0])
        self.assertIsNotNone(analysis)
        self.assertEqual(analysis.kind, "photo")
        self.assertEqual(analysis.options["channel"], "map_analysis")
        self.assertEqual(analysis.options["purpose"], "map")
        self.assertIs(analysis.payload, photo.payload)
        self.assertNotEqual(analysis.options["attempt"], photo.options["attempt"])
        self.assertIsNone(events.notice_photo(event.id, clock.now, lambda: True))
        self.assertIsNone(events.notice_analysis(event.id, clock.now, lambda: True))
        flag[0] = False
        self.assertFalse(photo.permitted())
        self.assertFalse(analysis.permitted())
        flag[0] = True
        self.assertTrue(photo.permitted())
        self.assertTrue(analysis.permitted())
        # Advancing beyond two seconds invalidates both guards.
        clock.now = event.observed_ms + 2001
        self.assertFalse(photo.permitted())
        self.assertFalse(analysis.permitted())
        # Fresh event: terminal one route leaves the copy for the other route.
        clock.now = event.observed_ms + 1500
        self.assertTrue(events.mark_delivery(
            event.id, "feishu_photo", "failed", "transport",
            attempt=photo.options["attempt"]))
        self.assertIsNotNone(event.photo)
        self.assertFalse(photo.permitted())
        self.assertTrue(analysis.permitted())
        self.assertTrue(events.mark_delivery(
            event.id, "map_analysis", "accepted", "model_ok",
            attempt=analysis.options["attempt"]))
        self.assertIsNone(event.photo)
        self.assertFalse(analysis.permitted())
        # A photo notice denied by the user callback does not consume a slot.
        events.recover(event.id, clock.now)
        clock.now += 5000
        event2, _ = events.open_event(
            "fire", frame_sample(clock, task="t-photo-deny",
                                 evidence="e-photo-deny"), people_clear=True)
        self.assertIsNone(events.notice_photo(event2.id, clock.now, lambda: False))
        self.assertEqual(event2.deliveries["feishu_photo"].attempts, 0)
        self.assertIsNotNone(event2.photo)
        self.assertIsNotNone(events.notice_photo(event2.id, clock.now, lambda: True))

    def test_analysis_attempt_binding_duplicate_and_stale_rejection(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-analysis-bind",
                                 evidence="e-analysis-bind"), people_clear=True)
        notice = events.notice_analysis(event.id, clock.now, lambda: True)
        good = {"candidate": "疑似现场火焰",
                "evidence": ["可见发光区域"], "uncertainty": "依据不足"}
        self.assertFalse(events.record_analysis(
            event.id, good, attempt="wrong-token"))
        self.assertIsNone(event.analysis)
        self.assertTrue(events.record_analysis(
            event.id, good, attempt=notice.options["attempt"], now_ms=clock.now))
        self.assertFalse(events.record_analysis(
            event.id, good, attempt=notice.options["attempt"], now_ms=clock.now))
        self.assertEqual(event.analysis["candidate"], "疑似现场火焰")
        self.assertIn("依据不足", event_analysis_text(event))
        old_id = event.id
        old_token = notice.options["attempt"]
        events.reset()
        clock.now += 5000
        new, _ = events.open_event(
            "fire", frame_sample(clock, task="t-new-analysis",
                                 evidence="e-new-analysis"), people_clear=True)
        self.assertFalse(events.record_analysis(
            old_id, good, attempt=old_token))
        self.assertFalse(events.record_analysis(
            new.id, good, attempt=old_token))
        self.assertIsNone(new.analysis)
        self.assertEqual(set(ANALYSIS_CANDIDATES),
                         {"疑似屏幕内容", "疑似现场火焰", "未见明确火焰", "无法判断"})

    def test_event_status_card_and_delivery_snapshot(self):
        clock = FakeClock()
        events = AutoEvents("cam1", wall_clock=clock.wall, clock=clock.mono)
        event, _ = events.open_event(
            "fire", frame_sample(clock, task="t-status", evidence="e-status"),
            people_clear=True)
        events.mark_delivery(event.id, "feishu_text", "accepted", "ok")
        card = event_status_card(event, "fixture_card_code_2")
        self.assertIn("待核实", card["header"]["title"]["content"])
        body = str(card)
        self.assertIn("疑似火焰", body)
        self.assertIn("不自动解除预警", body)
        self.assertNotIn("synthetic-full-panorama", body)
        snap = events.snapshot()
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0]["deliveries"]["feishu_text"]["status"], "accepted")
        self.assertEqual(snap[0]["deliveries"]["map_analysis"]["status"], "pending")
        self.assertTrue(snap[0]["photo_available"])
        self.assertNotIn("token", json.dumps(snap))


if __name__ == "__main__":
    unittest.main()

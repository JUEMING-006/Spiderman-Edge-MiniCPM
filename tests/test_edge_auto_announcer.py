"""Offline checks for the field automatic voice announcer.

Only fake audio adapters, synthetic assets and short/injected waits are used.
No microphone, real speaker, board SDK or network is touched.  Nothing here
proves that a person actually heard an announcement (``heard="unverified"``).
"""
import json
import math
from pathlib import Path
import tempfile
import threading
import time
import unittest

from board.edge.announcer import (
    ASSET_FILES,
    DEFAULT_ASSETS_DIR,
    HEARD_UNVERIFIED,
    PHRASES,
    PRIORITY,
    SEEN_LIMIT,
    Announcer,
)


ASSETS = Path(__file__).resolve().parent.parent / "board" / "edge" / "alert_audio"
KINDS = ("fire", "smoke", "cover", "person", "more")


def asset(kind):
    return (ASSETS / ASSET_FILES[kind]).read_bytes()


class Gate:
    """A controlled block inside FakeAudio.write for deterministic races."""

    def __init__(self):
        self.reached = threading.Event()
        self.release = threading.Event()


class FakeAudio:
    """Records write/stop calls.  Never opens a device."""

    def __init__(self):
        self.lock = threading.Lock()
        self._writes = []
        self.stops = 0
        self.gates = {}          # write index -> Gate
        self.fail_indices = set()  # write indices that raise before recording
        self.stop_fail = False

    @property
    def writes(self):
        with self.lock:
            return list(self._writes)

    def data(self):
        with self.lock:
            return b"".join(self._writes)

    def write(self, pcm):
        with self.lock:
            index = len(self._writes)
            fail = index in self.fail_indices
        if fail:
            raise OSError("simulated write failure")
        gate = self.gates.get(index)
        if gate is not None:
            gate.reached.set()
            if not gate.release.wait(2.0):
                raise TimeoutError("test gate was not released")
        with self.lock:
            self._writes.append(bytes(pcm))

    def stop(self):
        with self.lock:
            self.stops += 1
            fail = self.stop_fail
        if fail:
            raise OSError("simulated stop failure")


ONE_CHUNK = max((ASSETS / name).stat().st_size for name in ASSET_FILES.values())


class FakeClock:
    def __init__(self, now=0.0):
        self.lock = threading.Lock()
        self.now = now

    def __call__(self):
        with self.lock:
            return self.now

    def set(self, value):
        with self.lock:
            self.now = value


class AnnouncerTests(unittest.TestCase):
    def make(self, audio=None, **kwargs):
        audio = audio if audio is not None else FakeAudio()
        kwargs.setdefault("chunk_bytes", 1024)
        kwargs.setdefault("chunk_delay", 0.0)
        return Announcer(audio, **kwargs), audio

    # ----- constants, assets and defaults ----------------------------------

    def test_constants_phrases_and_assets_are_offline_pcm(self):
        self.assertEqual(PRIORITY, {"fire": 1, "smoke": 2, "cover": 3, "person": 4, "more": 5})
        self.assertLess(PRIORITY["fire"], PRIORITY["smoke"])
        self.assertLess(PRIORITY["smoke"], PRIORITY["cover"])
        self.assertLess(PRIORITY["cover"], PRIORITY["person"])
        self.assertLess(PRIORITY["person"], PRIORITY["more"])
        self.assertEqual(PHRASES, {
            "fire": "检测到疑似火焰，请核实。",
            "smoke": "检测到疑似烟雾，请核实。",
            "cover": "镜头疑似被遮挡，请检查。",
            "person": "检测到人员进入。",
            "more": "检测到人数增加。",
        })
        self.assertEqual(ASSET_FILES, {
            "fire": "fire.pcm", "smoke": "smoke.pcm", "cover": "cover.pcm",
            "person": "person.pcm", "more": "more.pcm",
        })
        self.assertEqual(SEEN_LIMIT, 256)
        self.assertEqual(HEARD_UNVERIFIED, "unverified")
        self.assertEqual(
            sorted(p.name for p in ASSETS.iterdir() if p.is_file()),
            ["cover.pcm", "fire.pcm", "more.pcm", "person.pcm", "smoke.pcm"],
        )
        blobs = {}
        for kind in KINDS:
            raw = asset(kind)
            self.assertTrue(raw)
            self.assertEqual(len(raw) % 2, 0, kind)
            seconds = len(raw) / 2 / 16000
            self.assertGreaterEqual(seconds, 1.0, kind)
            self.assertLessEqual(seconds, 4.0, kind)
            self.assertFalse(raw.startswith(b"RIFF"))
            self.assertTrue(any(raw), kind)
            blobs[kind] = raw
        self.assertEqual(len(set(blobs.values())), 5)
        announcer, audio = self.make()
        self.assertEqual(announcer.assets_dir, DEFAULT_ASSETS_DIR)
        self.assertEqual(announcer.state, {
            "muted": False, "current": None, "pending": None, "last": None, "stop_reason": None, "seen": 0,
        })
        self.assertEqual(audio.writes, [])
        self.assertEqual(audio.stops, 0)

    def test_default_chunk_parameters_and_4096_byte_chunks(self):
        probe = Announcer(FakeAudio())
        self.assertEqual(probe.chunk_bytes, 4096)
        self.assertEqual(probe.chunk_delay, 0.115)
        self.assertEqual(probe.assets_dir, DEFAULT_ASSETS_DIR)
        audio = FakeAudio()
        announcer = Announcer(audio, chunk_delay=0.0)
        self.assertTrue(announcer.announce("d1", "more"))
        self.assertTrue(announcer.wait_idle(2.0))
        raw = asset("more")
        writes = audio.writes
        self.assertEqual(len(writes), math.ceil(len(raw) / 4096))
        self.assertTrue(all(len(chunk) == 4096 for chunk in writes[:-1]))
        self.assertEqual(b"".join(writes), raw)

    # ----- normal playback and timing --------------------------------------

    def test_playback_reassembles_chunks_stops_and_records_played(self):
        clock = FakeClock(10.0)
        announcer, audio = self.make(clock=clock, chunk_bytes=100)
        self.assertTrue(announcer.announce("e-fire-1", "fire"))
        self.assertTrue(announcer.wait_idle(2.0))
        raw = asset("fire")
        writes = audio.writes
        self.assertEqual(b"".join(writes), raw)
        self.assertEqual(len(writes), math.ceil(len(raw) / 100))
        self.assertTrue(all(len(chunk) == 100 for chunk in writes[:-1]))
        self.assertLessEqual(len(writes[-1]), 100)
        self.assertEqual(audio.stops, 1)
        last = announcer.state["last"]
        self.assertEqual(last["event_id"], "e-fire-1")
        self.assertEqual(last["kind"], "fire")
        self.assertEqual(last["priority"], 1)
        self.assertEqual(last["result"], "played")
        self.assertEqual(last["reason"], "completed")
        self.assertEqual(last["chunks"], len(writes))
        self.assertEqual(last["requested_at"], 10.0)
        self.assertEqual(last["started_at"], 10.0)
        self.assertEqual(last["ended_at"], 10.0)
        self.assertEqual(last["heard"], "unverified")
        self.assertTrue(last["stop_ok"])
        state = announcer.state
        self.assertIsNone(state["current"])
        self.assertIsNone(state["pending"])
        self.assertFalse(state["muted"])

    def test_request_start_and_end_times_come_from_injected_clock(self):
        clock = FakeClock(5.0)
        audio = FakeAudio()
        gate = Gate()
        audio.gates[0] = gate
        announcer, audio = self.make(audio, clock=clock)
        self.assertTrue(announcer.announce("e-time", "fire"))
        self.assertTrue(gate.reached.wait(2.0))
        current = announcer.state["current"]
        self.assertEqual(current["event_id"], "e-time")
        self.assertEqual(current["requested_at"], 5.0)
        self.assertEqual(current["started_at"], 5.0)
        self.assertEqual(current["chunks"], 0)
        self.assertIsNone(announcer.state["last"])
        clock.set(7.25)
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["requested_at"], 5.0)
        self.assertEqual(last["started_at"], 5.0)
        self.assertEqual(last["ended_at"], 7.25)

    def test_announce_is_nonblocking_and_exposes_current_and_pending(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[0] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer._thread.daemon)
        started = time.monotonic()
        self.assertTrue(announcer.announce("e-cover", "cover"))
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertTrue(gate.reached.wait(2.0))
        state = announcer.state
        self.assertEqual(state["current"]["event_id"], "e-cover")
        self.assertEqual(state["current"]["kind"], "cover")
        self.assertEqual(state["current"]["priority"], 3)
        self.assertEqual(state["current"]["chunks"], 0)
        self.assertIsNone(state["pending"])
        self.assertIsNone(state["last"])
        self.assertTrue(announcer.announce("e-person", "person"))
        state = announcer.state
        self.assertEqual(state["current"]["event_id"], "e-cover")
        self.assertEqual(state["pending"]["event_id"], "e-person")
        self.assertEqual(state["pending"]["kind"], "person")
        self.assertEqual(state["pending"]["chunks"], 0)
        self.assertEqual(audio.writes, [])  # playback is blocked in the worker, not the caller
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(b"".join(audio.writes), asset("cover") + asset("person"))
        self.assertEqual(audio.stops, 2)
        self.assertEqual(announcer.state["last"]["event_id"], "e-person")
        self.assertEqual(announcer.state["last"]["result"], "played")

    # ----- dedupe and independent events/kinds -----------------------------

    def test_same_event_once_two_events_play_and_kinds_are_independent(self):
        announcer, audio = self.make(chunk_bytes=ONE_CHUNK)
        self.assertTrue(announcer.announce("e1", "fire"))
        self.assertFalse(announcer.announce("e1", "fire"))
        self.assertFalse(announcer.announce("e1", "cover"))  # event id key is global
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.writes, [asset("fire")])
        self.assertFalse(announcer.announce("e1", "fire"))  # still remembered after playing
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.writes, [asset("fire")])
        self.assertTrue(announcer.announce("e2", "fire"))  # same kind, different event
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(b"".join(audio.writes), asset("fire") * 2)
        self.assertEqual(audio.stops, 2)

        announcer, audio = self.make(chunk_bytes=ONE_CHUNK)
        for event_id, kind in (("a", "fire"), ("b", "smoke"), ("c", "cover"),
                               ("d", "person"), ("e", "more")):
            self.assertTrue(announcer.announce(event_id, kind), kind)
            self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(b"".join(audio.writes), b"".join(asset(kind) for kind in KINDS))
        self.assertEqual(audio.stops, 5)
        self.assertEqual(announcer.state["seen"], 5)

    def test_seen_memory_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            announcer, audio = self.make(assets_dir=tmp)
            for i in range(SEEN_LIMIT + 44):
                self.assertFalse(announcer.announce("evt-%d" % i, "fire"))
            state = announcer.state
            self.assertEqual(state["seen"], SEEN_LIMIT)
            self.assertEqual(state["last"]["event_id"], "evt-%d" % (SEEN_LIMIT + 43))
            self.assertEqual(state["last"]["result"], "missing_asset")
            # The oldest id was evicted, so it can be offered again; the
            # record count still stays bounded.
            self.assertFalse(announcer.announce("evt-0", "fire"))
            self.assertEqual(announcer.state["seen"], SEEN_LIMIT)
            self.assertEqual(announcer.state["last"]["event_id"], "evt-0")
            self.assertEqual(audio.writes, [])
            self.assertEqual(audio.stops, 0)

    # ----- busy / intercom exclusion ---------------------------------------

    def test_busy_skips_without_backlog_and_public_attribute_can_be_reassigned(self):
        flag = [True]
        clock = FakeClock(3.0)
        announcer, audio = self.make(busy=lambda: flag[0], clock=clock, chunk_bytes=ONE_CHUNK)
        self.assertFalse(announcer.announce("b1", "fire"))
        last = announcer.state["last"]
        self.assertEqual(last["event_id"], "b1")
        self.assertEqual(last["result"], "skipped_busy")
        self.assertEqual(last["reason"], "busy")
        self.assertEqual(last["chunks"], 0)
        self.assertIsNone(last["started_at"])
        self.assertEqual(last["requested_at"], 3.0)
        self.assertEqual(last["ended_at"], 3.0)
        self.assertIsNone(last["heard"])
        self.assertIsNone(last["stop_ok"])
        self.assertEqual(audio.writes, [])
        self.assertEqual(audio.stops, 0)
        self.assertIsNone(announcer.state["current"])
        self.assertIsNone(announcer.state["pending"])

        flag[0] = False
        self.assertTrue(announcer.wait_idle(0.1))
        self.assertEqual(audio.writes, [])  # not replayed after busy clears
        self.assertFalse(announcer.announce("b1", "fire"))  # already seen; no delayed catch-up
        self.assertTrue(announcer.wait_idle(0.1))
        self.assertEqual(audio.writes, [])

        announcer.busy = lambda: True  # Monitor may reassign the public attribute
        self.assertFalse(announcer.announce("b2", "fire"))
        self.assertEqual(announcer.state["last"]["result"], "skipped_busy")
        announcer.busy = None
        self.assertTrue(announcer.announce("b3", "fire"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.writes, [asset("fire")])

        def broken():
            raise RuntimeError("occupancy unknown")

        announcer.busy = broken
        self.assertFalse(announcer.announce("b4", "fire"))
        self.assertEqual(announcer.state["last"]["result"], "skipped_busy")
        self.assertEqual(audio.writes, [asset("fire")])

    def test_busy_mid_playback_interrupts_before_next_chunk(self):
        flag = [False]
        audio = FakeAudio()
        gate = Gate()
        audio.gates[1] = gate
        announcer, audio = self.make(audio, busy=lambda: flag[0])
        self.assertTrue(announcer.announce("m1", "fire"))
        self.assertTrue(gate.reached.wait(2.0))
        flag[0] = True
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["result"], "interrupted")
        self.assertEqual(last["reason"], "busy")
        self.assertEqual(last["chunks"], 2)
        self.assertIsNone(last["heard"])
        self.assertEqual(audio.data(), asset("fire")[:2048])
        self.assertEqual(audio.stops, 1)
        flag[0] = False
        self.assertTrue(announcer.wait_idle(0.05))
        self.assertEqual(audio.data(), asset("fire")[:2048])  # no continuation or catch-up

    # ----- mute / pause -----------------------------------------------------

    def test_muted_skips_and_resume_plays_only_new_events(self):
        announcer, audio = self.make(chunk_bytes=ONE_CHUNK)
        announcer.mute(True)
        self.assertTrue(announcer.state["muted"])
        self.assertFalse(announcer.announce("m1", "cover"))
        last = announcer.state["last"]
        self.assertEqual(last["result"], "skipped_muted")
        self.assertEqual(last["reason"], "muted")
        self.assertEqual(last["chunks"], 0)
        self.assertIsNone(last["started_at"])
        self.assertIsNone(last["heard"])
        self.assertEqual(audio.writes, [])
        self.assertEqual(audio.stops, 0)
        announcer.mute(False)
        self.assertFalse(announcer.state["muted"])
        self.assertTrue(announcer.wait_idle(0.1))
        self.assertEqual(audio.writes, [])
        self.assertFalse(announcer.announce("m1", "cover"))  # seen retained, no replay
        self.assertTrue(announcer.announce("m2", "cover"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.writes, [asset("cover")])
        self.assertEqual(audio.stops, 1)
        announcer.pause(True)  # alias
        self.assertTrue(announcer.state["muted"])
        announcer.pause(False)
        self.assertFalse(announcer.state["muted"])
        self.assertEqual(announcer.state["seen"], 2)

    def test_mute_interrupts_playback_drops_pending_and_does_not_replay_after_resume(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[1] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("p1", "cover"))
        self.assertTrue(gate.reached.wait(2.0))
        self.assertTrue(announcer.announce("p2", "person"))
        self.assertEqual(announcer.state["pending"]["event_id"], "p2")
        announcer.mute(True)
        self.assertIsNone(announcer.state["pending"])
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["event_id"], "p1")
        self.assertEqual(last["result"], "interrupted")
        self.assertEqual(last["reason"], "muted")
        self.assertEqual(last["chunks"], 2)
        self.assertIsNone(last["heard"])
        self.assertEqual(audio.data(), asset("cover")[:2048])
        self.assertEqual(audio.stops, 1)
        self.assertTrue(announcer.state["muted"])
        self.assertEqual(announcer.state["seen"], 2)
        announcer.mute(False)
        self.assertTrue(announcer.wait_idle(0.05))
        self.assertEqual(audio.data(), asset("cover")[:2048])  # old pending p2 never replays
        self.assertTrue(announcer.announce("p3", "more"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.data(), asset("cover")[:2048] + asset("more"))
        self.assertEqual(audio.stops, 2)

    # ----- stop -------------------------------------------------------------

    def test_stop_interrupts_current_clears_pending_and_keeps_seen(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[1] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("s1", "cover"))
        self.assertTrue(gate.reached.wait(2.0))
        self.assertTrue(announcer.announce("s2", "person"))
        announcer.stop(reason="disarm")
        self.assertIsNone(announcer.state["pending"])
        self.assertEqual(announcer.state["stop_reason"], "disarm")
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["event_id"], "s1")
        self.assertEqual(last["result"], "interrupted")
        self.assertEqual(last["reason"], "disarm")
        self.assertEqual(last["chunks"], 2)
        self.assertIsNone(last["heard"])
        self.assertEqual(audio.data(), asset("cover")[:2048])
        self.assertEqual(audio.stops, 1)
        self.assertFalse(announcer.state["muted"])
        self.assertEqual(announcer.state["seen"], 2)
        self.assertFalse(announcer.announce("s1", "cover"))
        self.assertFalse(announcer.announce("s2", "person"))
        self.assertTrue(announcer.announce("s3", "more"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.data(), asset("cover")[:2048] + asset("more"))
        self.assertEqual(audio.stops, 2)

    def test_stop_default_reason_sanitised_reason_and_idle_stop(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[0] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("s1", "more"))
        self.assertTrue(gate.reached.wait(2.0))
        announcer.stop()
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(announcer.state["last"]["result"], "interrupted")
        self.assertEqual(announcer.state["last"]["reason"], "stopped")
        self.assertIsNone(announcer.state["last"]["heard"])
        self.assertEqual(audio.stops, 1)
        # Idle stop records the reason but must not touch a shared speaker.
        before = audio.stops
        announcer.stop(reason="my secret token")
        self.assertEqual(announcer.state["stop_reason"], "other")
        self.assertEqual(audio.stops, before)
        self.assertEqual(announcer.state["seen"], 1)
        dumped = json.dumps(announcer.state, ensure_ascii=False)
        self.assertNotIn("secret", dumped)
        self.assertNotIn("token", dumped)

        fresh, fresh_audio = self.make()
        fresh.stop(reason="disarm")
        self.assertEqual(fresh.state["stop_reason"], "disarm")
        self.assertIsNone(fresh.state["last"])
        self.assertEqual(fresh_audio.stops, 0)

    # ----- reset ------------------------------------------------------------

    def test_reset_interrupts_clears_pending_seen_and_allows_new_round(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[1] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("r1", "fire"))
        self.assertTrue(gate.reached.wait(2.0))
        self.assertTrue(announcer.announce("r2", "cover"))
        announcer.reset()
        state = announcer.state
        self.assertFalse(state["muted"])
        self.assertIsNone(state["pending"])
        self.assertEqual(state["seen"], 0)
        self.assertIsNone(state["last"])
        self.assertIsNone(state["stop_reason"])
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["event_id"], "r1")
        self.assertEqual(last["result"], "interrupted")
        self.assertEqual(last["reason"], "reset")
        self.assertEqual(last["chunks"], 2)
        self.assertEqual(audio.data(), asset("fire")[:2048])
        self.assertEqual(audio.stops, 1)
        self.assertEqual(announcer.state["seen"], 0)
        # Same id is a fresh event in the new round; old pending r2 never plays.
        self.assertTrue(announcer.announce("r1", "fire"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.data(), asset("fire")[:2048] + asset("fire"))
        self.assertEqual(audio.stops, 2)
        self.assertEqual(announcer.state["last"]["result"], "played")

    def test_reset_while_muted_and_idle_restores_clean_state(self):
        announcer, audio = self.make(chunk_bytes=ONE_CHUNK)
        announcer.mute(True)
        self.assertFalse(announcer.announce("x", "more"))
        self.assertEqual(announcer.state["last"]["result"], "skipped_muted")
        announcer.reset()
        state = announcer.state
        self.assertFalse(state["muted"])
        self.assertEqual(state["seen"], 0)
        self.assertIsNone(state["last"])
        self.assertIsNone(state["current"])
        self.assertIsNone(state["pending"])
        self.assertTrue(announcer.announce("x", "more"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.writes, [asset("more")])
        self.assertEqual(audio.stops, 1)

    # ----- priority / preemption -------------------------------------------

    def test_fire_preempts_cover_person_and_more(self):
        for victim in ("cover", "person", "more"):
            with self.subTest(victim=victim):
                audio = FakeAudio()
                gate_victim = Gate()
                gate_fire = Gate()
                audio.gates[1] = gate_victim
                audio.gates[2] = gate_fire
                announcer, audio = self.make(audio, clock=FakeClock(20.0))
                self.assertTrue(announcer.announce("v1", victim))
                self.assertTrue(gate_victim.reached.wait(2.0))
                self.assertEqual(announcer.state["current"]["chunks"], 1)
                self.assertTrue(announcer.announce("f1", "fire"))
                self.assertEqual(announcer.state["pending"]["event_id"], "f1")
                self.assertEqual(announcer.state["pending"]["priority"], 1)
                gate_victim.release.set()
                self.assertTrue(gate_fire.reached.wait(2.0))
                state = announcer.state
                self.assertEqual(state["last"]["event_id"], "v1")
                self.assertEqual(state["last"]["kind"], victim)
                self.assertEqual(state["last"]["result"], "interrupted")
                self.assertEqual(state["last"]["reason"], "preempted")
                self.assertEqual(state["last"]["chunks"], 2)
                self.assertIsNone(state["last"]["heard"])
                self.assertEqual(state["current"]["event_id"], "f1")
                self.assertEqual(state["current"]["kind"], "fire")
                self.assertIsNone(state["pending"])
                gate_fire.release.set()
                self.assertTrue(announcer.wait_idle(2.0))
                self.assertEqual(announcer.state["last"]["event_id"], "f1")
                self.assertEqual(announcer.state["last"]["result"], "played")
                self.assertEqual(audio.data(), asset(victim)[:2048] + asset("fire"))
                self.assertEqual(audio.stops, 2)

    def test_same_priority_does_not_preempt(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[1] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("c1", "cover"))
        self.assertTrue(gate.reached.wait(2.0))
        self.assertTrue(announcer.announce("c2", "cover"))
        self.assertEqual(announcer.state["current"]["event_id"], "c1")
        self.assertEqual(announcer.state["pending"]["event_id"], "c2")
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.data(), asset("cover") * 2)
        self.assertEqual(announcer.state["last"]["event_id"], "c2")
        self.assertEqual(announcer.state["last"]["result"], "played")
        self.assertEqual(audio.stops, 2)

    def test_lower_priority_does_not_preempt_fire_and_pending_keeps_highest(self):
        audio = FakeAudio()
        gate_fire1 = Gate()
        gate_fire2 = Gate()
        audio.gates[1] = gate_fire1
        # f1 is not preempted, so it finishes all 16 chunks (indices 0..15);
        # f2's first chunk is write index 16.
        audio.gates[(len(asset("fire")) + 1023) // 1024] = gate_fire2
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("f1", "fire"))
        self.assertTrue(gate_fire1.reached.wait(2.0))
        self.assertTrue(announcer.announce("c1", "cover"))
        self.assertEqual(announcer.state["pending"]["event_id"], "c1")
        self.assertFalse(announcer.announce("p1", "person"))
        self.assertEqual(announcer.state["last"]["event_id"], "p1")
        self.assertEqual(announcer.state["last"]["result"], "skipped_pending_full")
        self.assertEqual(announcer.state["last"]["reason"], "pending_occupied")
        self.assertEqual(announcer.state["pending"]["event_id"], "c1")
        self.assertFalse(announcer.announce("m1", "more"))
        self.assertEqual(announcer.state["pending"]["event_id"], "c1")
        self.assertFalse(announcer.announce("c2", "cover"))  # tie keeps the earlier pending
        self.assertEqual(announcer.state["pending"]["event_id"], "c1")
        self.assertTrue(announcer.announce("f2", "fire"))  # outranks pending cover
        self.assertEqual(announcer.state["pending"]["event_id"], "f2")
        gate_fire1.release.set()
        self.assertTrue(gate_fire2.reached.wait(2.0))
        state = announcer.state
        self.assertEqual(state["last"]["event_id"], "f1")
        self.assertEqual(state["last"]["result"], "played")  # fire was not preempted
        self.assertEqual(state["current"]["event_id"], "f2")
        gate_fire2.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(audio.data(), asset("fire") * 2)
        self.assertEqual(audio.stops, 2)
        self.assertEqual(announcer.state["last"]["event_id"], "f2")
        self.assertEqual(announcer.state["last"]["result"], "played")

    # ----- failures ---------------------------------------------------------

    def test_write_error_records_failed_calls_stop_and_worker_recovers(self):
        audio = FakeAudio()
        audio.fail_indices.add(1)
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("bad1", "fire"))
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["event_id"], "bad1")
        self.assertEqual(last["result"], "failed")
        self.assertEqual(last["reason"], "write_failed")
        self.assertEqual(last["chunks"], 1)
        self.assertIsNone(last["heard"])
        self.assertTrue(last["stop_ok"])
        self.assertEqual(audio.data(), asset("fire")[:1024])
        self.assertEqual(audio.stops, 1)
        audio.fail_indices.clear()
        self.assertTrue(announcer.announce("good1", "fire"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(announcer.state["last"]["result"], "played")
        self.assertEqual(audio.data(), asset("fire")[:1024] + asset("fire"))
        self.assertEqual(audio.stops, 2)

    def test_write_error_on_first_chunk_still_calls_stop(self):
        audio = FakeAudio()
        audio.fail_indices.add(0)
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("bad0", "person"))
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["result"], "failed")
        self.assertEqual(last["reason"], "write_failed")
        self.assertEqual(last["chunks"], 0)
        self.assertTrue(last["stop_ok"])
        self.assertEqual(audio.writes, [])
        self.assertEqual(audio.stops, 1)

    def test_stop_failure_is_recorded_and_worker_keeps_working(self):
        audio = FakeAudio()
        audio.stop_fail = True
        announcer, audio = self.make(audio, chunk_bytes=ONE_CHUNK)
        self.assertTrue(announcer.announce("sf1", "more"))
        self.assertTrue(announcer.wait_idle(2.0))
        last = announcer.state["last"]
        self.assertEqual(last["result"], "failed")
        self.assertEqual(last["reason"], "stop_failed")
        self.assertFalse(last["stop_ok"])
        self.assertEqual(last["chunks"], 1)
        self.assertEqual(audio.data(), asset("more"))
        self.assertEqual(audio.stops, 1)
        audio.stop_fail = False
        self.assertTrue(announcer.announce("sf2", "more"))
        self.assertTrue(announcer.wait_idle(2.0))
        self.assertEqual(announcer.state["last"]["result"], "played")
        self.assertEqual(audio.stops, 2)

    def test_missing_and_invalid_assets_do_not_touch_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "fire.pcm").write_bytes(asset("fire"))
            announcer, audio = self.make(
                assets_dir=str(folder), chunk_bytes=ONE_CHUNK, clock=FakeClock(42.0))
            self.assertFalse(announcer.announce("miss1", "cover"))
            last = announcer.state["last"]
            self.assertEqual(last["event_id"], "miss1")
            self.assertEqual(last["result"], "missing_asset")
            self.assertEqual(last["reason"], "missing")
            self.assertEqual(last["chunks"], 0)
            self.assertIsNone(last["started_at"])
            self.assertEqual(last["requested_at"], 42.0)
            self.assertEqual(last["ended_at"], 42.0)
            self.assertIsNone(last["heard"])
            self.assertIsNone(last["stop_ok"])
            self.assertEqual(audio.writes, [])
            self.assertEqual(audio.stops, 0)
            self.assertTrue(announcer.announce("ok1", "fire"))
            self.assertTrue(announcer.wait_idle(2.0))
            self.assertEqual(audio.writes, [asset("fire")])
            (folder / "person.pcm").write_bytes(b"")
            self.assertFalse(announcer.announce("bad-empty", "person"))
            self.assertEqual(announcer.state["last"]["result"], "failed")
            self.assertEqual(announcer.state["last"]["reason"], "invalid_asset")
            (folder / "more.pcm").write_bytes(b"\x01\x02\x03")
            self.assertFalse(announcer.announce("bad-odd", "more"))
            self.assertEqual(announcer.state["last"]["result"], "failed")
            self.assertEqual(announcer.state["last"]["reason"], "invalid_asset")
            self.assertEqual(audio.writes, [asset("fire")])
            self.assertEqual(audio.stops, 1)

    # ----- state hygiene and argument validation ---------------------------

    def test_state_is_a_desensitised_copy(self):
        audio = FakeAudio()
        gate = Gate()
        audio.gates[0] = gate
        announcer, audio = self.make(audio)
        self.assertTrue(announcer.announce("evt-42", "fire"))
        self.assertTrue(gate.reached.wait(2.0))
        state = announcer.state
        self.assertEqual(set(state), {"muted", "current", "pending", "last", "stop_reason", "seen"})
        self.assertEqual(
            set(state["current"]),
            {"event_id", "kind", "priority", "requested_at", "started_at", "chunks"},
        )
        state["muted"] = True
        state["current"]["event_id"] = "hacked"
        self.assertFalse(announcer.state["muted"])
        self.assertEqual(announcer.state["current"]["event_id"], "evt-42")
        gate.release.set()
        self.assertTrue(announcer.wait_idle(2.0))
        state = announcer.state
        self.assertEqual(set(state["last"]), {
            "event_id", "kind", "priority", "result", "reason", "chunks",
            "requested_at", "started_at", "ended_at", "heard", "stop_ok",
        })
        dumped = json.dumps(state, ensure_ascii=False)
        for banned in ("检测", "疑似", "遮挡", "人员", ".pcm", "alert_audio", str(DEFAULT_ASSETS_DIR)):
            self.assertNotIn(banned, dumped)
        state["last"]["result"] = "hacked"
        self.assertEqual(announcer.state["last"]["result"], "played")

    def test_constructor_and_offer_validation(self):
        with self.assertRaises(TypeError):
            Announcer(object())
        with self.assertRaises(ValueError):
            Announcer(FakeAudio(), chunk_bytes=0)
        with self.assertRaises(ValueError):
            Announcer(FakeAudio(), chunk_bytes=-2)
        with self.assertRaises(ValueError):
            Announcer(FakeAudio(), chunk_delay=-0.01)
        announcer, audio = self.make()
        self.assertFalse(announcer.announce("x", "unknown"))
        self.assertFalse(announcer.announce("x", None))
        self.assertFalse(announcer.announce(None, "fire"))
        self.assertFalse(announcer.announce([], "fire"))
        self.assertIsNone(announcer.state["last"])
        self.assertEqual(announcer.state["seen"], 0)
        self.assertEqual(audio.writes, [])
        self.assertEqual(audio.stops, 0)


if __name__ == "__main__":
    unittest.main()

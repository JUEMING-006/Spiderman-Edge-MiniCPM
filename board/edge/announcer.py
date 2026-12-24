"""Local automatic voice warning announcer for the field monitor (offline first).

Audio assets
------------
Four fixed Mandarin prompts are rendered offline at build time by
``python -m tools.generate_alert_audio`` (16 kHz mono S16_LE). The board
needs no synthesizer, credentials, network or microphone for local playback.
Missing or malformed assets do not disable text alerts.

Playback model
--------------
One daemon worker thread drains a single pending slot.  The caller's main
loop only offers events and never blocks on audio.  Playback reuses the shared
``board.edge.live.Audio`` adapter (duck-typed: ``write(pcm)`` and ``stop()``);
this module never opens another audio device, microphone or real speaker in
tests.

Contract summary
----------------
* ``announce(event_id, kind) -> bool``: each ``event_id`` is accepted at most
  once (bounded seen memory, :data:`SEEN_LIMIT`).  Five automatic kinds are
  supported: ``fire``, ``smoke``, ``cover``, ``person``, ``more`` (see :data:`PRIORITY`,
  smaller number = higher priority, :data:`PHRASES`).  The same kind with a
  new event id plays again; different kinds have independent cooldowns.
* ``mute(value=True)`` (alias ``pause``): immediately stops the automatic
  announcement, drops the pending slot and blocks new automatic playback.
  Event state and the seen set are untouched.  ``mute(False)`` resumes; old
  pending/skipped events are never replayed.
* ``stop(reason="")``: immediately stops the current playback and pending
  slot, records the sanitised reason token, keeps ``muted`` and ``seen``.
* ``reset()``: stops playback, clears pending and seen, restores
  ``muted=False`` and resets the state (disarm / exit / privacy / new round).
* ``busy`` is a public optional callable; ``True`` means a human intercom or
  shouting session owns the speaker.  It is checked on offer and before every
  chunk.  Busy never queues a delayed replay and never causes the announcer to
  write to the shared speaker.
* ``state`` returns a desensitised dict of booleans, digits, fixed outcome
  tokens and the caller-provided event id.  No prompt text, file paths or
  credentials are included.  ``result="played"`` only means the audio
  adapter's ``write`` calls returned; it does not prove anyone heard it, so
  ``heard="unverified"`` is recorded alongside.

Results: ``played``, ``skipped_busy``, ``skipped_muted``, ``missing_asset``,
``failed``, ``interrupted`` and (when the single pending slot already holds a
same-or-higher priority task) ``skipped_pending_full``.

Every playback attempt that touched the audio adapter calls ``audio.stop()``
once when it ends -- normal completion, write exception, preemption,
``stop``, ``mute`` or ``reset`` -- so the shared adapter restores the original
volume.  Operations that find no active playback do not call ``audio.stop()``
so an unrelated human intercom is never interrupted by this module.
"""
from collections import OrderedDict
from pathlib import Path
import re
import threading
import time


# Smaller number means higher priority.
PRIORITY = {"fire": 1, "smoke": 2, "cover": 3, "person": 4, "more": 5}

# This is also the source text used by the offline audio generator.
PHRASES = {
    "fire": "检测到疑似火焰，请核实。",
    "smoke": "检测到疑似烟雾，请核实。",
    "cover": "镜头疑似被遮挡，请检查。",
    "person": "检测到人员进入。",
    "more": "检测到人数增加。",
}

ASSET_FILES = {kind: kind + ".pcm" for kind in PRIORITY}

SEEN_LIMIT = 256
DEFAULT_CHUNK_BYTES = 4096  # 128 ms of 16 kHz mono S16_LE audio
DEFAULT_CHUNK_DELAY = 0.115
STREAM_LEAD_CHUNKS = 3
STREAM_TAIL_CHUNKS = 2
STREAM_PACE = 0.8
STREAM_DRAIN_MARGIN = 0.2
DEFAULT_ASSETS_DIR = Path(__file__).resolve().parent / "alert_audio"
HEARD_UNVERIFIED = "unverified"

# Fixed outcome tokens are safe to expose in telemetry/state.
_REASON_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")


def _reason_token(reason, default="stopped"):
    """Return a fixed-vocabulary reason token; never arbitrary caller text."""
    if isinstance(reason, str):
        text = reason.strip()
        if not text:
            return default
        if _REASON_TOKEN.fullmatch(text):
            return text
    return "other"


class Announcer:
    """Asynchronous local automatic voice announcer with priority/preemption."""

    def __init__(self, audio, assets_dir=None, *, clock=time.monotonic, busy=None,
                 chunk_bytes=DEFAULT_CHUNK_BYTES, chunk_delay=DEFAULT_CHUNK_DELAY):
        if not callable(getattr(audio, "write", None)) or not callable(getattr(audio, "stop", None)):
            raise TypeError("audio must provide write(pcm) and stop()")
        if isinstance(chunk_bytes, bool) or not isinstance(chunk_bytes, int) or chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be a positive integer")
        if isinstance(chunk_delay, bool) or not isinstance(chunk_delay, (int, float)) or chunk_delay < 0:
            raise ValueError("chunk_delay must be non-negative")
        self.audio = audio
        self.assets_dir = Path(assets_dir) if assets_dir is not None else DEFAULT_ASSETS_DIR
        self.clock = clock if clock is not None else time.monotonic
        self.busy = busy  # public: Monitor may reassign at runtime
        self.chunk_bytes = chunk_bytes
        self.chunk_delay = float(chunk_delay)

        self._cond = threading.Condition(threading.RLock())
        self._muted = False
        self._current = None
        self._pending = None
        self._last = None
        self._last_stop_reason = None
        self._seen = OrderedDict()
        self._thread = threading.Thread(target=self._run, name="edge-auto-announcer", daemon=True)
        self._thread.start()

    # ----- public API -------------------------------------------------------

    def announce(self, event_id, kind):
        """Offer one automatic event.  Returns True only when newly accepted."""
        if event_id is None or not isinstance(kind, str):
            return False
        priority = PRIORITY.get(kind)
        if priority is None:
            return False
        requested_at = self.clock()
        with self._cond:
            try:
                if event_id in self._seen:
                    return False
            except TypeError:
                return False
            self._remember_locked(event_id)
            if self._muted:
                self._record_skipped_locked(event_id, kind, priority, "skipped_muted", "muted", requested_at)
                return False
            if self._busy_now():
                self._record_skipped_locked(event_id, kind, priority, "skipped_busy", "busy", requested_at)
                return False

        # File I/O stays outside the lock and cannot block the worker thread.
        data, error_result, error_reason = self._load_asset(kind)
        if data is None:
            with self._cond:
                if self._muted:
                    self._record_skipped_locked(event_id, kind, priority, "skipped_muted", "muted", self.clock())
                elif self._busy_now():
                    self._record_skipped_locked(event_id, kind, priority, "skipped_busy", "busy", self.clock())
                else:
                    self._record_skipped_locked(event_id, kind, priority, error_result, error_reason, self.clock())
            return False

        task = {
            "event_id": event_id,
            "kind": kind,
            "priority": priority,
            "data": data,
            "requested_at": requested_at,
            "started_at": None,
            "ended_at": None,
            "chunks": 0,
            "attempted": False,
            "stop_ok": None,
            "cancel": None,
            "result": None,
            "reason": None,
        }
        with self._cond:
            # State may have changed while the small asset was read.
            if self._muted:
                self._record_skipped_locked(event_id, kind, priority, "skipped_muted", "muted", self.clock())
                return False
            if self._busy_now():
                self._record_skipped_locked(event_id, kind, priority, "skipped_busy", "busy", self.clock())
                return False

            current = self._current
            preempt = current is not None and priority < current["priority"]
            if preempt and current["cancel"] is None:
                current["cancel"] = "preempted"

            pending = self._pending
            if pending is None or priority < pending["priority"]:
                self._pending = task
                accepted = True
            else:
                # Keep the single highest-priority pending task; never let a
                # lower (or equal) priority event displace it.
                self._record_skipped_locked(
                    event_id, kind, priority, "skipped_pending_full", "pending_occupied", self.clock())
                accepted = False
            self._cond.notify_all()
            return accepted

    def mute(self, value=True):
        """Pause/resume local automatic announcements (alias: ``pause``)."""
        value = bool(value)
        with self._cond:
            if value:
                self._muted = True
                pending = self._pending
                self._pending = None
                if self._current is None and pending is not None:
                    self._finish_without_play_locked(pending, "skipped_muted", "muted")
                current = self._current
                if current is not None and current["cancel"] is None:
                    current["cancel"] = "muted"
                self._cond.notify_all()
            else:
                self._muted = False
                self._cond.notify_all()

    pause = mute

    def stop(self, reason=""):
        """Immediately stop current playback and clear the pending slot."""
        token = _reason_token(reason, "stopped")
        with self._cond:
            self._last_stop_reason = token
            current = self._current
            pending = self._pending
            self._pending = None
            if current is None and pending is not None:
                self._finish_without_play_locked(pending, "interrupted", token)
            if current is not None and current["cancel"] is None:
                current["cancel"] = token
            self._cond.notify_all()

    def reset(self):
        """Stop, clear pending/seen and restore muted=False for a new round."""
        with self._cond:
            self._muted = False
            self._pending = None
            self._seen.clear()
            self._last = None
            self._last_stop_reason = None
            current = self._current
            if current is not None and current["cancel"] is None:
                current["cancel"] = "reset"
            self._cond.notify_all()

    def wait_idle(self, timeout=2.0):
        """Wait until nothing is playing or pending.  Returns True when idle."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._current is not None or self._pending is not None:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
            return True

    @property
    def state(self):
        """Return a fresh desensitised snapshot (fixed tokens and numbers)."""
        with self._cond:
            return {
                "muted": self._muted,
                "current": self._task_view(self._current),
                "pending": self._task_view(self._pending),
                "last": dict(self._last) if self._last is not None else None,
                "stop_reason": self._last_stop_reason,
                "seen": len(self._seen),
            }

    # ----- internals --------------------------------------------------------

    def _remember_locked(self, event_id):
        self._seen[event_id] = True
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)

    def _busy_now(self):
        busy = self.busy
        if busy is None:
            return False
        try:
            return bool(busy())
        except Exception:
            # If occupancy cannot be established, do not compete with a
            # possible human intercom.
            return True

    def _load_asset(self, kind):
        path = self.assets_dir / ASSET_FILES[kind]
        try:
            if not path.is_file():
                return None, "missing_asset", "missing"
            data = path.read_bytes()
        except OSError:
            return None, "failed", "asset_unreadable"
        if not data or len(data) % 2:
            # 16 kHz mono S16_LE PCM must be non-empty and contain whole samples.
            return None, "failed", "invalid_asset"
        return data, None, None

    @staticmethod
    def _record_from_task(task):
        return {
            "event_id": task["event_id"],
            "kind": task["kind"],
            "priority": task["priority"],
            "result": task["result"],
            "reason": task["reason"],
            "chunks": task["chunks"],
            "requested_at": task["requested_at"],
            "started_at": task["started_at"],
            "ended_at": task["ended_at"],
            "heard": HEARD_UNVERIFIED if task["result"] == "played" else None,
            "stop_ok": task["stop_ok"],
        }

    @staticmethod
    def _task_view(task):
        if task is None:
            return None
        return {
            "event_id": task["event_id"],
            "kind": task["kind"],
            "priority": task["priority"],
            "requested_at": task["requested_at"],
            "started_at": task["started_at"],
            "chunks": task["chunks"],
        }

    def _make_skip_record(self, event_id, kind, priority, result, reason, at):
        return {
            "event_id": event_id,
            "kind": kind,
            "priority": priority,
            "result": result,
            "reason": reason,
            "chunks": 0,
            "requested_at": at,
            "started_at": None,
            "ended_at": self.clock(),
            "heard": None,
            "stop_ok": None,
        }

    def _record_skipped_locked(self, event_id, kind, priority, result, reason, requested_at):
        self._last = self._make_skip_record(event_id, kind, priority, result, reason, requested_at)

    def _finish_without_play_locked(self, task, result, reason):
        task["result"] = result
        task["reason"] = reason
        task["ended_at"] = self.clock()
        if self._current is task:
            self._current = None
        self._last = self._record_from_task(task)
        self._cond.notify_all()

    def _cancel_reason_locked(self, task):
        if task["cancel"] is not None:
            return task["cancel"]
        if self._muted:
            return "muted"
        return None

    def _wait_interruptible(self, task, delay):
        if delay <= 0:
            with self._cond:
                return self._cancel_reason_locked(task)
        deadline = time.monotonic() + delay
        with self._cond:
            while True:
                reason = self._cancel_reason_locked(task)
                if reason is not None:
                    return reason
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def _safe_audio_stop(self):
        try:
            self.audio.stop()
            return True
        except Exception:
            return False

    def _run(self):
        while True:
            with self._cond:
                while self._pending is None:
                    self._cond.wait()
                task = self._pending
                self._pending = None
                self._current = task
                if self._muted:
                    self._finish_without_play_locked(task, "skipped_muted", "muted")
                    continue
                if self._busy_now():
                    self._finish_without_play_locked(task, "skipped_busy", "busy")
                    continue
                task["started_at"] = self.clock()
            self._play(task)

    def _play(self, task):
        audio = self.audio
        data = task["data"]
        result, reason = "played", "completed"
        hardware = callable(getattr(audio, "drain", None))
        streaming = self.chunk_bytes == DEFAULT_CHUNK_BYTES and self.chunk_delay > 0
        if streaming:
            # Prime the asynchronous player and keep a small lead so Python
            # scheduling jitter does not starve the audio queue between blocks.
            lead = 2 if hardware else STREAM_LEAD_CHUNKS
            tail = 3 if hardware else STREAM_TAIL_CHUNKS
            data = bytes(self.chunk_bytes * lead) + data + bytes(self.chunk_bytes * tail)
        fed_seconds = 0.0
        try:
            for offset in range(0, len(data), self.chunk_bytes):
                # Busy is checked before every chunk; do not touch the shared
                # speaker when a human intercom owns it.
                if self._busy_now():
                    result, reason = "interrupted", "busy"
                    break
                with self._cond:
                    cancel = self._cancel_reason_locked(task)
                    if cancel is not None:
                        result, reason = "interrupted", cancel
                        break
                    # From here on this attempt owns (or may have touched) the
                    # shared audio adapter, so its finally must call stop().
                    task["attempted"] = True
                chunk = data[offset:offset + self.chunk_bytes]
                try:
                    audio.write(chunk)
                except Exception:
                    result, reason = "failed", "write_failed"
                    break
                with self._cond:
                    task["chunks"] += 1
                if streaming:
                    delay = 0.0 if hardware else len(chunk) / 32000 * STREAM_PACE
                else:
                    delay = self.chunk_delay
                fed_seconds += delay
                cancel = self._wait_interruptible(task, delay)
                if cancel is not None:
                    result, reason = "interrupted", cancel
                    break
            if result == "played" and streaming:
                if hardware:
                    def keep_ok():
                        if self._busy_now():
                            return False
                        with self._cond:
                            return self._cancel_reason_locked(task) is None
                    timeout = max(3.0, len(data) / 32000 + 2.0)
                    if not audio.drain(keep=keep_ok, timeout=timeout):
                        with self._cond:
                            cancel = self._cancel_reason_locked(task)
                        if cancel is not None:
                            result, reason = "interrupted", cancel
                        elif self._busy_now():
                            result, reason = "interrupted", "busy"
                    elif result == "played":
                        # Let the device DAC flush the trailing silence before reset.
                        cancel = self._wait_interruptible(task, 0.2)
                        if cancel is not None:
                            result, reason = "interrupted", cancel
                else:
                    drain = max(0.45, len(data) / 32000 - fed_seconds + STREAM_DRAIN_MARGIN)
                    cancel = self._wait_interruptible(task, drain)
                    if cancel is not None:
                        result, reason = "interrupted", cancel
        except Exception:
            # Never let an unexpected adapter/clock error kill the worker.
            result, reason = "failed", "internal_error"
        finally:
            stop_ok = True
            if task["attempted"]:
                stop_ok = self._safe_audio_stop()
            task["stop_ok"] = stop_ok if task["attempted"] else None
            if result == "played" and not stop_ok:
                result, reason = "failed", "stop_failed"
            with self._cond:
                task["ended_at"] = self.clock()
                task["result"] = result
                task["reason"] = reason
                if self._current is task:
                    self._current = None
                self._last = self._record_from_task(task)
                self._cond.notify_all()

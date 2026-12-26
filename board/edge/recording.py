"""Bounded recording lifecycle independent of camera, encoder and Feishu I/O.

The hardware adapter owns frame acquisition, hardware encoding, muxing and
file removal. This controller owns consent checks, lifetime, single-owner
state, artifact validation and the no-automatic-retry upload boundary.
"""
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
import stat
import threading
import time


@dataclass(frozen=True)
class RecordingLimits:
    allowed_durations_ms: tuple[int, ...] = (15_000, 30_000, 60_000)
    min_duration_ms: int = 500
    max_bytes: int = 30 * 1024 * 1024
    duration_tolerance_ms: int = 1_000


@dataclass(frozen=True)
class RecordingArtifact:
    path: Path
    duration_ms: int
    size_bytes: int
    has_video: bool
    has_audio: bool


@dataclass(frozen=True)
class RecordingAction:
    ok: bool
    state: str
    code: str
    warning: str = ""
    ticket: str | None = None
    owner: str | None = None


_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")


def _safe_code(value, fallback="failed"):
    return value if isinstance(value, str) and _SAFE_CODE.fullmatch(value) else fallback


class RecordingController:
    """Drive one bounded recording at a time.

    ``backend.start`` must acquire the camera and microphone or fail without
    opening either resource. It must never share an already-open recorder
    with KWS, live listening or speaker playback. ``finish`` returns an MP4
    artifact and closes the hardware. ``cancel`` closes and removes partial
    files. The controller never calls ``upload`` more than once per ticket.
    """

    def __init__(self, backend, upload, *, limits=None, clock=None):
        self.backend = backend
        self.upload = upload
        self.limits = limits or RecordingLimits()
        self._clock = clock or (lambda: time.monotonic_ns() // 1_000_000)
        self._last_now_ms = None
        self._lock = threading.RLock()
        self._state = "idle"
        self._code = "idle"
        self._ticket = None
        self._owner = None
        self._chat_id = None
        self._permitted = None
        self._requested_ms = 0
        self._started_ms = None
        self._artifact = None
        self._warning = ""
        self._release_terminal_state = None
        self._release_terminal_code = None
        self._upload_cancelled = False

    def _action(self, ok, code=None, *, ticket=False, owner=False):
        return RecordingAction(
            ok=bool(ok), state=self._state, code=code or self._code,
            warning=self._warning,
            ticket=self._ticket if ticket else None,
            owner=self._owner if owner else None,
        )

    def _now(self, now_ms):
        if now_ms is None:
            now_ms = self._clock()
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("invalid clock")
        if self._last_now_ms is not None and now_ms < self._last_now_ms:
            raise ValueError("clock regressed")
        self._last_now_ms = now_ms
        return now_ms

    @staticmethod
    def _identifier(value, maximum=128):
        return (isinstance(value, str) and 0 < len(value) <= maximum
                and value.strip() == value and "\x00" not in value
                and "\n" not in value and "\r" not in value)

    @staticmethod
    def _permission(callback):
        if not callable(callback):
            return False
        try:
            return callback() is True
        except Exception:
            return False

    def _clear_active(self, *, keep_artifact=False):
        self._ticket = None
        self._owner = None
        self._chat_id = None
        self._permitted = None
        self._requested_ms = 0
        self._started_ms = None
        if not keep_artifact:
            self._artifact = None

    def _release_failed(self, terminal_state, terminal_code, warning):
        self._release_terminal_state = terminal_state
        self._release_terminal_code = _safe_code(terminal_code)
        self._clear_active()
        self._state = "release_required"
        self._code = "cancel_failed"
        self._warning = _safe_code(warning, "backend_cancel_failed")
        return self._action(False)

    def _cancel_backend(self, terminal_state, terminal_code):
        try:
            self.backend.cancel()
        except Exception:
            return self._release_failed(
                terminal_state, terminal_code, "backend_cancel_failed")
        self._clear_active()
        self._state = terminal_state
        self._code = _safe_code(terminal_code)
        self._warning = ""
        return None

    def _finish_with_failure(self, code):
        failed = self._cancel_backend("failed", code)
        return failed if failed is not None else self._action(False)

    def start(self, *, owner, chat_id, duration_ms, permitted, now_ms=None):
        """Start after the caller has authenticated one private-chat viewer."""
        with self._lock:
            if self._state == "release_required":
                return self._action(False, "release_required")
            if self._state in ("recording", "ready", "uploading"):
                return self._action(False, "busy")
            if self._artifact is not None:
                return self._action(False, "cleanup_required")
            if type(duration_ms) is not int \
                    or duration_ms not in self.limits.allowed_durations_ms:
                return self._action(False, "invalid_duration")
            if not self._identifier(owner) or not self._identifier(chat_id):
                return self._action(False, "invalid_owner")
            if not self._permission(permitted):
                return self._action(False, "not_permitted")
            try:
                now_ms = self._now(now_ms)
            except Exception:
                return self._action(False, "invalid_clock")
            try:
                self.backend.start(duration_ms=duration_ms)
            except Exception:
                # A backend may fail after opening only one of camera/audio.
                # Always give it the same cancel path used by other failures.
                failed = self._cancel_backend("failed", "backend_unavailable")
                return failed if failed is not None else self._action(False)
            self._ticket = secrets.token_urlsafe(18)
            self._owner = owner
            self._chat_id = chat_id
            self._permitted = permitted
            self._requested_ms = duration_ms
            self._started_ms = now_ms
            self._artifact = None
            self._warning = ""
            self._state = "recording"
            self._code = "recording"
            return self._action(True, ticket=True, owner=True)

    def _active(self, ticket):
        return (self._state == "recording" and isinstance(ticket, str)
                and secrets.compare_digest(ticket, self._ticket or ""))

    def _authorization_lost(self):
        return not self._permission(self._permitted)

    def _append(self, ticket, value, now_ms, method, empty_code):
        with self._lock:
            if not self._active(ticket):
                return self._action(False, "not_recording")
            if self._authorization_lost():
                self._cancel_locked("authorization_changed")
                return self._action(False)
            if not isinstance(value, bytes) or not value:
                return self._action(False, empty_code)
            try:
                now_ms = self._now(now_ms)
            except Exception:
                return self._finish_with_failure("clock_regressed")
            if now_ms - self._started_ms >= self._requested_ms:
                return self._finalize_locked()
            try:
                getattr(self.backend, method)(value)
            except Exception:
                return self._finish_with_failure("capture_failed")
            return self._action(True)

    def add_video(self, ticket, frame, *, now_ms=None):
        return self._append(ticket, frame, now_ms, "write_video", "empty_video")

    def add_audio(self, ticket, pcm, *, now_ms=None):
        return self._append(ticket, pcm, now_ms, "write_audio", "empty_audio")

    def advance(self, now_ms=None):
        with self._lock:
            if self._state != "recording":
                return self._action(self._state == "ready", "not_recording")
            try:
                now_ms = self._now(now_ms)
            except Exception:
                return self._finish_with_failure("clock_regressed")
            if self._authorization_lost():
                self._cancel_locked("authorization_changed")
                return self._action(False)
            if now_ms - self._started_ms >= self._requested_ms:
                return self._finalize_locked()
            return self._action(True)

    def stop(self, ticket, *, now_ms=None):
        with self._lock:
            if not self._active(ticket):
                code = "not_ready" if self._state == "ready" else "not_active"
                return self._action(False, code)
            try:
                now_ms = self._now(now_ms)
            except Exception:
                return self._finish_with_failure("clock_regressed")
            if self._authorization_lost():
                self._cancel_locked("authorization_changed")
                return self._action(False)
            if now_ms - self._started_ms < self.limits.min_duration_ms:
                return self._finish_with_failure("too_short")
            return self._finalize_locked()

    def _finalize_locked(self):
        try:
            artifact = self.backend.finish()
        except Exception:
            return self._finish_with_failure("finalize_failed")
        code = self._validate(artifact)
        if code:
            return self._cleanup_for_terminal(artifact, "failed", code)
        self._artifact = artifact
        self._state = "ready"
        self._code = "ready"
        return self._action(True)

    def _validate(self, artifact):
        if not isinstance(artifact, RecordingArtifact):
            return "invalid_artifact"
        if type(artifact.duration_ms) is not int \
                or not self.limits.min_duration_ms <= artifact.duration_ms \
                <= self._requested_ms + self.limits.duration_tolerance_ms:
            return "invalid_duration"
        if not artifact.has_video:
            return "video_missing"
        if not artifact.has_audio:
            return "audio_missing"
        if type(artifact.size_bytes) is not int or artifact.size_bytes <= 0:
            return "invalid_file"
        if artifact.size_bytes > self.limits.max_bytes:
            return "too_large"
        try:
            path = Path(artifact.path)
            info = path.lstat()
        except (OSError, TypeError, ValueError):
            return "file_missing"
        if not stat.S_ISREG(info.st_mode) or path.is_symlink():
            return "invalid_file"
        if info.st_size != artifact.size_bytes:
            return "size_mismatch"
        if info.st_size > self.limits.max_bytes:
            return "too_large"
        return ""

    def _cleanup(self, artifact):
        if artifact is None:
            return True
        try:
            self.backend.cleanup(artifact.path)
            self._artifact = None
            self._warning = ""
            return True
        except Exception:
            self._warning = "cleanup_failed"
            self._artifact = artifact
            return False

    def _cleanup_for_terminal(self, artifact, state, code, *, ok=False):
        cleaned = self._cleanup(artifact)
        self._clear_active(keep_artifact=self._artifact is not None)
        self._state = state
        self._code = _safe_code(code)
        return self._action(ok and cleaned)

    def cleanup_pending(self):
        """Retry deletion of the last artifact without reopening hardware."""
        with self._lock:
            if self._state not in ("complete", "failed", "cancelled", "unknown"):
                return False
            if self._artifact is None:
                return True
            artifact = self._artifact
            try:
                self.backend.cleanup(artifact.path)
            except Exception:
                self._warning = "cleanup_failed"
                return False
            self._artifact = None
            self._warning = ""
            return True

    def retry_release(self):
        """Retry a failed backend cancellation and keep new work blocked."""
        with self._lock:
            if self._state != "release_required":
                return self._action(False, "not_required")
            terminal_state = self._release_terminal_state
            terminal_code = self._release_terminal_code
            try:
                self.backend.cancel()
            except Exception:
                self._warning = "backend_cancel_failed"
                return self._action(False)
            self._release_terminal_state = None
            self._release_terminal_code = None
            self._state = terminal_state
            self._code = terminal_code
            self._warning = ""
            return self._action(terminal_state == "cancelled")

    def deliver(self, ticket):
        """Upload a ready artifact once. Unknown means do not automatically retry."""
        with self._lock:
            if self._state != "ready" or not isinstance(ticket, str) \
                    or not secrets.compare_digest(ticket, self._ticket or ""):
                return self._action(False, "not_ready")
            if self._authorization_lost():
                self._cancel_locked("authorization_changed")
                return self._action(False)
            artifact = self._artifact
            self._state = "uploading"
            self._code = "uploading"
            self._upload_cancelled = False
            chat_id = self._chat_id

        def still_fresh():
            with self._lock:
                return (self._state == "uploading"
                        and self._artifact is artifact
                        and not self._upload_cancelled
                        and not self._authorization_lost())

        try:
            receipt = self.upload(chat_id, artifact, still_fresh=still_fresh)
            status = getattr(receipt, "status", None)
        except Exception:
            status = "unknown"
        if status not in ("accepted", "failed", "unknown"):
            status = "unknown"
        with self._lock:
            upload_cancelled = self._upload_cancelled
            self._upload_cancelled = False
            if status == "failed" and upload_cancelled:
                return self._cleanup_for_terminal(
                    artifact, "cancelled", "closed")
            if status == "failed" and self._authorization_lost():
                return self._cleanup_for_terminal(
                    artifact, "cancelled", "authorization_changed")
            terminal_state = "complete" if status == "accepted" else status
            return self._cleanup_for_terminal(
                artifact, terminal_state, status, ok=status == "accepted")

    def _cancel_locked(self, reason):
        failed = self._cancel_backend("cancelled", reason)
        return failed if failed is not None else self._action(True)

    def cancel(self, ticket, reason="cancelled", *, now_ms=None):
        with self._lock:
            if not self._active(ticket):
                return self._action(False, "not_active")
            return self._cancel_locked(reason)

    def discard(self, ticket, reason="discarded"):
        """Delete a stopped artifact without uploading it."""
        with self._lock:
            if (self._state != "ready" or not isinstance(ticket, str)
                    or not secrets.compare_digest(ticket, self._ticket or "")):
                return self._action(False, "not_ready")
            artifact = self._artifact
            return self._cleanup_for_terminal(
                artifact, "cancelled", _safe_code(reason, "discarded"), ok=True)

    def close(self):
        with self._lock:
            if self._state == "recording":
                self._cancel_locked("closed")
            elif self._state == "ready" and self._ticket is not None:
                artifact = self._artifact
                self._cleanup_for_terminal(artifact, "cancelled", "closed")
            elif self._state == "uploading":
                # The synchronous platform call cannot be interrupted, but
                # its pre-send freshness check must fail after close().
                self._upload_cancelled = True
            if self._state == "release_required":
                self.retry_release()
            if self._artifact is not None and self._state != "uploading":
                self.cleanup_pending()

    def view(self):
        """Return only safe state, never a path, chat ID, owner or ticket."""
        with self._lock:
            return {
                "state": self._state,
                "code": self._code,
                "warning": self._warning,
                "duration_ms": self._requested_ms,
            }

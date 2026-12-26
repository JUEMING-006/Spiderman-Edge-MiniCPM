"""Offline contract for bounded, operator-started recordings with sound."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from board.edge.recording import (
    RecordingArtifact,
    RecordingController,
    RecordingLimits,
)


class FakeBackend:
    def __init__(self, folder, *, audio=True, video=True, size=None):
        self.folder = Path(folder)
        self.audio = audio
        self.video = video
        self.size = size
        self.started = 0
        self.cancelled = 0
        self.finished = 0
        self.cleaned = []
        self.cleanup_error = False
        self.cancel_error = False
        self.durations = []
        self.frames = []
        self.audio_blocks = []
        self.path = self.folder / "recording.mp4"

    def start(self, *, duration_ms):
        self.started += 1
        self.durations.append(duration_ms)

    def write_video(self, frame):
        self.frames.append(frame)

    def write_audio(self, pcm):
        self.audio_blocks.append(pcm)

    def finish(self):
        self.finished += 1
        self.path.write_bytes(b"\x00\x00\x00\x18ftypmp42synthetic")
        size = self.path.stat().st_size if self.size is None else self.size
        return RecordingArtifact(
            path=self.path, duration_ms=3000, size_bytes=size,
            has_video=self.video, has_audio=self.audio,
        )

    def cancel(self):
        self.cancelled += 1
        if self.cancel_error:
            raise OSError("synthetic cancel failure")
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def cleanup(self, path):
        self.cleaned.append(Path(path))
        if self.cleanup_error:
            raise OSError("synthetic cleanup failure")
        Path(path).unlink(missing_ok=True)


class RecordingControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.backend = FakeBackend(self.folder)
        self.uploads = []
        self.controller = RecordingController(
            self.backend,
            upload=self.upload,
            limits=RecordingLimits(),
            clock=lambda: 0,
        )

    def upload(self, chat_id, artifact, *, still_fresh):
        self.uploads.append((chat_id, Path(artifact.path)))
        self.assert_fresh(still_fresh)
        return SimpleNamespace(status="accepted", message_id="om_recording")

    def assert_fresh(self, still_fresh):
        if still_fresh() is not True:
            raise AssertionError("upload called without fresh authorization")

    def start(self, **changes):
        options = {
            "owner": "viewer-one", "chat_id": "oc_private",
            "duration_ms": 15000, "permitted": lambda: True, "now_ms": 1000,
        }
        options.update(changes)
        return self.controller.start(**options)

    def test_start_requires_explicit_permission_known_duration_and_one_owner(self):
        for duration in (0, 1, 14999, 15001, 90000, True, "15000"):
            result = self.start(duration_ms=duration)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, "invalid_duration")
        denied = self.start(permitted=lambda: False)
        self.assertEqual((denied.ok, denied.code), (False, "not_permitted"))
        self.assertEqual(self.backend.started, 0)

        first = self.start()
        self.assertTrue(first.ok)
        self.assertEqual(first.state, "recording")
        self.assertEqual(self.backend.durations, [15000])
        second = self.start(owner="viewer-two")
        self.assertEqual((second.ok, second.code), (False, "busy"))
        self.assertEqual(self.backend.started, 1)
        self.assertEqual(first.owner, "viewer-one")

    def test_partial_backend_start_failure_runs_cancel_and_never_uploads(self):
        backend = FakeBackend(self.folder)

        def fail_after_open(*, duration_ms):
            backend.started += 1
            backend.durations.append(duration_ms)
            raise OSError("synthetic partial open")

        backend.start = fail_after_open
        controller = RecordingController(backend, upload=self.upload)
        result = controller.start(
            owner="viewer", chat_id="oc_private", duration_ms=15000,
            permitted=lambda: True, now_ms=1000)
        self.assertEqual((result.ok, result.state, result.code),
                         (False, "failed", "backend_unavailable"))
        self.assertEqual(backend.started, 1)
        self.assertEqual(backend.cancelled, 1)
        self.assertEqual(controller.deliver(result.ticket).code, "not_ready")

    def test_partial_start_cancel_failure_stays_blocked_until_retry(self):
        backend = FakeBackend(self.folder)
        backend.cancel_error = True

        def fail_after_open(*, duration_ms):
            backend.started += 1
            backend.durations.append(duration_ms)
            raise OSError("synthetic partial open")

        backend.start = fail_after_open
        controller = RecordingController(backend, upload=self.upload)
        result = controller.start(
            owner="viewer", chat_id="oc_private", duration_ms=15000,
            permitted=lambda: True, now_ms=1000)
        self.assertEqual(
            (result.ok, result.state, result.code, result.warning),
            (False, "release_required", "cancel_failed", "backend_cancel_failed"))
        self.assertEqual(backend.cancelled, 1)
        self.assertEqual(controller.start(
            owner="viewer", chat_id="oc_private", duration_ms=15000,
            permitted=lambda: True, now_ms=1100).code, "release_required")

        backend.cancel_error = False
        released = controller.retry_release()
        self.assertEqual(
            (released.ok, released.state, released.code),
            (False, "failed", "backend_unavailable"))

    def test_stop_finalizes_valid_audio_video_then_uploads_once_and_cleans(self):
        ticket = self.start().ticket
        self.assertTrue(self.controller.add_video(ticket, b"frame", now_ms=1100).ok)
        self.assertTrue(self.controller.add_audio(ticket, b"pcm", now_ms=1200).ok)
        stopped = self.controller.stop(ticket, now_ms=1700)
        self.assertTrue(stopped.ok)
        self.assertEqual(stopped.state, "ready")
        self.assertEqual(self.backend.frames, [b"frame"])
        self.assertEqual(self.backend.audio_blocks, [b"pcm"])
        self.assertEqual(self.uploads, [])

        sent = self.controller.deliver(ticket)
        self.assertTrue(sent.ok)
        self.assertEqual(sent.state, "complete")
        self.assertEqual(self.uploads, [("oc_private", self.backend.path)])
        self.assertEqual(self.backend.cleaned, [self.backend.path])
        self.assertFalse(self.backend.path.exists())

        again = self.controller.deliver(ticket)
        self.assertEqual((again.ok, again.code), (False, "not_ready"))
        self.assertEqual(len(self.uploads), 1)

    def test_permission_loss_cancels_before_upload_and_deletes_partial_file(self):
        allowed = [True]
        ticket = self.start(permitted=lambda: allowed[0]).ticket
        allowed[0] = False
        result = self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.assertEqual((result.ok, result.state, result.code),
                         (False, "cancelled", "authorization_changed"))
        self.assertEqual(self.backend.cancelled, 1)
        self.assertEqual(self.controller.deliver(ticket).code, "not_ready")
        self.assertEqual(self.uploads, [])

    def test_timeout_finalizes_without_unbounded_capture(self):
        ticket = self.start(duration_ms=15000, now_ms=1000).ticket
        self.controller.add_video(ticket, b"one", now_ms=2000)
        self.controller.add_audio(ticket, b"pcm", now_ms=2000)
        result = self.controller.advance(16000)
        self.assertTrue(result.ok)
        self.assertEqual(result.state, "ready")
        late = self.controller.add_video(ticket, b"late", now_ms=16001)
        self.assertEqual((late.ok, late.code), (False, "not_recording"))
        self.assertEqual(self.backend.frames, [b"one"])

    def test_missing_track_or_invalid_file_is_deleted_and_never_uploaded(self):
        for backend, code in (
            (FakeBackend(self.folder, audio=False), "audio_missing"),
            (FakeBackend(self.folder, video=False), "video_missing"),
            (FakeBackend(self.folder, size=999_999_999), "too_large"),
        ):
            with self.subTest(code=code):
                controller = RecordingController(
                    backend, upload=self.upload, clock=lambda: 0)
                ticket = controller.start(
                    owner="viewer", chat_id="oc_private", duration_ms=15000,
                    permitted=lambda: True, now_ms=1000).ticket
                controller.add_video(ticket, b"frame", now_ms=1100)
                controller.add_audio(ticket, b"pcm", now_ms=1100)
                result = controller.stop(ticket, now_ms=1700)
                self.assertEqual((result.ok, result.state, result.code),
                                 (False, "failed", code))
                self.assertFalse(backend.path.exists())
                self.assertEqual(controller.deliver(ticket).code, "not_ready")
                self.assertEqual(self.uploads, [])

    def test_disconnect_cancel_never_uploads_or_reopens_old_ticket(self):
        ticket = self.start().ticket
        result = self.controller.cancel(ticket, "page_disconnected", now_ms=1200)
        self.assertEqual((result.ok, result.state, result.code),
                         (True, "cancelled", "page_disconnected"))
        self.assertEqual(self.backend.cancelled, 1)
        self.assertEqual(self.controller.stop(ticket, now_ms=1300).code, "not_active")
        self.assertEqual(self.uploads, [])

    def test_upload_failure_and_unknown_are_terminal_and_never_retried(self):
        for status in ("failed", "unknown"):
            with self.subTest(status=status):
                backend = FakeBackend(self.folder)
                calls = []

                def upload(chat_id, artifact, *, still_fresh, status=status):
                    self.assert_fresh(still_fresh)
                    calls.append((chat_id, Path(artifact.path)))
                    return SimpleNamespace(status=status)

                controller = RecordingController(backend, upload=upload)
                ticket = controller.start(
                    owner="viewer", chat_id="oc_private", duration_ms=15000,
                    permitted=lambda: True, now_ms=1000).ticket
                controller.add_video(ticket, b"frame", now_ms=1100)
                controller.add_audio(ticket, b"pcm", now_ms=1100)
                controller.stop(ticket, now_ms=1700)
                result = controller.deliver(ticket)
                self.assertEqual(result.state, status)
                self.assertFalse(result.ok)
                self.assertEqual(controller.deliver(ticket).code, "not_ready")
                self.assertEqual(len(calls), 1)
                self.assertFalse(backend.path.exists())

    def test_revocation_after_stop_blocks_upload(self):
        allowed = [True]
        ticket = self.start(permitted=lambda: allowed[0]).ticket
        self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.controller.add_audio(ticket, b"pcm", now_ms=1100)
        self.controller.stop(ticket, now_ms=1700)
        allowed[0] = False
        result = self.controller.deliver(ticket)
        self.assertEqual((result.ok, result.state, result.code),
                         (False, "cancelled", "authorization_changed"))
        self.assertEqual(self.uploads, [])
        self.assertFalse(self.backend.path.exists())

    def test_upload_rechecks_authorization_before_sending_media(self):
        allowed = [True]
        ticket = self.start(permitted=lambda: allowed[0]).ticket
        self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.controller.add_audio(ticket, b"pcm", now_ms=1100)
        self.controller.stop(ticket, now_ms=1700)
        seen = []

        def upload(chat_id, artifact, *, still_fresh):
            seen.append(still_fresh())
            allowed[0] = False
            seen.append(still_fresh())
            return SimpleNamespace(status="failed")

        self.controller.upload = upload
        result = self.controller.deliver(ticket)
        self.assertEqual(seen, [True, False])
        self.assertEqual(
            (result.ok, result.state, result.code),
            (False, "cancelled", "authorization_changed"))
        self.assertFalse(self.backend.path.exists())

    def test_close_during_upload_invalidates_pre_send_freshness(self):
        ticket = self.start().ticket
        self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.controller.add_audio(ticket, b"pcm", now_ms=1100)
        self.controller.stop(ticket, now_ms=1700)
        seen = []

        def upload(chat_id, artifact, *, still_fresh):
            seen.append(still_fresh())
            self.controller.close()
            seen.append(still_fresh())
            return SimpleNamespace(status="failed")

        self.controller.upload = upload
        result = self.controller.deliver(ticket)
        self.assertEqual(seen, [True, False])
        self.assertEqual(
            (result.ok, result.state, result.code),
            (False, "cancelled", "closed"))
        self.assertFalse(self.backend.path.exists())

    def test_cancel_failure_blocks_new_work_until_release_is_retried(self):
        allowed = [True]
        ticket = self.start(permitted=lambda: allowed[0]).ticket
        self.backend.cancel_error = True
        allowed[0] = False
        result = self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.assertEqual(
            (result.ok, result.state, result.code, result.warning),
            (False, "release_required", "cancel_failed", "backend_cancel_failed"))
        blocked = self.start()
        self.assertEqual((blocked.ok, blocked.code), (False, "release_required"))
        self.assertEqual(self.backend.started, 1)

        self.backend.cancel_error = False
        released = self.controller.retry_release()
        self.assertEqual(
            (released.ok, released.state, released.code),
            (True, "cancelled", "authorization_changed"))
        self.assertEqual(self.controller.view()["warning"], "")

    def test_cleanup_failure_retains_artifact_and_can_be_retried(self):
        ticket = self.start().ticket
        self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.controller.add_audio(ticket, b"pcm", now_ms=1100)
        self.controller.stop(ticket, now_ms=1700)
        self.backend.cleanup_error = True
        sent = self.controller.deliver(ticket)
        self.assertEqual(
            (sent.ok, sent.state, sent.code, sent.warning),
            (False, "complete", "accepted", "cleanup_failed"))
        self.assertTrue(self.backend.path.exists())
        blocked = self.start()
        self.assertEqual((blocked.ok, blocked.code), (False, "cleanup_required"))

        self.backend.cleanup_error = False
        self.assertTrue(self.controller.cleanup_pending())
        self.assertFalse(self.backend.path.exists())
        self.assertEqual(self.controller.view()["warning"], "")
        self.assertTrue(self.start(now_ms=2000).ok)

    def test_stopped_artifact_can_be_discarded_without_upload(self):
        ticket = self.start().ticket
        self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.controller.add_audio(ticket, b"pcm", now_ms=1100)
        self.controller.stop(ticket, now_ms=1700)
        discarded = self.controller.discard(ticket, "operator_cancelled")
        self.assertEqual(
            (discarded.ok, discarded.state, discarded.code),
            (True, "cancelled", "operator_cancelled"))
        self.assertEqual(self.uploads, [])
        self.assertFalse(self.backend.path.exists())

    def test_clock_regression_never_extends_or_corrupts_capture(self):
        ticket = self.start(now_ms=1000).ticket
        regressed = self.controller.add_video(ticket, b"frame", now_ms=999)
        self.assertEqual(
            (regressed.ok, regressed.state, regressed.code),
            (False, "failed", "clock_regressed"))
        self.assertEqual(self.backend.frames, [])
        self.assertEqual(self.backend.cancelled, 1)
        self.assertEqual(
            self.controller.add_video(ticket, b"frame", now_ms=1100).code,
            "not_recording")

    def test_ready_artifact_cannot_be_deleted_behind_delivery_state(self):
        ticket = self.start().ticket
        self.controller.add_video(ticket, b"frame", now_ms=1100)
        self.controller.add_audio(ticket, b"pcm", now_ms=1100)
        self.controller.stop(ticket, now_ms=1700)
        self.assertFalse(self.controller.cleanup_pending())
        self.assertTrue(self.backend.path.exists())
        self.assertEqual(self.start(now_ms=2000).code, "busy")
        self.assertEqual(self.controller.view()["state"], "ready")

    def test_invalid_start_clock_does_not_touch_backend(self):
        backend = FakeBackend(self.folder)
        controller = RecordingController(backend, upload=self.upload)
        self.assertEqual(controller.start(
            owner="viewer", chat_id="oc_private", duration_ms=15000,
            permitted=lambda: True, now_ms=-1).code, "invalid_clock")
        self.assertEqual((backend.started, backend.cancelled), (0, 0))


if __name__ == "__main__":
    unittest.main()

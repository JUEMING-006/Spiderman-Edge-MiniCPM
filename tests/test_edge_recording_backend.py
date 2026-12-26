"""Offline tests for the PineaCAM video/PCM recording adapter."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest

from board.edge.recording_backend import (
    MaixRecordingBackend,
    Mp4Muxer,
    inspect_mp4,
)
from board.edge.recording import RecordingController, RecordingLimits


class FakeLease:
    def __init__(self):
        self.entered = 0
        self.exited = 0

    @contextmanager
    def take(self):
        self.entered += 1
        try:
            yield
        finally:
            self.exited += 1


class FakeImage:
    pass


class FakeFormat:
    FMT_YVU420SP = "nv21"


class FakeVideoType:
    VIDEO_H264 = "h264"


class FakeCamera:
    instances = []

    def __init__(self, width, height, fmt):
        self.width = width
        self.height = height
        self.fmt = fmt
        self.skipped = 0
        self.frames = 0
        self.closed = False
        self.instances.append(self)

    def skip_frames(self, count):
        self.skipped += count

    def read(self, block_ms=0):
        if self.closed:
            raise OSError("camera closed")
        time.sleep(0.002)
        self.frames += 1
        return FakeImage()

    def close(self):
        self.closed = True

    def is_closed(self):
        return self.closed


class FakeEncoder:
    instances = []

    def __init__(self, path, *options):
        self.path = Path(path)
        self.options = options
        self.frames = 0
        self.closed = False
        self.path.write_bytes(b"synthetic-video-header")
        self.instances.append(self)

    def encode(self, frame):
        if self.closed:
            raise OSError("encoder closed")
        self.frames += 1
        with self.path.open("ab") as output:
            output.write(b"frame")
        return None

    def close(self):
        self.closed = True


class FakeAudioRecorder:
    instances = []

    def __init__(self, path, **options):
        self.path = path
        self.options = options
        self.chunks = 0
        self.finished = False
        self.current_volume = 100
        self.volumes = []
        self.instances.append(self)

    def volume(self, value=None):
        if value is not None:
            self.volumes.append(value)
            self.current_volume = value
        return self.current_volume

    def record(self, milliseconds):
        if self.finished:
            raise OSError("recorder finished")
        time.sleep(0.002)
        self.chunks += 1
        return b"\x01\x00" * 32

    def finish(self):
        self.finished = True
        return 0


class FakeModules:
    def __init__(self):
        FakeCamera.instances = []
        FakeEncoder.instances = []
        FakeAudioRecorder.instances = []
        self.camera = SimpleNamespace(Camera=FakeCamera)
        self.image = SimpleNamespace(Format=FakeFormat)
        self.video = SimpleNamespace(
            Encoder=FakeEncoder, VideoType=FakeVideoType)
        self.audio = SimpleNamespace(
            Recorder=FakeAudioRecorder,
            Format=SimpleNamespace(FMT_S16_LE="s16le"),
        )


class FakeRunner:
    def __init__(self, *, duration_ms=120, audio=True, video=True):
        self.duration_ms = duration_ms
        self.audio = audio
        self.video = video
        self.commands = []

    def __call__(self, argv, timeout):
        self.commands.append((tuple(argv), timeout))
        if argv[0] == "ffmpeg":
            output = Path(argv[-1])
            output.write_bytes(b"synthetic-muxed-mp4")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if argv[0] == "ffprobe":
            path = Path(argv[-1])
            streams = []
            if self.video:
                streams.append({
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 640,
                    "height": 480,
                })
            if self.audio:
                streams.append({
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "16000",
                    "channels": 1,
                })
            report = {
                "streams": streams,
                "format": {
                    "duration": str(self.duration_ms / 1000),
                    "size": str(path.stat().st_size),
                },
            }
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(report).encode("utf-8"),
                stderr=b"",
            )
        raise AssertionError("unexpected process")


class TestBackend(MaixRecordingBackend):
    ALLOWED_DURATIONS_MS = (120,)


class MaixRecordingBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.lease = FakeLease()
        self.modules = FakeModules()
        self.runner = FakeRunner()

    def backend(self, **changes):
        options = {
            "lease": self.lease.take,
            "load_modules": lambda: self.modules,
            "runner": self.runner,
            "ffmpeg": "ffmpeg",
            "ffprobe": "ffprobe",
            "temp_root": self.root,
        }
        options.update(changes)
        return TestBackend(**options)

    def test_start_captures_video_and_audio_then_releases_before_muxing(self):
        backend = self.backend()
        backend.start(duration_ms=120)
        artifact = backend.finish()

        self.assertEqual(
            (artifact.has_video, artifact.has_audio, artifact.duration_ms),
            (True, True, 120),
        )
        self.assertEqual(self.lease.entered, 1)
        self.assertEqual(self.lease.exited, 1)
        camera = FakeCamera.instances[0]
        encoder = FakeEncoder.instances[0]
        recorder = FakeAudioRecorder.instances[0]
        self.assertEqual(camera.fmt, "nv21")
        self.assertEqual(camera.skipped, 6)
        self.assertTrue(camera.closed)
        self.assertTrue(encoder.closed)
        self.assertGreater(encoder.frames, 0)
        self.assertTrue(recorder.finished)
        self.assertEqual(recorder.options["sample_rate"], 16000)
        self.assertEqual(recorder.options["channel"], 1)
        self.assertTrue(recorder.options["block"])
        self.assertEqual(len(self.runner.commands), 2)
        self.assertEqual(self.runner.commands[0][0][0], "ffmpeg")
        self.assertIn("-c:a", self.runner.commands[0][0])
        filter_index = self.runner.commands[0][0].index("-af")
        audio_filter = self.runner.commands[0][0][filter_index + 1]
        self.assertIn("highpass", audio_filter)
        self.assertIn("lowpass", audio_filter)
        self.assertIn("afftdn", audio_filter)
        self.assertEqual(recorder.volumes, [60, 100])
        self.assertEqual(recorder.current_volume, 100)
        self.assertEqual(self.runner.commands[1][0][0], "ffprobe")
        self.assertFalse(artifact.path.is_symlink())
        self.assertTrue(artifact.path.is_file())

        backend.cleanup(artifact.path)
        self.assertFalse(artifact.path.exists())
        self.assertEqual(self.lease.exited, 1)

    def test_watchdog_stops_capture_and_releases_hardware_without_advance(self):
        backend = self.backend()
        backend.start(duration_ms=120)
        camera = FakeCamera.instances[0]
        deadline = time.monotonic() + 1.0
        while not camera.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(camera.closed)
        frames = camera.frames
        time.sleep(0.05)
        self.assertEqual(camera.frames, frames)
        self.assertEqual(self.lease.exited, 1)
        self.assertIsNone(backend._audio_file)
        artifact = backend.finish()
        self.assertTrue(artifact.has_audio)

    def test_cancel_closes_both_capture_resources_and_removes_partial_files(self):
        backend = self.backend()
        backend.start(duration_ms=120)
        backend.cancel()
        self.assertTrue(FakeCamera.instances[0].closed)
        self.assertTrue(FakeEncoder.instances[0].closed)
        self.assertTrue(FakeAudioRecorder.instances[0].finished)
        self.assertEqual(self.lease.entered, self.lease.exited)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.runner.commands, [])
        backend.cancel()

    def test_partial_start_failure_releases_camera_lease_and_temporary_data(self):
        class FailingAudio(FakeAudioRecorder):
            def __init__(self, *args, **kwargs):
                raise OSError("microphone unavailable")

        self.modules.audio.Recorder = FailingAudio
        backend = self.backend()
        with self.assertRaises(OSError):
            backend.start(duration_ms=120)
        self.assertTrue(FakeCamera.instances[0].closed)
        self.assertEqual(self.lease.entered, 1)
        self.assertEqual(self.lease.exited, 1)
        self.assertEqual(list(self.root.iterdir()), [])
        backend.cancel()

    def test_microphone_gain_set_failure_restores_previous_volume_and_releases(self):
        class GainFailAudio(FakeAudioRecorder):
            def volume(self, value=None):
                if value is not None:
                    self.volumes.append(value)
                    self.current_volume = value
                    if value == 60:
                        raise OSError("synthetic gain failure")
                return self.current_volume

        self.modules.audio.Recorder = GainFailAudio
        backend = self.backend()
        with self.assertRaises(OSError):
            backend.start(duration_ms=120)
        recorder = FakeAudioRecorder.instances[0]
        self.assertEqual(recorder.volumes, [60, 100])
        self.assertEqual(recorder.current_volume, 100)
        self.assertTrue(recorder.finished)
        self.assertTrue(FakeCamera.instances[0].closed)
        self.assertEqual(self.lease.entered, self.lease.exited)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_microphone_gain_restore_keeps_lease_until_retry(self):
        class FlakyRestoreAudio(FakeAudioRecorder):
            fail = True

            def volume(self, value=None):
                if value == 100 and self.fail:
                    self.volumes.append(value)
                    raise OSError("synthetic restore failure")
                return super().volume(value)

        self.modules.audio.Recorder = FlakyRestoreAudio
        backend = self.backend()
        backend.start(duration_ms=120)
        recorder = FakeAudioRecorder.instances[0]
        with self.assertRaises(OSError):
            backend.cancel()
        self.assertEqual(recorder.volumes[0], 60)
        self.assertTrue(recorder.volumes[1:])
        self.assertTrue(all(value == 100 for value in recorder.volumes[1:]))
        self.assertFalse(recorder.finished)
        self.assertEqual(self.lease.entered, 1)
        self.assertEqual(self.lease.exited, 0)
        FlakyRestoreAudio.fail = False
        backend.cancel()
        self.assertEqual(recorder.current_volume, 100)
        self.assertTrue(recorder.finished)
        self.assertEqual(self.lease.entered, self.lease.exited)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_lease_denial_never_opens_camera_or_creates_track_files(self):
        @contextmanager
        def denied():
            raise OSError("camera busy")
            yield

        backend = self.backend(lease=denied)
        with self.assertRaises(OSError):
            backend.start(duration_ms=120)
        self.assertEqual(FakeCamera.instances, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_audio_track_is_rejected_and_never_returned(self):
        self.runner = FakeRunner(audio=False)
        backend = self.backend(runner=self.runner)
        backend.start(duration_ms=120)
        with self.assertRaises(OSError):
            backend.finish()
        backend.cancel()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_media_tools_fails_before_lease_or_camera(self):
        backend = self.backend(ffmpeg="", ffprobe="")
        with self.assertRaises(OSError):
            backend.start(duration_ms=120)
        self.assertEqual(self.lease.entered, 0)
        self.assertEqual(FakeCamera.instances, [])

    def test_cleanup_refuses_a_path_outside_the_owned_recording(self):
        backend = self.backend()
        backend.start(duration_ms=120)
        artifact = backend.finish()
        outside = self.root / "keep.txt"
        outside.write_text("keep", encoding="ascii")
        with self.assertRaises(ValueError):
            backend.cleanup(outside)
        self.assertTrue(outside.exists())
        backend.cleanup(artifact.path)
        outside.unlink()

    def test_finish_rejects_duration_outside_controller_contract(self):
        self.runner = FakeRunner(duration_ms=14_000)
        backend = self.backend(runner=self.runner)
        backend.start(duration_ms=120)
        with self.assertRaises(OSError):
            backend.finish()
        backend.cancel()

    def test_capture_failure_is_not_muxed_and_cancel_releases_resources(self):
        backend = self.backend()
        backend.start(duration_ms=120)
        camera = FakeCamera.instances[0]

        def fail_read(*args, **kwargs):
            raise OSError("synthetic camera failure")

        camera.read = fail_read
        until = time.monotonic() + 1.0
        while backend._failure is None and time.monotonic() < until:
            time.sleep(0.005)
        self.assertEqual(backend._failure, "video_failed")
        with self.assertRaises(OSError):
            backend.finish()
        backend.cancel()
        self.assertTrue(camera.closed)
        self.assertTrue(FakeAudioRecorder.instances[0].finished)
        self.assertEqual(self.lease.entered, self.lease.exited)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_audio_release_keeps_lease_until_a_retry_succeeds(self):
        recorder = FakeAudioRecorder

        class FlakyAudioRecorder(recorder):
            fail = True

            def finish(self):
                if self.fail:
                    raise OSError("synthetic release failure")
                return super().finish()

        self.modules.audio.Recorder = FlakyAudioRecorder
        backend = self.backend()
        backend.start(duration_ms=120)
        with self.assertRaises(OSError):
            backend.cancel()
        self.assertEqual(self.lease.entered, 1)
        self.assertEqual(self.lease.exited, 0)
        FlakyAudioRecorder.fail = False
        backend.cancel()
        self.assertEqual(self.lease.entered, self.lease.exited)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_controller_starts_bounded_capture_and_accepts_verified_artifact(self):
        backend = self.backend()
        uploads = []

        def upload(chat_id, artifact, *, still_fresh):
            self.assertTrue(still_fresh())
            uploads.append((chat_id, artifact.path))
            return SimpleNamespace(status="accepted")

        controller = RecordingController(
            backend,
            upload,
            limits=RecordingLimits(
                allowed_durations_ms=(120,),
                min_duration_ms=50,
                max_bytes=30 * 1024 * 1024,
            ),
        )
        started = controller.start(
            owner="viewer",
            chat_id="private-chat",
            duration_ms=120,
            permitted=lambda: True,
            now_ms=1000,
        )
        self.assertTrue(started.ok)
        time.sleep(0.18)
        ready = controller.advance(now_ms=1200)
        self.assertTrue(ready.ok)
        self.assertEqual(ready.state, "ready")
        sent = controller.deliver(started.ticket)
        self.assertTrue(sent.ok)
        self.assertEqual(sent.state, "complete")
        self.assertEqual(len(uploads), 1)
        self.assertFalse(uploads[0][1].exists())
        self.assertEqual(self.lease.entered, self.lease.exited)


class RealMp4MuxerTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "system ffmpeg unavailable")
    def test_muxer_writes_one_video_and_one_audio_track(self):
        ffmpeg = shutil.which("ffmpeg")
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            video = folder / "input.mp4"
            generated = subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=gray:s=160x120:r=10:d=0.6",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(video),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                check=False,
            )
            if generated.returncode != 0:
                self.skipTest("this FFmpeg build cannot create the test video")
            pcm = folder / "input.pcm"
            pcm.write_bytes(b"\x00\x00" * (16_000 // 2))
            output = folder / "recording.mp4"
            artifact = Mp4Muxer(ffmpeg).mux(
                video, pcm, output, max_bytes=5 * 1024 * 1024)
            self.assertEqual(
                (artifact.has_video, artifact.has_audio), (True, True))
            self.assertGreaterEqual(artifact.duration_ms, 450)
            self.assertLessEqual(artifact.duration_ms, 700)
            self.assertEqual(artifact.size_bytes, output.stat().st_size)
            self.assertEqual(
                inspect_mp4(output, max_bytes=5 * 1024 * 1024),
                artifact,
            )
            with self.assertRaises(OSError):
                inspect_mp4(video, max_bytes=5 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()

"""PineaCAM recording adapter with a bounded offline-testable lifecycle.

MaixCAM2's video.Encoder writes a video-only MP4.  Its upstream implementation
accepts a ``pcm`` argument but does not encode or mux it, and the high-level
VideoRecorder is incomplete on that target.  This adapter therefore records
video and PCM independently, muxes them with the system FFmpeg, and verifies
the result with FFprobe before returning an artifact.

The Maix modules and external programs are injectable so this module can be
tested without a device.  Offline tests do not establish firmware support or
audio/video synchronization on a real PineaCAM.
"""
from contextlib import ExitStack, nullcontext
import gc
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace

try:
    from .recording import RecordingArtifact
except ImportError:
    from recording import RecordingArtifact


SAMPLE_RATE = 16_000
SAMPLE_BYTES = 2
MIC_INPUT_VOLUME = 60
SPEECH_NOISE_FILTER = (
    "highpass=f=90:p=2,"
    "lowpass=f=7000:p=2,"
    "afftdn=nr=12:nf=-35:gs=10"
)
MAX_PROBE_BYTES = 64 * 1024
_FFMPEG_TIMEOUT = 30.0
_FFPROBE_TIMEOUT = 5.0
_SHUTDOWN_TIMEOUT = 4.0
_STARTUP_TIMEOUT = 4.0


def _maix_modules():
    from maix import audio, camera, image, video

    return SimpleNamespace(audio=audio, camera=camera, image=image, video=video)


def _run_process(argv, timeout):
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
        shell=False,
    )


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "strict")
    return value if isinstance(value, str) else ""


def _mp4_boxes(handle, start, end):
    """Yield bounded ISO-BMFF boxes without trusting lengths in the file."""
    position = start
    count = 0
    while position < end:
        count += 1
        if count > 4096:
            raise ValueError("too many MP4 boxes")
        handle.seek(position)
        header = handle.read(8)
        if len(header) != 8:
            raise ValueError("truncated MP4 box")
        size = struct.unpack(">I", header[:4])[0]
        kind = header[4:]
        header_size = 8
        if size == 1:
            extended = handle.read(8)
            if len(extended) != 8:
                raise ValueError("truncated MP4 box size")
            size = struct.unpack(">Q", extended)[0]
            header_size = 16
        elif size == 0:
            size = end - position
        if size < header_size or position + size > end:
            raise ValueError("invalid MP4 box length")
        yield kind, position + header_size, position + size
        position += size


def _mp4_children(handle, box):
    return list(_mp4_boxes(handle, box[1], box[2]))


def _mp4_read(handle, start, end, count):
    if count < 0 or start + count > end:
        raise ValueError("truncated MP4 payload")
    handle.seek(start)
    value = handle.read(count)
    if len(value) != count:
        raise ValueError("truncated MP4 payload")
    return value


def _mp4_time(handle, box):
    _, start, end = box
    payload = _mp4_read(handle, start, min(end, start + 36), min(36, end - start))
    if len(payload) < 20:
        raise ValueError("truncated MP4 timing header")
    version = payload[0]
    if version == 0:
        timescale, duration = struct.unpack(">II", payload[12:20])
    elif version == 1:
        if len(payload) < 32:
            raise ValueError("truncated MP4 timing header")
        timescale = struct.unpack(">I", payload[20:24])[0]
        duration = struct.unpack(">Q", payload[24:32])[0]
    else:
        raise ValueError("unsupported MP4 timing version")
    if timescale <= 0 or duration <= 0:
        raise ValueError("invalid MP4 timing")
    return duration / timescale


def _mp4_sample_entry(handle, stsd, handler):
    _, start, end = stsd
    header = _mp4_read(handle, start, end, 8)
    if struct.unpack(">I", header[4:8])[0] != 1:
        raise ValueError("unexpected MP4 sample entries")
    entries = list(_mp4_boxes(handle, start + 8, end))
    if len(entries) != 1:
        raise ValueError("unexpected MP4 sample entries")
    kind, payload, payload_end = entries[0]
    length = payload_end - payload
    if handler == b"vide":
        if kind not in (b"avc1", b"avc3") or length < 28:
            raise ValueError("unexpected video codec")
        data = _mp4_read(handle, payload, payload_end, 28)
        width, height = struct.unpack(">HH", data[24:28])
        if width <= 0 or height <= 0:
            raise ValueError("invalid video size")
        return {"codec": "h264", "width": width, "height": height}
    if handler == b"soun":
        if kind != b"mp4a" or length < 28:
            raise ValueError("unexpected audio codec")
        data = _mp4_read(handle, payload, payload_end, 28)
        channels = struct.unpack(">H", data[16:18])[0]
        sample_rate = struct.unpack(">I", data[24:28])[0] >> 16
        if channels != 1 or sample_rate != SAMPLE_RATE:
            raise ValueError("unexpected audio format")
        return {"codec": "aac", "channels": channels, "sample_rate": sample_rate}
    raise ValueError("unexpected media handler")


def _mp4_track(handle, track):
    media = [box for box in _mp4_children(handle, track) if box[0] == b"mdia"]
    if len(media) != 1:
        raise ValueError("invalid MP4 media")
    children = _mp4_children(handle, media[0])
    handlers = [box for box in children if box[0] == b"hdlr"]
    timings = [box for box in children if box[0] == b"mdhd"]
    minimums = [box for box in children if box[0] == b"minf"]
    if len(handlers) != 1 or len(timings) != 1 or len(minimums) != 1:
        raise ValueError("incomplete MP4 track")
    handler_payload = _mp4_read(
        handle, handlers[0][1], handlers[0][2],
        min(12, handlers[0][2] - handlers[0][1]),
    )
    if len(handler_payload) < 12:
        raise ValueError("truncated MP4 handler")
    handler = handler_payload[8:12]
    if handler not in (b"vide", b"soun"):
        raise ValueError("unexpected MP4 handler")
    duration = _mp4_time(handle, timings[0])

    minimum = _mp4_children(handle, minimums[0])
    tables = [box for box in minimum if box[0] == b"stbl"]
    if len(tables) != 1:
        raise ValueError("missing MP4 sample table")
    samples = [
        box for box in _mp4_children(handle, tables[0])
        if box[0] == b"stsd"
    ]
    if len(samples) != 1:
        raise ValueError("missing MP4 sample description")
    description = _mp4_sample_entry(handle, samples[0], handler)
    return handler, duration, description


def inspect_mp4(path, *, max_bytes):
    """Validate the MP4 tracks written by the backend without FFprobe."""
    path = Path(path)
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("invalid size limit")
    try:
        info = path.lstat()
        if path.is_symlink() or not os.path.isfile(path):
            raise ValueError
        if info.st_size <= 0 or info.st_size > max_bytes:
            raise ValueError
        with path.open("rb") as handle:
            boxes = list(_mp4_boxes(handle, 0, info.st_size))
            file_types = [box for box in boxes if box[0] == b"ftyp"]
            movies = [box for box in boxes if box[0] == b"moov"]
            media_data = [box for box in boxes if box[0] == b"mdat"]
            if len(file_types) != 1 or len(movies) != 1 \
                    or not media_data or any(box[2] - box[1] <= 0 for box in media_data):
                raise ValueError
            movie_children = _mp4_children(handle, movies[0])
            movie_headers = [box for box in movie_children if box[0] == b"mvhd"]
            tracks = [box for box in movie_children if box[0] == b"trak"]
            if len(movie_headers) != 1 or len(tracks) != 2:
                raise ValueError
            movie_duration = _mp4_time(handle, movie_headers[0])
            parsed = [_mp4_track(handle, track) for track in tracks]
            video = [item for item in parsed if item[0] == b"vide"]
            audio = [item for item in parsed if item[0] == b"soun"]
            if len(video) != 1 or len(audio) != 1:
                raise ValueError
            if video[0][2]["codec"] != "h264" \
                    or audio[0][2]["codec"] != "aac" \
                    or audio[0][2]["sample_rate"] != SAMPLE_RATE \
                    or audio[0][2]["channels"] != 1:
                raise ValueError
            if not math.isfinite(movie_duration) or movie_duration <= 0:
                raise ValueError
    except (OSError, struct.error, ValueError, OverflowError):
        raise OSError("recording verification failed") from None
    return RecordingArtifact(
        path=path,
        duration_ms=int(round(movie_duration * 1000)),
        size_bytes=info.st_size,
        has_video=True,
        has_audio=True,
    )


class Mp4Muxer:
    """Mux one silent video file and one raw PCM stream, then verify tracks."""

    def __init__(
        self,
        ffmpeg,
        ffprobe=None,
        *,
        run=None,
        mux_timeout=_FFMPEG_TIMEOUT,
        probe_timeout=_FFPROBE_TIMEOUT,
        audio_filter=SPEECH_NOISE_FILTER,
    ):
        if not isinstance(ffmpeg, str) or not ffmpeg:
            raise ValueError("ffmpeg executable is required")
        if ffprobe is not None and (not isinstance(ffprobe, str) or not ffprobe):
            raise ValueError("invalid ffprobe executable")
        if not callable(run or _run_process):
            raise ValueError("invalid process runner")
        if audio_filter is not None and (
                not isinstance(audio_filter, str) or not audio_filter):
            raise ValueError("invalid audio filter")
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.audio_filter = audio_filter
        self._run = run or _run_process
        self._mux_timeout = mux_timeout
        self._probe_timeout = probe_timeout

    def _checked_run(self, argv, timeout):
        try:
            result = self._run(argv, timeout)
        except Exception:
            raise OSError("media tool failed") from None
        if getattr(result, "returncode", None) != 0:
            raise OSError("media tool rejected input")
        return result

    def mux(self, video, audio_pcm, output, *, max_bytes):
        video = Path(video)
        audio_pcm = Path(audio_pcm)
        output = Path(output)
        if not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("invalid size limit")
        if output.exists() or output.is_symlink():
            raise OSError("output already exists")
        argv = [
            self.ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-n",
            "-i",
            str(video),
            "-f",
            "s16le",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-i",
            str(audio_pcm),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:v",
            "copy",
        ]
        if self.audio_filter:
            argv += ["-af", self.audio_filter]
        argv += [
            "-c:a",
            "aac",
            "-b:a",
            "48k",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "1",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output),
        ]
        self._checked_run(argv, self._mux_timeout)
        try:
            os.chmod(output, 0o600)
        except OSError:
            raise OSError("cannot secure recording") from None
        return self.probe(output, max_bytes=max_bytes)

    def probe(self, path, *, max_bytes):
        path = Path(path)
        if self.ffprobe is None:
            return inspect_mp4(path, max_bytes=max_bytes)
        argv = [
            self.ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,sample_rate,channels",
            "-of",
            "json",
            str(path),
        ]
        result = self._checked_run(argv, self._probe_timeout)
        try:
            raw = _text(result.stdout).encode("utf-8")
            if not raw or len(raw) > MAX_PROBE_BYTES:
                raise ValueError
            report = json.loads(raw)
            streams = report["streams"]
            videos = [item for item in streams if item["codec_type"] == "video"]
            audios = [item for item in streams if item["codec_type"] == "audio"]
            if len(videos) != 1 or len(audios) != 1:
                raise ValueError
            video = videos[0]
            audio = audios[0]
            if (video.get("codec_name") != "h264"
                    or int(video.get("width", 0)) <= 0
                    or int(video.get("height", 0)) <= 0
                    or audio.get("codec_name") != "aac"
                    or int(audio.get("sample_rate", 0)) != SAMPLE_RATE
                    or int(audio.get("channels", 0)) != 1):
                raise ValueError
            duration = float(report["format"]["duration"])
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError
            reported_size = int(report["format"]["size"])
            info = path.lstat()
            if path.is_symlink() or not os.path.isfile(path):
                raise ValueError
            if reported_size != info.st_size or info.st_size > max_bytes:
                raise ValueError
        except (KeyError, TypeError, ValueError, UnicodeError, json.JSONDecodeError):
            raise OSError("recording verification failed") from None
        return RecordingArtifact(
            path=path,
            duration_ms=int(round(duration * 1000)),
            size_bytes=info.st_size,
            has_video=True,
            has_audio=True,
        )


class MaixRecordingBackend:
    """Capture one bounded, audio/video recording on a PineaCAM.

    ``start`` takes the caller's resource lease before opening either camera
    or microphone.  A supervisor thread ends capture at the requested
    deadline even when the application's business loop stops advancing.
    Hardware is released only after both capture workers have stopped.
    """

    ALLOWED_DURATIONS_MS = (15_000, 30_000, 60_000)

    def __init__(
        self,
        *,
        lease=None,
        load_modules=None,
        runner=None,
        ffmpeg=None,
        ffprobe=None,
        temp_root=None,
        clock=None,
        width=640,
        height=480,
        max_bytes=30 * 1024 * 1024,
        startup_timeout=_STARTUP_TIMEOUT,
        shutdown_timeout=_SHUTDOWN_TIMEOUT,
        mic_input_volume=MIC_INPUT_VOLUME,
    ):
        if type(width) is not int or type(height) is not int \
                or width <= 0 or height <= 0 or width % 2 or height % 2:
            raise ValueError("invalid video size")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("invalid size limit")
        if mic_input_volume is not None and (
                type(mic_input_volume) is not int or not 0 <= mic_input_volume <= 100):
            raise ValueError("invalid microphone volume")
        if not callable(lease or nullcontext) or not callable(load_modules or _maix_modules):
            raise ValueError("invalid hardware adapter")
        if runner is not None and not callable(runner):
            raise ValueError("invalid process runner")
        self._lease = lease or nullcontext
        self._load_modules = load_modules or _maix_modules
        self._runner = runner
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe
        self._temp_root = Path(temp_root) if temp_root is not None else None
        self._clock = clock or time.monotonic
        self.width = width
        self.height = height
        self.max_bytes = max_bytes
        self.mic_input_volume = mic_input_volume
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._lock = threading.RLock()
        self._phase = "idle"
        self._directory = None
        self._video_path = None
        self._audio_path = None
        self._artifact_path = None
        self._stack = None
        self._camera = None
        self._recorder = None
        self._recorder_previous_volume = None
        self._recorder_volume_restored = True
        self._encoder = None
        self._audio_file = None
        self._workers = ()
        self._supervisor = None
        self._media_tools = None
        self._run_capture = threading.Event()
        self._stop = threading.Event()
        self._video_ready = threading.Event()
        self._audio_ready = threading.Event()
        self._deadline = 0.0
        self._failure = None
        self._release_error = None
        self._duration_ms = None

    def _fail(self, code):
        with self._lock:
            if self._failure is None:
                self._failure = code
        self._stop.set()

    def _executables(self):
        ffmpeg = self._ffmpeg if self._ffmpeg is not None else shutil.which("ffmpeg")
        if self._ffprobe is None:
            ffprobe = shutil.which("ffprobe")
        else:
            ffprobe = self._ffprobe or None
        if not ffmpeg:
            raise OSError("media tools unavailable")
        return ffmpeg, ffprobe

    def start(self, *, duration_ms):
        with self._lock:
            if self._phase != "idle" or self._directory is not None:
                raise RuntimeError("recording backend busy")
            if type(duration_ms) is not int \
                    or duration_ms not in self.ALLOWED_DURATIONS_MS:
                raise ValueError("invalid recording duration")
            self._phase = "starting"
            self._failure = None
            self._release_error = None
            self._duration_ms = duration_ms
            self._media_tools = None
            self._stop = threading.Event()
            self._run_capture = threading.Event()
            self._video_ready = threading.Event()
            self._audio_ready = threading.Event()

        try:
            ffmpeg, ffprobe = self._executables()
            self._media_tools = (ffmpeg, ffprobe)
            root = str(self._temp_root) if self._temp_root is not None else None
            directory = Path(tempfile.mkdtemp(prefix="edge-recording-", dir=root))
            os.chmod(directory, 0o700)
            with self._lock:
                self._directory = directory
                self._video_path = directory / "video.mp4"
                self._audio_path = directory / "audio.pcm"
                self._artifact_path = directory / "recording.mp4"

            stack = ExitStack()
            stack.enter_context(self._lease())
            self._stack = stack
            modules = self._load_modules()
            camera = modules.camera.Camera(
                self.width, self.height, modules.image.Format.FMT_YVU420SP)
            self._camera = camera
            if hasattr(camera, "skip_frames"):
                camera.skip_frames(6)
            recorder = modules.audio.Recorder(
                "",
                sample_rate=SAMPLE_RATE,
                format=modules.audio.Format.FMT_S16_LE,
                channel=1,
                block=True,
            )
            self._recorder = recorder
            self._apply_microphone_volume(recorder)
            encoder = modules.video.Encoder(
                str(self._video_path),
                self.width,
                self.height,
                modules.image.Format.FMT_YVU420SP,
                modules.video.VideoType.VIDEO_H264,
                15,
                30,
                1_500_000,
                1000,
                False,
                True,
            )
            self._encoder = encoder
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(self._audio_path, flags, 0o600)
            self._audio_file = os.fdopen(fd, "wb", buffering=0)

            self._deadline = self._clock() + duration_ms / 1000.0
            video = threading.Thread(
                target=self._video_loop, name="edge-recording-video", daemon=True)
            audio = threading.Thread(
                target=self._audio_loop, name="edge-recording-audio", daemon=True)
            video.start()
            self._workers = (video,)
            audio.start()
            self._workers = (video, audio)
            supervisor = threading.Thread(
                target=self._supervise,
                args=(duration_ms / 1000.0,),
                name="edge-recording-watchdog",
                daemon=True,
            )
            supervisor.start()
            self._supervisor = supervisor
            self._run_capture.set()

            ready_until = time.monotonic() + self._startup_timeout
            while not (self._video_ready.is_set() and self._audio_ready.is_set()):
                if self._failure is not None or time.monotonic() >= ready_until:
                    raise OSError("recording capture did not start")
                time.sleep(0.005)
            with self._lock:
                if self._failure is not None:
                    raise OSError("recording capture did not start")
                self._phase = "recording"
            return None
        except Exception:
            self._abort_start()
            raise OSError("recording backend unavailable") from None

    def _muxer(self, ffmpeg=None, ffprobe=None):
        if ffmpeg is None or ffprobe is None:
            if self._media_tools is None:
                raise OSError("media tools unavailable")
            ffmpeg, ffprobe = self._media_tools
        return Mp4Muxer(ffmpeg, ffprobe, run=self._runner)

    def _apply_microphone_volume(self, recorder):
        if self.mic_input_volume is None:
            return
        volume = getattr(recorder, "volume", None)
        if not callable(volume):
            # Older firmware lacks gain control; the speech filter still runs.
            return
        previous = volume()
        if type(previous) is not int or not 0 <= previous <= 100:
            raise OSError("microphone gain unavailable")
        self._recorder_previous_volume = previous
        self._recorder_volume_restored = False
        actual = volume(self.mic_input_volume)
        if type(actual) is not int or not 0 <= actual <= 100:
            raise OSError("microphone gain unavailable")

    def _expired(self):
        return self._clock() >= self._deadline

    def _video_loop(self):
        try:
            self._run_capture.wait()
            encoded = 0
            while not self._stop.is_set() and not self._expired():
                frame = self._camera.read(block_ms=500)
                if frame is None:
                    raise OSError("camera read failed")
                try:
                    output = self._encoder.encode(frame)
                    del output
                finally:
                    del frame
                encoded += 1
                if encoded == 1:
                    self._video_ready.set()
                if encoded % 15 == 0:
                    try:
                        if self._video_path.stat().st_size > self.max_bytes:
                            raise OSError("video too large")
                    except FileNotFoundError:
                        raise OSError("video file missing") from None
        except Exception:
            self._fail("video_failed")
        finally:
            self._stop.set()

    def _audio_loop(self):
        try:
            self._run_capture.wait()
            empty = 0
            while not self._stop.is_set() and not self._expired():
                chunk = self._recorder.record(250)
                try:
                    pcm = bytes(chunk) if chunk is not None else b""
                finally:
                    del chunk
                if not pcm:
                    empty += 1
                    if empty >= 4:
                        raise OSError("microphone returned no audio")
                    continue
                empty = 0
                self._audio_file.write(pcm)
                if self._audio_file.tell() > self.max_bytes:
                    raise OSError("audio too large")
                self._audio_ready.set()
        except Exception:
            self._fail("audio_failed")
        finally:
            self._stop.set()

    def _supervise(self, duration_seconds):
        self._stop.wait(duration_seconds)
        self._stop.set()
        for worker in self._workers:
            worker.join(self._shutdown_timeout)
        if any(worker.is_alive() for worker in self._workers):
            self._fail("worker_stalled")
            return
        with self._lock:
            self._release_resources_locked()
            self._close_audio_file_locked()

    def _release_resources_locked(self):
        errors = []

        encoder = self._encoder
        if encoder is not None:
            close = getattr(encoder, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    errors.append("encoder_release_failed")
            if not errors or errors[-1] != "encoder_release_failed":
                self._encoder = None
                del encoder
                gc.collect()

        if self._recorder is not None:
            if (not self._recorder_volume_restored
                    and self._recorder_previous_volume is not None):
                try:
                    actual = self._recorder.volume(self._recorder_previous_volume)
                    if type(actual) is not int or not 0 <= actual <= 100:
                        raise OSError("microphone gain restore failed")
                    self._recorder_volume_restored = True
                except Exception:
                    errors.append("audio_volume_restore_failed")
            if self._recorder_volume_restored:
                try:
                    result = self._recorder.finish()
                    if result not in (None, 0):
                        raise OSError("audio finish failed")
                    self._recorder = None
                    self._recorder_previous_volume = None
                    self._recorder_volume_restored = True
                except Exception:
                    errors.append("audio_release_failed")

        if self._camera is not None and self._encoder is None:
            try:
                self._camera.close()
                closed = getattr(self._camera, "is_closed", None)
                if callable(closed) and closed() is not True:
                    raise OSError("camera still open")
                self._camera = None
            except Exception:
                errors.append("camera_release_failed")

        if self._recorder is None and self._camera is None and self._stack is not None:
            stack, self._stack = self._stack, None
            try:
                stack.close()
            except Exception:
                self._stack = stack
                errors.append("lease_release_failed")

        if errors and self._release_error is None:
            self._release_error = errors[0]

    def _join(self):
        supervisor = self._supervisor
        if supervisor is not None and supervisor is not threading.current_thread():
            supervisor.join(self._shutdown_timeout + 1.0)
            if supervisor.is_alive():
                self._fail("worker_stalled")
                raise OSError("recording release timed out")
        for worker in self._workers:
            if worker is not threading.current_thread():
                worker.join(self._shutdown_timeout)
                if worker.is_alive():
                    self._fail("worker_stalled")
                    raise OSError("recording release timed out")

    def finish(self):
        with self._lock:
            if self._phase != "recording":
                raise RuntimeError("recording is not active")
            self._phase = "finishing"
            self._stop.set()
            self._run_capture.set()

        self._join()
        with self._lock:
            self._release_resources_locked()
            if self._failure is not None:
                raise OSError("recording capture failed")
            if self._release_error is not None:
                raise OSError("recording resources not released")
            audio = self._audio_file
            self._audio_file = None
            if audio is not None:
                audio.close()
            try:
                video_size = self._video_path.stat().st_size
                audio_size = self._audio_path.stat().st_size
            except OSError:
                raise OSError("recording input missing") from None
            if video_size <= 0 or audio_size < SAMPLE_BYTES:
                raise OSError("recording input missing")
            self._phase = "muxing"
            try:
                artifact = self._muxer().mux(
                    self._video_path,
                    self._audio_path,
                    self._artifact_path,
                    max_bytes=self.max_bytes,
                )
            except Exception:
                self._phase = "failed"
                raise OSError("recording mux failed") from None
            if not 0 < artifact.duration_ms <= self._duration_ms + 1000:
                self._phase = "failed"
                raise OSError("recording duration invalid")
            self._phase = "ready"
            return artifact

    def _abort_start(self):
        with self._lock:
            if self._phase in ("starting", "recording"):
                self._phase = "cancelling"
            self._stop.set()
            self._run_capture.set()
        try:
            self._join()
        except Exception:
            return
        with self._lock:
            self._release_resources_locked()
            self._close_audio_file_locked()
            if self._camera is None and self._recorder is None:
                self._remove_tree_locked()
                self._reset_locked()

    def _close_audio_file_locked(self):
        audio, self._audio_file = self._audio_file, None
        if audio is not None:
            try:
                audio.close()
            except Exception:
                pass

    def cancel(self):
        with self._lock:
            if self._phase == "idle" and self._directory is None:
                return
            self._phase = "cancelling"
            self._stop.set()
            self._run_capture.set()
        self._join()
        with self._lock:
            self._release_resources_locked()
            self._close_audio_file_locked()
            if self._camera is not None or self._recorder is not None:
                raise OSError("recording resources not released")
            self._remove_tree_locked()
            self._reset_locked()

    def cleanup(self, path):
        with self._lock:
            candidate = Path(path)
            if (self._artifact_path is None
                    or candidate != self._artifact_path
                    or self._directory is None):
                raise ValueError("recording path is not owned by this backend")
            self._remove_tree_locked()
            self._reset_locked()

    def _remove_tree_locked(self):
        directory = self._directory
        if directory is None:
            return
        try:
            directory.lstat()
            if directory.is_symlink() or not os.path.isdir(directory):
                raise OSError("unsafe recording directory")
            for entry in directory.iterdir():
                if entry.is_symlink():
                    entry.unlink()
                elif entry.is_dir():
                    raise OSError("unexpected recording directory")
                else:
                    entry.unlink()
            directory.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            raise OSError("recording cleanup failed") from None
        self._directory = None
        self._video_path = None
        self._audio_path = None
        self._artifact_path = None

    def _reset_locked(self):
        self._phase = "idle"
        self._recorder_previous_volume = None
        self._recorder_volume_restored = True
        self._workers = ()
        self._supervisor = None
        self._failure = None
        self._release_error = None
        self._duration_ms = None
        self._media_tools = None

"""One continuous MaixPy camera session. Only derived statistics leave the loop."""
from contextlib import contextmanager
from io import BytesIO
import math
import time
from types import SimpleNamespace
from uuid import uuid4

from spiderman.app.watch import Watch

if __package__:
    from .camera_quality import DETECTION_SIZE, LEGACY, detection_size, resolve_profile
else:
    from camera_quality import DETECTION_SIZE, LEGACY, detection_size, resolve_profile


def now_ms():
    return time.time_ns() // 1_000_000


class EdgeWatch(Watch):
    """Track people and hazard candidates while waiting for a valid empty view."""

    MAX_ADJUSTMENTS = 4

    def __init__(self, source, camera):
        super().__init__(source)
        self.camera = camera
        self.reason = "等待稳定空景"
        self.bad_light = 0
        self.adjustments = 0
        self.settle = 0
        self.obscured = False
        self.measurement = ""
        self.exposure_note = ""

    @staticmethod
    def _exposure_direction(sample):
        """Return -1 for highlight clipping, +1 for dark scene, 0 for OK."""
        bright = float(getattr(sample, "bright", 0.0) or 0.0)
        dark = float(getattr(sample, "dark", 0.0) or 0.0)
        saturated = 0.0
        hist = getattr(sample, "histogram", None)
        if hist:
            total = sum(hist)
            if total:
                saturated = 100.0 * sum(hist[250:]) / total
        over = (sample.mean > 225 or saturated >= 5.0
                or (bright >= 25.0 and sample.mean >= 100))
        under = (not over and (sample.mean < 25
                               or (dark >= 40.0 and sample.mean < 70)))
        return -1 if over else 1 if under else 0

    def _adjust(self, sample):
        # Only correct persistent extremes before learning the fixed reference.
        # Use highlight clipping as well as the global mean: a bright screen
        # next to a dark keyboard can clip half the pixels while mean < 225.
        direction = self._exposure_direction(sample)
        if not direction or self.obscured or self.camera is None:
            self.bad_light = 0
            return
        if direction * self.bad_light < 0:
            self.bad_light = 0
        self.bad_light += direction
        if abs(self.bad_light) < 4 or self.adjustments >= self.MAX_ADJUSTMENTS:
            return
        self.adjustments += 1
        self.bad_light = 0
        try:
            current = int(self.camera.exposure())
            if not 100 <= current <= 30000:
                raise ValueError
            target = max(100, min(30000, round(current * (1.5 if direction > 0 else .6))))
            if target == current:
                self.exposure_note = "已到调节范围边界"
                return
            self.camera.exposure(target)
            self.exposure_note = f"已请求曝光 {target} μs"
        except Exception:
            # The next camera read still has to pass the usual freshness checks.
            self.exposure_note = "曝光调节失败，请检查照明"
            self.adjustments = self.MAX_ADJUSTMENTS
        self.settle = 5

    def _calibrate(self, sample, boxes, hazards, spread, edges):
        at = sample.frame.observed_at_ms
        available = getattr(sample, "people_available", True)
        hazards_available = getattr(sample, "hazards_available", True)
        candidate = bool(boxes or getattr(sample, "person_candidate", False))
        self.obscured = sample.dark >= 95 or (spread < 10 and sample.mean < 225)
        # Do not infer a departure from an unobservable or low-confidence frame.
        unknown = self.obscured or not available or (candidate and not boxes)
        change = self.people.update(None if unknown else len(boxes), at)
        events = [change] if change else []
        if self.gates["cover"].update(self.obscured, at):
            events.append("cover")
        if hazards_available:
            for kind in ("fire", "smoke"):
                if self.gates[kind].update(kind in hazards, at):
                    events.append(kind)
        else:
            for kind in ("fire", "smoke"):
                self.gates[kind].count = 0

        self.measurement = f"亮度 {sample.mean:.0f} · 对比度 {spread:.0f}"
        settling = self.settle > 0
        if settling:
            self.settle -= 1
        else:
            # Image quality must not be skipped just because a fire/smoke
            # candidate is present. Hazards are still reported below and the
            # reference is never learned from a hazardous frame.
            self._adjust(sample)
        if hazards:
            reason = "疑似烟火，请核实现场"
        elif self.obscured:
            reason = "画面过暗或缺少细节，疑似遮挡"
        elif not available:
            reason = "人员检测不可用，请检查设备"
        elif settling or self.settle:
            reason = "等待曝光稳定"
        elif self._exposure_direction(sample) < 0:
            reason = "画面过亮，请避开强光"
        elif self._exposure_direction(sample) > 0:
            reason = "画面过暗，请检查照明"
        elif spread < 12:
            reason = "画面缺少细节，请调整机位"
        elif candidate or self.people.stable:
            reason = "有人形候选，等待空景" if candidate else "正在确认人员离开"
        else:
            super()._calibrate(sample, boxes, hazards, spread, edges)
            if self.reference:
                self.reason = ""
                return tuple(events)
            reason = (f"采集稳定空景 {len(self.initial)}/6" if len(self.initial) < 6
                      else "亮度波动过大，请固定机位")
            self.reason = reason
            self.status = "值守中 · 环境待校准 · " + reason
            return tuple(events)
        self.initial.clear()
        self.reason = reason
        self.status = "值守中 · 环境待校准 · " + reason
        return tuple(events)


@contextmanager
def camera_only(api, profile=LEGACY, image_format=None):
    """Open, warm up and close one camera; the caller owns the busy marker."""
    profile = resolve_profile(profile)
    options = {}
    if profile.width == 1920 and image_format is not None:
        options["format"] = image_format
    cam = api.Camera(profile.width, profile.height, **options)
    try:
        cam.skip_frames(profile.warmup)
        if profile.auto_exposure:
            cam.exp_mode(api.AeMode.Auto)
            cam.awb_mode(api.AwbMode.Auto)
        else:
            exposure = cam.exposure()
            # MaixCAM2 gain() reports TOTAL gain (analog * digital). Writing that
            # value back through gain(value) sets analog gain and clips the image
            # to white. Keep the sensor's current analog gain and only freeze the
            # exposure at its current setting.
            cam.exposure(exposure)
        cam.skip_frames(profile.settle)
        yield cam
    finally:
        cam.close()
        if not cam.is_closed():
            raise OSError("camera release failed")


@contextmanager
def camera_session(api, marker, busy, profile=LEGACY):
    with busy(marker):
        with camera_only(api, profile) as cam:
            yield cam


def _is_yvu420sp(frame):
    formatter = getattr(frame, "format", None)
    if not callable(formatter):
        return False
    try:
        return "YVU420SP" in str(formatter())
    except Exception:
        return False


def _yvu420sp_to_rgb(frame):
    """Convert MaixCAM's 1080P YVU420SP frame to an RGB array for the NPU."""
    import cv2
    import numpy as np

    width, height = int(frame.width()), int(frame.height())
    data = bytes(frame.to_bytes(copy=True))
    if (width <= 0 or height <= 0 or height % 2
            or len(data) != width * height * 3 // 2):
        raise ValueError("unexpected YVU420SP frame")
    raw = np.frombuffer(data, dtype=np.uint8).reshape(height * 3 // 2, width)
    return cv2.cvtColor(raw, cv2.COLOR_YUV2RGB_NV21)


def _converted_rgb_frame(frame):
    from maix import image as maix_image

    return maix_image.cv2image(_yvu420sp_to_rgb(frame), bgr=False, copy=True)


def read_sample(cam, source, detectors=None, profile=LEGACY):
    from PIL import Image

    profile = resolve_profile(profile)
    reading = time.monotonic()
    cam.clear_buff()
    at = now_ms()
    raw = cam.read(block_ms=1500)
    if raw is None:
        raise TimeoutError("camera read failed")
    started = time.monotonic()
    detection_frame = None
    converted_frame = None
    try:
        if detectors:
            target = detection_size(profile)
            if (profile.width, profile.height) != target:
                detection_frame = raw.resize(*target)
            if _is_yvu420sp(detection_frame if detection_frame is not None else raw):
                converted_frame = _converted_rgb_frame(
                    detection_frame if detection_frame is not None else raw)
                detection_frame = converted_frame
            boxes, hazards, clear = detectors.detect(
                detection_frame if detection_frame is not None else raw)
        else:
            boxes, hazards, clear = (), (), False
        detected = time.monotonic()
        jpeg = bytes(raw.to_jpeg(profile.jpeg_quality).to_bytes(copy=True))
        encoded = time.monotonic()
    finally:
        del converted_frame
        del detection_frame
        del raw
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as im:
        if im.size != (profile.width, profile.height):
            raise ValueError("unexpected camera frame")
        # JPEG draft decoding reduces memory for large captures. Keep enough
        # samples for luminance and fire-colour statistics, never NPU input.
        im.draft("RGB", DETECTION_SIZE)
        rgb = im if im.mode == "RGB" else im.convert("RGB")
        if rgb.width > DETECTION_SIZE[0] or rgb.height > DETECTION_SIZE[1]:
            rgb.thumbnail(DETECTION_SIZE)
        gray = rgb.convert("L")
        color_started = time.monotonic()
        warm, core, spread = _fire_color_stats(rgb)
        colored = time.monotonic()
    # Color can veto a weak visual match, never create an NPU hit or edit its score.
    hazards = set(hazards or ())
    if (detectors is None or detectors.world is None
            or warm < FIRE_WARM_MIN or core < FIRE_CORE_MIN
            or spread < FIRE_MIN_SPREAD):
        hazards.discard("fire")
    hist = gray.histogram()
    size = sum(hist)
    mean = sum(i*n for i, n in enumerate(hist)) / size
    contrast = math.sqrt(max(0.0, sum(n * (i - mean) ** 2 for i, n in enumerate(hist)) / size))
    scores = getattr(detectors, "last", {}) if detectors is not None else {}
    frame = SimpleNamespace(source_id=source, observed_at_ms=at,
                            task_id=uuid4().hex, evidence_id=uuid4().hex)
    return SimpleNamespace(frame=frame, picture=gray, histogram=hist, jpeg=jpeg,
                           person_candidate=bool(getattr(detectors, "person_candidate", False)),
                           people_available=detectors is None or detectors.people is not None,
                           hazards_available=detectors is None or detectors.world is not None,
                           contrast=contrast,
                           warm_fraction=warm, core_fraction=core, warm_spread=spread,
                           fire_score=float((scores or {}).get("fire_max", 0.0) or 0.0),
                           smoke_score=float((scores or {}).get("smoke_max", 0.0) or 0.0),
                           boxes=boxes, hazards=hazards, clear=clear,
                           mean=mean,
                           quality=profile.key, width=profile.width, height=profile.height,
                            bright=100*sum(hist[230:])/size, dark=100*sum(hist[:26])/size,
                            timings=dict(read_ms=round((started - reading) * 1000, 2),
                                         detect_ms=round((detected - started) * 1000, 2),
                                         encode_ms=round((encoded - detected) * 1000, 2),
                                         color_ms=round((colored - color_started) * 1000, 2),
                                         stats_ms=round((time.monotonic() - encoded) * 1000, 2)))


FIRE_WARM_MIN = 0.02
FIRE_CORE_MIN = 0.0015
FIRE_STRONG_WARM = 0.04
FIRE_STRONG_CORE = 0.0025
# Experimental noise margin on an 8-bit scale. Verify against multiple cameras.
FIRE_MIN_SPREAD = 12


def fire_color_metrics(picture):
    """Return (warm bright fraction, bright core fraction) on a small grid."""
    warm, core, _ = _fire_color_stats(picture)
    return warm, core


_AT_LEAST = {n: [0] * n + [255] * (256 - n) for n in (30, 50, 80, 160, 180, 230)}
_BLUE_CORE = [255] * 201 + [0] * 55


def _fire_color_stats(picture):
    from PIL import ImageChops

    # Ignore a few JPEG edge pixels around flat orange surfaces. Include
    # yellow/white cores as well as orange pixels in the luminance range.
    rgb = picture if picture.mode == "RGB" else picture.convert("RGB")
    small = rgb.resize((160, 120))
    r, g, b = small.split()
    both = ImageChops.darker
    warm_mask = both(r.point(_AT_LEAST[180]), g.point(_AT_LEAST[80]))
    # Saturating subtraction is exact for positive difference thresholds.
    warm_mask = both(warm_mask, ImageChops.subtract(r, g).point(_AT_LEAST[30]))
    warm_mask = both(warm_mask, ImageChops.subtract(r, b).point(_AT_LEAST[50]))
    core_mask = both(both(r.point(_AT_LEAST[230]), g.point(_AT_LEAST[160])), b.point(_BLUE_CORE))
    warm = warm_mask.histogram()[255]
    core = core_mask.histogram()[255]
    if not (warm or core):
        return 0.0, 0.0, 0
    total = small.width * small.height
    # Pillow rounds to nearest. A 3/8 bias maps the four possible
    # fractions (0, .25, .5, .75) to floor((r + 2*g + b) / 4).
    light = small.convert("L", (.25, .5, .25, -.375))
    bins = light.histogram(mask=ImageChops.lighter(warm_mask, core_mask))
    trim = sum(bins) // 10

    def percentile_index(values):
        seen = 0
        for index, count in enumerate(values):
            seen += count
            if seen > trim:
                return index
        return 0

    spread = 255 - percentile_index(reversed(bins)) - percentile_index(bins)
    return warm / total, core / total, spread

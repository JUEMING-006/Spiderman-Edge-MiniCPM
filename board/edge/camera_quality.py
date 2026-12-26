"""Bounded camera profiles shared by capture and the Feishu live page."""
from dataclasses import dataclass


@dataclass(frozen=True)
class CameraProfile:
    key: str
    width: int
    height: int
    jpeg_quality: int
    auto_exposure: bool
    warmup: int
    settle: int

    def __post_init__(self):
        if (not self.key.isascii() or not self.key.replace("_", "").isalnum()
                or (self.width, self.height) not in ((640, 480), (1280, 720), (1920, 1080))
                or not 1 <= self.jpeg_quality <= 100
                or type(self.auto_exposure) is not bool
                or not 1 <= self.warmup <= 30
                or not 1 <= self.settle <= 30):
            raise ValueError("invalid camera profile")


# Preserve the original profile as an explicit compatibility option. Existing
# callers that pass no profile keep their previous 640x480 contract.
LEGACY = CameraProfile("legacy", 640, 480, 85, False, 12, 5)

# Watch keeps exposure fixed after warmup so real lighting changes remain
# observable. Detection is downsampled to DETECTION_SIZE before NPU use.
WATCH = CameraProfile("watch", 1280, 720, 88, False, 12, 6)

LIVE_SD = CameraProfile("sd", 640, 480, 82, True, 10, 5)
LIVE_HD = CameraProfile("hd", 1280, 720, 84, True, 10, 6)
LIVE_FHD = CameraProfile("fhd", 1920, 1080, 84, True, 10, 8)
LIVE_PROFILES = {"sd": LIVE_SD, "hd": LIVE_HD, "fhd": LIVE_FHD}

# Explicit photos and MAP inspection use the largest reviewed sensor mode.
# The preview and NPU still consume a bounded downsampled frame.
PHOTO = CameraProfile("photo", 1920, 1080, 92, True, 10, 8)

DETECTION_SIZE = (640, 480)
PROFILES = {
    profile.key: profile
    for profile in (LEGACY, WATCH, LIVE_SD, LIVE_HD, LIVE_FHD, PHOTO)
}


def resolve_profile(profile):
    if isinstance(profile, CameraProfile):
        return profile
    if isinstance(profile, str) and profile in PROFILES:
        return PROFILES[profile]
    raise ValueError("unknown camera profile")


def live_profile(key):
    return LIVE_PROFILES.get(key, LIVE_HD)


def detection_size(profile):
    profile = resolve_profile(profile)
    if profile.width * 3 == profile.height * 4:
        return DETECTION_SIZE
    return (DETECTION_SIZE[0], 360)

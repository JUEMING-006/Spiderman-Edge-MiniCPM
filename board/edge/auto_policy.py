"""In-memory grants for automatic inspection during one watch round.

Only the local screen can create these grants. Phone controls may pause or
resume permissions that already exist, never widen them. Nothing in this
module is persisted: leaving, disarming, or restarting drops the policy.
"""
from dataclasses import dataclass, replace


_GRANT_FIELDS = (
    "capture", "feishu", "map", "recapture", "recapture_map", "voice",
    "safe_recapture", "record", "retain_images",
)
_PAUSE_FIELDS = (
    "feishu_paused", "map_paused", "recapture_paused", "voice_paused",
)
_FIELDS = _GRANT_FIELDS + _PAUSE_FIELDS
_PAUSE_REQUIRES = (
    ("feishu_paused", "feishu"),
    ("map_paused", "map"),
    ("recapture_paused", "recapture"),
    ("voice_paused", "voice"),
)


@dataclass(frozen=True)
class AutoPolicy:
    """One round's automatic-inspection grants; defaults are all closed."""
    capture: bool = False
    feishu: bool = False
    map: bool = False
    recapture: bool = False
    recapture_map: bool = False
    voice: bool = False
    # Allow one safety-rechecked re-capture for an initial frame that was
    # blocked by person/occlusion gates.  Off by default; still a one-round
    # grant and never widens image upload to unsafe frames.
    safe_recapture: bool = False
    # Local incident record (metrics only) and optional local image retention.
    # Both are independent of outbound grants; old files default them off.
    record: bool = False
    retain_images: bool = False
    feishu_paused: bool = False
    map_paused: bool = False
    recapture_paused: bool = False
    voice_paused: bool = False

    def __post_init__(self):
        for name in _FIELDS:
            if type(getattr(self, name)) is not bool:
                raise ValueError
        for paused, granted in _PAUSE_REQUIRES:
            if getattr(self, paused) and not getattr(self, granted):
                raise ValueError

    @property
    def capture_enabled(self):
        return self.capture or self.record

    @property
    def record_enabled(self):
        return self.record

    @property
    def retain_images_enabled(self):
        return self.record and self.retain_images

    @property
    def feishu_enabled(self):
        return self.capture and self.feishu and not self.feishu_paused

    @property
    def map_enabled(self):
        return self.capture and self.map and not self.map_paused

    @property
    def recapture_enabled(self):
        return self.capture and self.recapture and not self.recapture_paused

    @property
    def recapture_map_enabled(self):
        # Uploading a recapture still needs the MAP grant and is stopped by
        # the same phone pause as the first automatic upload.
        return self.recapture_enabled and self.recapture_map and self.map_enabled

    @property
    def safe_recapture_enabled(self):
        return (self.capture and self.safe_recapture
                and self.map and not self.map_paused
                and not self.feishu_paused)

    @property
    def voice_enabled(self):
        return self.voice and not self.voice_paused

    @property
    def outgoing_granted(self):
        return self.feishu or self.map or self.recapture or self.safe_recapture

    @property
    def any_granted(self):
        return any(getattr(self, name) for name in _GRANT_FIELDS)

    def local(self, capture=None, feishu=None, map=None, recapture=None,
              recapture_map=None, voice=None, safe_recapture=None,
              record=None, retain_images=None):
        """Return a new policy changed only by the local screen.

        ``None`` keeps an existing grant. Turning a grant off also drops its
        pause bit; all other fields, including existing pauses, are kept.
        """
        changes = dict(
            capture=capture, feishu=feishu, map=map, recapture=recapture,
            recapture_map=recapture_map, voice=voice,
            safe_recapture=safe_recapture,
            record=record, retain_images=retain_images,
        )
        for value in changes.values():
            if value is not None and type(value) is not bool:
                raise ValueError
        values = {name: getattr(self, name) for name in _FIELDS}
        for name, value in changes.items():
            if value is not None:
                values[name] = value
        for paused, granted in _PAUSE_REQUIRES:
            if not values[granted]:
                values[paused] = False
        return AutoPolicy(**values)

    @classmethod
    def reset(cls):
        """Return a fresh all-closed policy."""
        return cls()

    @classmethod
    def standard(cls):
        """Recommended local one-click package; still only a draft until save."""
        return cls(capture=True, feishu=True, map=True, recapture=True,
                   recapture_map=True, safe_recapture=True, voice=False,
                   record=True, retain_images=True)

    def remote_outgoing(self, pause):
        """Pause or resume existing outgoing grants without widening them."""
        if type(pause) is not bool:
            raise ValueError
        if not self.outgoing_granted:
            raise PermissionError
        return replace(
            self,
            feishu_paused=pause and self.feishu,
            map_paused=pause and self.map,
            recapture_paused=pause and self.recapture,
        )

    def remote_voice(self, pause):
        """Pause or resume the local voice warning if it was granted."""
        if type(pause) is not bool:
            raise ValueError
        if not self.voice:
            raise PermissionError
        return replace(self, voice_paused=pause)

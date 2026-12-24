"""Short, bounded highlight correction before the watch baseline is collected."""
import json
from statistics import median

from ..device_adapter import preview as pv


def saved_exposure():
    # Keep the current preview geometry. Changing it would reopen the camera.
    saved = pv.validate(json.loads(pv.SETTINGS.read_text("utf8")))
    return dict(pv.DEFAULTS, **{k: saved[k] for k in ("auto", "exposure", "gain", "luma")})


def fixed_settings(sample, factor=1.0):
    return pv.manual_exposure(sample, factor)


def exposure_matches(sample):
    expected = sample.settings["exposure"]
    actual = sample.measured["exposure"]
    return actual > 0 and (sample.settings["auto"] or abs(actual - expected) <= max(100, expected * .1))


def highlights(sample):
    hist = sample.histogram
    near_white = 100 * sum(hist[250:]) / sum(hist)
    return sample.bright >= 20 or near_white >= 5 or sample.mean >= 190


class HighlightGuard:
    """Only darken persistent highlights. Never chase a change while armed."""
    def __init__(self):
        self.reset()

    def reset(self, automatic=True):
        self.automatic = automatic
        self.steps = 0
        self.observations = []

    def next_settings(self, sample):
        if not self.automatic or self.steps >= 3 or not exposure_matches(sample):
            self.observations.clear()
            return None
        if not highlights(sample) or sample.mean < 85 or sample.dark > 35:
            self.observations.clear()
            return None
        self.observations.append(sample.mean)
        if len(self.observations) < 3:
            return None
        factor = .6 if median(self.observations) > 185 or sample.bright >= 40 else .8
        self.observations.clear()
        self.steps += 1
        adjusted = fixed_settings(sample, factor)
        if adjusted == sample.settings:
            self.steps = 3
            return None
        return adjusted

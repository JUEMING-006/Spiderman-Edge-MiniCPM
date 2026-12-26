"""Closed-vocabulary local Mandarin answers from the verified event snapshot."""
from pathlib import Path
from zipfile import ZipFile

try:
    from .wake_assistant import LocalAssistant
except ImportError:
    from wake_assistant import LocalAssistant


BANK = Path(__file__).with_name("wake_audio.bank")


def spoken_parts(intent, facts):
    """Return only approved segment IDs. Never play model or transcript text."""
    local = LocalAssistant()
    if intent in ("people_recent", "recent_anomaly"):
        people = intent == "people_recent"
        if not facts.events_available and (people or not facts.archive_available):
            return ("unavailable",)
        rows = (local._recent_events(facts, {"person", "more", "less"}) if people
                else local.recent_changes(facts))
        if not rows:
            return ("people_none" if people else "none",)
        count = "n" + str(len(rows)) if len(rows) <= 10 else "many"
        kind = rows[0][1].get("kind")
        detail = (kind,) if kind in ("person", "more", "less", "cover", "up", "down",
                                     "fire", "smoke") else ()
        return ("people_recent" if people else "recent", count) + detail + ("verify",)
    if intent == "current_people":
        if (not facts.people_available or type(facts.people_count) is not int
                or not 0 <= facts.people_count <= 99):
            return ("people_off",)
        return ("people" if facts.people_count else "empty",)
    if intent == "current_status":
        if facts.status_text == "未设防 · 相机关闭":
            return ("disarmed",)
        if facts.status_text.startswith("已设防"):
            return ("armed",)
        return ("unavailable",)
    if intent == "hazard_status":
        if any(k in ("fire", "smoke") for k in facts.active_hazards):
            return ("hazard",)
        return ("clear" if facts.hazards_available else "hazard_off",)
    if intent == "latest_inspection":
        return ("inspection" if isinstance(facts.inspection, dict) else "no_inspection",)
    return ({"dismiss": "dismiss", "unsupported_day": "day"}.get(intent, "unknown"),)


class ReplyPlayer:
    """Used only by the wake worker while its recorder and decoder are closed."""
    def __init__(self, audio, bank=BANK):
        self.audio = audio
        self.bank = bank

    def play(self, parts, stop):
        if stop.is_set() or not 1 <= len(parts) <= 4:
            return False
        try:
            with ZipFile(self.bank) as bank:
                if any(not 6000 < bank.getinfo(key).file_size <= 180000 for key in parts):
                    return False
                pcm = bytes(4096) + bytes(1440).join(bank.read(k) for k in parts) + bytes(12288)
        except Exception:
            return False
        if stop.is_set():
            return False
        try:
            for i in range(0, len(pcm), 2048):
                if stop.is_set():
                    return False
                self.audio.write(pcm[i:i+2048])
            # MaixCAM2 reports the software ring, not the DAC. Reset clears
            # the remaining hardware queue, so let the final silence play out.
            if not self.audio.drain(keep=lambda: not stop.is_set(), timeout=2.0):
                return False
            return not stop.wait(.2)
        finally:
            self.audio.stop()

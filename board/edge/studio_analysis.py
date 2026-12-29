"""Small, immutable event window shared by watch alerts and O5 queries.

Only the watch loop appends gate transitions. Neither query nor delivery can
refresh a signal, change an alarm, trigger a model, or retain a camera frame.
"""
import math


_KINDS = ("fire", "smoke", "cover", "person", "more", "less", "up", "down")
_WINDOW = 120.0


def recent(signals, now):
    if type(signals) is not tuple or len(signals) > 2 * len(_KINDS):
        raise ValueError
    result = []
    for item in signals:
        if type(item) is not tuple or len(item) != 2:
            raise ValueError
        kind, at = item
        if (kind not in _KINDS or type(at) not in (int, float)
                or not math.isfinite(at) or not 0 <= at <= now):
            raise ValueError
        if now - at <= _WINDOW:
            result.append(item)
    return tuple(result)


def observe(signals, events, at):
    """Keep at most two distinct trigger times per kind, never per-frame data."""
    if not math.isfinite(at) or at < 0:
        return ()
    if signals and signals[-1][1] > at:
        signals = ()
    current = recent(signals, at)
    for kind in _KINDS:
        if kind not in events or (kind, at) in current:
            continue
        previous = [item for item in current if item[0] == kind]
        if len(previous) >= 2:
            current = tuple(item for item in current if item != previous[0])
        current += ((kind, at),)
    return current


def attention_label(snapshot, now):
    """Only fixed candidate labels can leave the local signal window."""
    if (not isinstance(snapshot, dict) or snapshot.get("online") is not True
            or snapshot.get("privacy") is not False or snapshot.get("fault") is not False
            or snapshot.get("mode") not in ("armed", "pending")
            or snapshot.get("camera") is not True):
        return ""
    captured = snapshot.get("captured_monotonic")
    if type(captured) not in (int, float) or not 0 <= now - captured <= 5:
        return ""
    signals = recent(snapshot.get("recent_signals", ()), now)
    kinds = {kind for kind, _ in signals}
    detected = snapshot.get("detected_monotonic")
    if (snapshot.get("hazards_available") is True
            and type(detected) in (int, float) and 0 <= now - detected <= 5
            and detected <= captured + 0.001):
        kinds.update(k for k in snapshot.get("active_hazards", ()) if k in ("fire", "smoke"))
    if "fire" in kinds and "smoke" in kinds:
        return "疑似火焰和烟雾"
    if "fire" in kinds:
        return "疑似火焰"
    if "smoke" in kinds:
        return "疑似烟雾"
    return "镜头疑似遮挡" if "cover" in kinds else ""


def assessment(signals, active=()):
    """Prioritize visible evidence. Never infer cause, identity or recovery."""
    times = dict(signals)
    kinds = set(times).union(active)
    if kinds.intersection(("fire", "smoke")):
        if "fire" in kinds and "smoke" in kinds:
            together = "fire" in times and times["fire"] == times.get("smoke")
            reason = "疑似烟火同时触发" if together else "疑似烟雾和火焰均有提示"
        elif "fire" in kinds:
            reason = "疑似火焰"
        else:
            reason = "疑似烟雾"
        if "cover" in kinds:
            reason += "，另有疑似遮挡"
        return reason + "，优先人工核实现场"
    if "cover" in kinds:
        if kinds.intersection(("person", "more", "less")):
            return "疑似遮挡并有人形变化，请先核对视野，人数待核实"
        return "疑似遮挡，请核对镜头视野与照明"
    people = [kind for kind, _ in signals if kind in ("person", "more", "less")]
    if people:
        note = "多次人形变化" if len(people) > 1 else "有人形变化"
        return note + "，请核对进出情况，身份未知"
    if kinds.intersection(("up", "down")):
        return "亮度变化，请检查照明与曝光"
    return ""

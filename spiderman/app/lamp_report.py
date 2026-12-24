"""Read-only field notes. Never infer ground truth or handling from a decision."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from .checklist_config import OBS


_OBS = Draft202012Validator(OBS)
_LABELS = ("on", "off", "occluded")
_MODES = ("live", "synthetic")
_ERRORS = ("timeout", "access_denied", "transport_error", "invalid_response", "model_mismatch")


@dataclass(frozen=True)
class _Record:
    mode: str
    phase: str
    round_id: str | None
    label: str | None
    task: str
    start: int
    end: int
    outcome: str
    evidence: str | None = None
    binding: tuple = ()
    elapsed: int | None = None
    detail: str | None = None


def _require(ok):
    if not ok:
        raise ValueError("inconsistent lamp record")


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _text(value):
    _require(isinstance(value, str) and value.strip())
    return value


def _ms(value):
    _require(type(value) is int and value >= 0)
    return value


def _parse(data):
    mode, phase, label, group = (data[k] for k in ("mode", "phase", "label", "round_id"))
    _require(data["version"] == "1" and mode in _MODES and label in (*_LABELS, None))
    if phase == "sample":
        _require(group is None)
    else:
        _require(phase in ("before", "after") and _text(group))
    result = data["result"]
    _require(result["version"] == "1" and result["scene_id"] == "desk-lamp"
             and result["execution_requested"] is False)
    _text(result["inspection_id"])
    scope = tuple(_text(result[k]) for k in ("scene_revision", "deployment_id", "deployment_revision"))
    task = _text(data["task_id"])
    start, end = _ms(data["requested_at_ms"]), _ms(result["evaluated_at_ms"])
    _require(start <= end)
    fields = (mode, phase, group, label, task, start, end)
    item, = result["items"]
    _require(item["check_id"] == "lighting" and item["required"] is True)
    decision = (result["status"], item["status"], item["reason"])
    obs = item["observation"]
    if obs is None:
        _require(decision == ("needs_review", "review", "missing_observation"))
        _require(data["failure"] in ("capture_failed", "capture_mismatch", "capture_time_invalid"))
        return _Record(*fields, data["failure"])

    _require("failure" not in data and _OBS.is_valid(obs) and obs["check_id"] == "lighting"
             and obs["task_id"] == task and obs["evidence_ref"] == "frame/" + obs["evidence_id"])
    _require(start <= _ms(obs["observed_at_ms"]) <= _ms(data["received_at_ms"])
             <= _ms(data["inference_finished_at_ms"]) <= end)
    source, model = obs["source_id"], _text(data["model_id"])
    if mode == "live":
        _require(source != "simulated-pineacam" and model != "simulated-minicpm"
                 and result["deployment_id"] != "pineacam-replay")
    finding, detail = obs["finding"], obs["detail"]
    if finding == "known":
        outcome = obs["observed_state"]
        _require(outcome in ("on", "off") and detail == "lamp_visible")
        expected = ("needs_attention", "abnormal", "mismatch") if outcome == "on" else (
            "passed", "normal", "match")
    else:
        _require(detail in (_ERRORS if finding == "error" else ("uncertain", "occluded", "wrong_target")))
        expected = ("needs_review", "review", finding)
        outcome = detail
    if decision == ("needs_review", "review", "stale_evidence"):
        outcome = "stale_evidence"
    else:
        _require(decision == expected)
    return _Record(*fields, outcome, obs["evidence_id"], (*scope, source, model),
                   _ms(data["elapsed_ms"]), detail)


def _timing(values):
    return {"count": len(values), "min": min(values, default=None), "max": max(values, default=None)}


def _counts(rows):
    counts = Counter(r.outcome for r in rows)
    labels = {}
    for label in _LABELS:
        group = [r for r in rows if r.label == label]
        labels[label] = {"attempts": len(group),
                         "with_evidence": sum(r.evidence is not None for r in group),
                         "correct": sum(r.outcome == label for r in group)}
    return {
        "attempts": len(rows),
        "with_evidence": sum(r.evidence is not None for r in rows),
        "unlabeled": sum(r.label is None for r in rows),
        "by_label": labels,
        "outcomes": dict(counts),
        "model_errors": dict(Counter(r.detail for r in rows if r.detail in _ERRORS)),
        "needs_review": len(rows) - counts["on"] - counts["off"],
        "false_alerts": sum(r.label == "off" and r.outcome == "on" for r in rows),
        "missed_alerts": sum(r.label == "on" and r.outcome == "off" for r in rows),
        "occluded_passes": sum(r.label == "occluded" and r.outcome == "off" for r in rows),
        "model_ms": _timing([r.elapsed for r in rows if r.elapsed is not None]),
        "total_ms": _timing([r.end - r.start for r in rows]),
    }


def _summary(rows, excluded_rounds):
    pairs = defaultdict(list)
    for row in rows:
        if row.phase != "sample":
            pairs[row.round_id].append(row)
    matched = 0
    for key, group in pairs.items():
        if key in excluded_rounds or len(group) != 2 or {r.phase for r in group} != {"before", "after"}:
            continue
        first, last = sorted(group, key=lambda r: r.phase == "after")
        if (first.label == first.outcome == "on" and last.label == last.outcome == "off"
                and first.binding == last.binding and first.end < last.start):
            matched += 1
    return {
        "samples": _counts([r for r in rows if r.phase == "sample"]),
        "comparisons": {"rounds": len(pairs.keys() | excluded_rounds), "matched": matched,
                        "records": _counts([r for r in rows if r.phase != "sample"])},
    }


def summarize(folder: Path) -> dict:
    """Group validated v1 reports without leaking filenames, source IDs or model responses."""
    if not folder.is_dir():
        raise ValueError("lamp report directory not found")
    rows = []
    invalid = 0
    for path in sorted(folder.glob("*.json")):
        try:
            _require(not path.is_symlink() and path.is_file())
            rows.append(_parse(json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique)))
        except (ValueError, KeyError, TypeError, OSError, RecursionError):
            invalid += 1
    tasks = Counter(r.task for r in rows)
    evidence = Counter(r.evidence for r in rows if r.evidence)
    unique = defaultdict(list)
    blocked = defaultdict(set)
    duplicates = 0
    for row in rows:
        if tasks[row.task] > 1 or evidence[row.evidence] > 1:
            duplicates += 1
            if row.round_id:
                blocked[row.mode].add(row.round_id)
        else:
            unique[row.mode].append(row)
    return {
        "files": len(rows) + invalid, "invalid": invalid, "duplicates": duplicates,
        **{mode: _summary(unique[mode], blocked[mode]) for mode in _MODES},
    }

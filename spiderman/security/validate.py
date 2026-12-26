"""Pure-standard-library validation for the security-v1 wire contract.

The board application cannot rely on the desktop ``jsonschema`` dependency.
This module mirrors ``security-v1.schema.json`` for the bounded report shape
while keeping error messages safe and independent of untrusted input.
"""
from __future__ import annotations

import math
import re


SECURITY_VERSION = "security-v1"

_REPORT_FIELDS = {
    "version", "checked_at_ms", "summary", "events", "limitations",
}
_SUMMARY_FIELDS = {
    "normal", "events", "warning", "critical", "unknown",
}
_EVENT_FIELDS = {
    "version", "event_id", "observed_at_ms", "source", "event_type",
    "status", "severity", "summary", "evidence", "limitations",
}
_SOURCES = {"host", "network", "service", "security-lab"}
_STATUSES = {"observed", "suspected", "unknown"}
_SEVERITIES = {"info", "warning", "critical"}
_EVENT_ID = re.compile(r"SEC-[0-9a-f]{8}")
_EVENT_TYPE = re.compile(r"[a-z][a-z0-9_]{0,59}")
_EVIDENCE_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")
_MAX_NUMBER = 1_000_000_000_000


class SecurityContractError(ValueError):
    """The security report violates the security-v1 contract."""


def _fail(path: str, message: str) -> None:
    raise SecurityContractError(f"{path}: {message}")


def _is_integer(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return (isinstance(value, float) and math.isfinite(value)
            and value.is_integer())


def _is_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _require_object(value, path: str, fields: set[str]) -> dict:
    if not isinstance(value, dict):
        _fail(path, "must be an object")
    if set(value) != fields:
        _fail(path, "fields do not match the contract")
    return value


def _require_text(value, path: str, minimum: int, maximum: int) -> str:
    if not isinstance(value, str):
        _fail(path, "must be a string")
    if not minimum <= len(value) <= maximum:
        _fail(path, "string length is out of range")
    return value


def _require_integer(value, path: str, minimum: int, maximum: int | None = None) -> int:
    if not _is_integer(value):
        _fail(path, "must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        _fail(path, "integer is out of range")
    return int(value)


def _require_list(value, path: str, maximum: int) -> list:
    if not isinstance(value, list):
        _fail(path, "must be an array")
    if len(value) > maximum:
        _fail(path, "array has too many items")
    return value


def _validate_evidence_value(value, path: str) -> None:
    if isinstance(value, bool):
        return
    if _is_integer(value):
        if -_MAX_NUMBER <= value <= _MAX_NUMBER:
            return
        _fail(path, "integer is out of range")
    if _is_number(value):
        if -_MAX_NUMBER <= value <= _MAX_NUMBER:
            return
        _fail(path, "number is out of range")
    if isinstance(value, str):
        _require_text(value, path, 1, 80)
        return
    if isinstance(value, list):
        if len(value) > 20:
            _fail(path, "array has too many items")
        for index, item in enumerate(value):
            _require_integer(item, f"{path}.{index}", 0, _MAX_NUMBER)
        return
    _fail(path, "unsupported evidence value")


def _validate_event(event, path: str) -> None:
    _require_object(event, path, _EVENT_FIELDS)
    if event["version"] != SECURITY_VERSION:
        _fail(f"{path}.version", "unsupported version")
    if (not isinstance(event["event_id"], str)
            or _EVENT_ID.fullmatch(event["event_id"]) is None):
        _fail(f"{path}.event_id", "invalid event id")
    _require_integer(event["observed_at_ms"], f"{path}.observed_at_ms", 0)
    if (not isinstance(event["source"], str)
            or event["source"] not in _SOURCES):
        _fail(f"{path}.source", "invalid source")
    if (not isinstance(event["event_type"], str)
            or _EVENT_TYPE.fullmatch(event["event_type"]) is None):
        _fail(f"{path}.event_type", "invalid event type")
    if (not isinstance(event["status"], str)
            or event["status"] not in _STATUSES):
        _fail(f"{path}.status", "invalid status")
    if (not isinstance(event["severity"], str)
            or event["severity"] not in _SEVERITIES):
        _fail(f"{path}.severity", "invalid severity")
    _require_text(event["summary"], f"{path}.summary", 1, 200)

    evidence = event["evidence"]
    if not isinstance(evidence, dict):
        _fail(f"{path}.evidence", "must be an object")
    if len(evidence) > 8:
        _fail(f"{path}.evidence", "object has too many properties")
    for key, value in evidence.items():
        if not isinstance(key, str) or _EVIDENCE_KEY.fullmatch(key) is None:
            _fail(f"{path}.evidence", "invalid property name")
        _validate_evidence_value(value, f"{path}.evidence.{key}")

    limitations = _require_list(event["limitations"], f"{path}.limitations", 10)
    for index, item in enumerate(limitations):
        _require_text(item, f"{path}.limitations.{index}", 1, 200)


def validate_report(report: dict) -> dict:
    """Validate and return a security-v1 report without mutating it."""
    fields = _REPORT_FIELDS
    if isinstance(report, dict) and "metrics" in report:
        fields = fields | {"metrics"}
        metrics = _require_object(report["metrics"], "metrics", {
            "version", "cpu_percent", "memory_percent", "disk_percent",
            "gateway", "connections", "listeners"})
        if metrics["version"] != "pc-metrics-v1":
            _fail("metrics.version", "unsupported version")
        if metrics["gateway"] is not None and type(metrics["gateway"]) is not bool:
            _fail("metrics.gateway", "invalid gateway status")
        for key in ("cpu_percent", "memory_percent", "disk_percent"):
            value = metrics[key]
            if value is not None and (not _is_number(value) or not 0 <= value <= 100):
                _fail(key, "invalid percentage")
        for key, maximum in (("listeners", 65535), ("connections", 10_000_000)):
            if metrics[key] is not None:
                _require_integer(metrics[key], key, 0, maximum)
    _require_object(report, "report", fields)
    if report["version"] != SECURITY_VERSION:
        _fail("report.version", "unsupported version")
    _require_integer(report["checked_at_ms"], "report.checked_at_ms", 0)

    summary = _require_object(report["summary"], "report.summary", _SUMMARY_FIELDS)
    if not isinstance(summary["normal"], bool):
        _fail("report.summary.normal", "must be a boolean")
    for key in ("events", "warning", "critical", "unknown"):
        _require_integer(summary[key], f"report.summary.{key}", 0, 100)

    events = _require_list(report["events"], "report.events", 100)
    for index, event in enumerate(events):
        _validate_event(event, f"report.events.{index}")

    limitations = _require_list(report["limitations"], "report.limitations", 20)
    seen = set()
    for index, item in enumerate(limitations):
        text = _require_text(item, f"report.limitations.{index}", 1, 200)
        if text in seen:
            _fail(f"report.limitations.{index}", "duplicate limitation")
        seen.add(text)
    return report

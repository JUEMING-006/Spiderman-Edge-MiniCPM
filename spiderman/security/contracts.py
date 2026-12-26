"""Stable contracts for the lightweight security monitoring domain."""
from __future__ import annotations

import hashlib
from importlib.resources import files
import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

SECURITY_VERSION = "security-v1"
EVENT_STATUSES = ("observed", "suspected", "unknown")
SEVERITIES = ("info", "warning", "critical")
SOURCES = ("host", "network", "service", "security-lab")
SCHEMA = json.loads(
    files(__package__).joinpath("security-v1.schema.json").read_text("utf-8"))
Draft202012Validator.check_schema(SCHEMA)
_REPORT_VALIDATOR = Draft202012Validator(SCHEMA)


class SecurityContractError(ValueError):
    """The security report violates the versioned wire contract."""


def validate_report(report: dict) -> dict:
    try:
        _REPORT_VALIDATOR.validate(report)
    except ValidationError as exc:
        path = ".".join(map(str, exc.absolute_path)) or "$"
        raise SecurityContractError(f"{path}: {exc.message}") from None
    return report


def _event_id(source: str, event_type: str, evidence: dict) -> str:
    canonical = json.dumps(
        {"source": source, "event_type": event_type, "evidence": evidence},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return "SEC-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]


def make_event(
    *,
    observed_at_ms: int,
    source: str,
    event_type: str,
    status: str,
    severity: str,
    summary: str,
    evidence: dict,
    limitations: list[str] | tuple[str, ...] = (),
) -> dict:
    """Build one bounded, deterministic event without raw host identifiers."""
    if type(observed_at_ms) is not int or observed_at_ms < 0:
        raise ValueError("observed_at_ms must be a non-negative integer")
    if source not in SOURCES:
        raise ValueError("invalid security event source")
    if status not in EVENT_STATUSES:
        raise ValueError("invalid security event status")
    if severity not in SEVERITIES:
        raise ValueError("invalid security event severity")
    if not isinstance(event_type, str) or not event_type:
        raise ValueError("event_type is required")
    if not isinstance(summary, str) or not summary or len(summary) > 200:
        raise ValueError("summary is invalid")
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    return {
        "version": SECURITY_VERSION,
        "event_id": _event_id(source, event_type, evidence),
        "observed_at_ms": observed_at_ms,
        "source": source,
        "event_type": event_type,
        "status": status,
        "severity": severity,
        "summary": summary,
        "evidence": evidence,
        "limitations": list(limitations),
    }

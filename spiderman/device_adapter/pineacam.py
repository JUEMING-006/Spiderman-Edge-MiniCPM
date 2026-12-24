"""Invoke an independent PineaCAM capture and validate its v1 output."""
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.resources import files
import json
import re
import subprocess

from jsonschema import Draft202012Validator


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_SCHEMA = json.loads(files(__package__).joinpath("pineacam-frame-v1.schema.json").read_text("utf-8"))
Draft202012Validator.check_schema(_SCHEMA)
_FRAME = Draft202012Validator(_SCHEMA)


@dataclass(frozen=True)
class Frame:
    task_id: str
    source_id: str
    evidence_id: str
    observed_at_ms: int
    jpeg: bytes = field(repr=False)


def _check_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid capture identifier")


@dataclass(frozen=True)
class SSHCapture:
    """Use a preconfigured SSH alias and a previously verified host key."""

    host: str

    def __call__(self, task_id: str) -> bytes:
        _check_id(task_id)
        _check_id(self.host)
        command = [
            "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            self.host, "python3", "-B", "spiderman-pineacam/main.py", task_id,
        ]
        try:
            return subprocess.run(
                command, check=True, timeout=20, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ).stdout
        except subprocess.TimeoutExpired:
            raise TimeoutError("PineaCAM capture timed out") from None
        except subprocess.CalledProcessError:
            raise OSError("PineaCAM unavailable or capture failed") from None


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate field")
    return data


@dataclass(frozen=True)
class PineaCAM:
    source_id: str
    run: Callable[[str], bytes]

    def capture(self, task_id: str) -> Frame:
        """Use a fresh task ID for every request, including retries."""
        _check_id(self.source_id)
        _check_id(task_id)
        raw = self.run(task_id)
        try:
            data = json.loads(raw, object_pairs_hook=_unique_fields)
            if not _FRAME.is_valid(data):
                raise ValueError
            if data["source_id"] != self.source_id or data["task_id"] != task_id:
                raise ValueError
            evidence = data["evidence_id"]
            observed = data["observed_at_ms"]
            if type(observed) is not int:
                raise ValueError
            jpeg = base64.b64decode(data["jpeg_base64"], validate=True)
            if not jpeg.startswith(b"\xff\xd8\xff") or not jpeg.endswith(b"\xff\xd9"):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            # Keep payloads and image bytes out of exception messages.
            raise ValueError("invalid or unrelated PineaCAM frame") from None
        return Frame(task_id, self.source_id, evidence, observed, jpeg)

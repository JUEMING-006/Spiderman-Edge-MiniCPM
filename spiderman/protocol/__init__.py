"""Runtime validation of the language-neutral wire contract."""
import json
from importlib.resources import files

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

SCHEMA = json.loads(files(__package__).joinpath("v0.1.schema.json").read_text("utf-8"))
Draft202012Validator.check_schema(SCHEMA)
_VALIDATORS = {
    item["$ref"].split("/")[-1]: Draft202012Validator(
        {"$defs": SCHEMA["$defs"], "$ref": item["$ref"]}
    )
    for item in SCHEMA["oneOf"]
}
VERSION = "0.1"
CORRELATION = ("task_id", "device_id", "assignment_id", "command_id")


class ContractError(ValueError):
    """The payload violates the wire contract."""


def validate(message: dict, expected: str | None = None) -> dict:
    kind = message.get("kind") if isinstance(message, dict) else None
    if not isinstance(kind, str) or kind not in _VALIDATORS:
        raise ContractError("unknown message kind")
    if expected and kind != expected:
        raise ContractError(f"expected {expected}, got {kind}")
    try:
        _VALIDATORS[kind].validate(message)
    except ValidationError as exc:
        path = ".".join(map(str, exc.absolute_path)) or "$"
        raise ContractError(f"{kind}.{path}: {exc.message}") from None
    return message


def message(kind: str, **fields) -> dict:
    return validate({"version": VERSION, "kind": kind, **fields})


def correlation(payload: dict) -> dict:
    return {key: payload[key] for key in CORRELATION}

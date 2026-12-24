"""Decision types and policy contracts. Policies never send commands."""
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class Decision:
    report: str
    action: str | None = None
    target: str | None = None
    outcome: str = "report"
    reason: str = ""
    backend: str = ""


class Policy(Protocol):
    def decide(self, observation: dict, devices: tuple[dict, ...]) -> Decision:
        """Return a report and an optional requested capability."""
        ...


@dataclass(frozen=True)
class Authorization:
    allowed: bool
    reason: str
    expires_at_ms: int | None = None


@runtime_checkable
class ExecutionGuard(Protocol):
    def authorize(self, observation: dict, device: dict, action: str) -> Authorization:
        """Read current trusted context immediately before dispatch."""
        ...

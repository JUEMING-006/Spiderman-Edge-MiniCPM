"""Observation interface for local and remote model adapters."""
from typing import Protocol


class Agent(Protocol):
    def observe(self, task: dict) -> dict:
        """Return an observation correlated with this task."""
        ...

"""Device interface for the local controller."""
from typing import Protocol


class Device(Protocol):
    def describe(self) -> dict:
        """Return a device message containing the stable ID and capabilities."""
        ...

    def submit(self, command: dict) -> dict:
        """Return a receipt. Later events enter Controller.receive separately."""
        ...

    def cancel(self, request: dict) -> dict:
        """Request cancellation of this assignment; return the device's receipt."""
        ...

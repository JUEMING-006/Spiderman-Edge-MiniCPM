"""In-process device with correlated receipts and idempotent delivery."""
from collections.abc import Callable

from ..app.controller import now_ms
from ..protocol import correlation, message, validate


class MockDevice:
    def __init__(self, device_id: str, capabilities: list[str], *,
                 deferred: bool = False, clock: Callable[[], int] = now_ms):
        self.info = message("device", device_id=device_id, capabilities=list(capabilities))
        self.deferred = deferred
        self.clock = clock
        self.indicator = False
        self.commands: dict[str, dict] = {}
        self.receipts: dict[str, dict] = {}

    def describe(self) -> dict:
        return self.info

    @staticmethod
    def _reply(command: dict, status: str, detail: str) -> dict:
        return message("receipt", **correlation(command), status=status, detail=detail)

    def submit(self, command: dict) -> dict:
        validate(command, "command")
        key = command["command_id"]
        if key in self.commands:
            if self.commands[key] != command:
                return self._reply(command, "failed", "command_id conflict")
            return self.receipts[key].copy()
        if command["device_id"] != self.info["device_id"]:
            return self._reply(command, "failed", "wrong device")
        self.commands[key] = command.copy()
        if command["action"] not in self.info["capabilities"]:
            self.receipts[key] = self._reply(command, "failed", "unsupported capability")
        elif command["expires_at_ms"] <= self.clock():
            self.receipts[key] = self._reply(command, "failed", "expired")
        else:
            self.receipts[key] = self._reply(command, "accepted", "queued")
            if not self.deferred:
                return self.finish(key)
        return self.receipts[key].copy()

    def finish(self, key: str) -> dict:
        command = self.commands[key]
        if self.receipts[key]["status"] == "accepted":
            if command["expires_at_ms"] <= self.clock():
                reply = self._reply(command, "failed", "expired before execution")
            else:
                if command["action"] in {"indicator.on", "indicator.off"}:
                    self.indicator = command["action"] == "indicator.on"
                reply = self._reply(command, "succeeded", "simulated action completed")
                if command["action"].startswith("indicator."):
                    reply["indicator_on"] = self.indicator
            self.receipts[key] = reply
        return self.receipts[key].copy()

    def cancel(self, request: dict) -> dict:
        validate(request, "cancel")
        key = request["command_id"]
        cmd = self.commands.get(key)
        if not cmd or correlation(cmd) != correlation(request):
            return self._reply(request, "failed", "unknown assignment")
        if self.receipts[key]["status"] == "accepted":
            self.receipts[key] = self._reply(cmd, "cancelled", "removed from queue")
        return self.receipts[key].copy()

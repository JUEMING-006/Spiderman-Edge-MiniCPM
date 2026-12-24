from time import time_ns

from ..decision import Decision
from ..protocol import message


class FixtureAgent:
    """Returns a fixed example; performs no image or language inference."""

    def observe(self, task: dict) -> dict:
        return message("observation", task_id=task["task_id"], source="fixture-camera",
                       observed_at_ms=time_ns() // 1_000_000,
                       intent="report_marker", finding="present", detail="固定样例中出现标记")


class DemoPolicy:
    def __init__(self, action: str = "indicator.on"):
        self.action = action

    def decide(self, observation: dict, devices: tuple[dict, ...]) -> Decision:
        if observation["intent"] == "report_marker" and observation["finding"] == "present":
            return Decision("已记录测试标记", self.action, outcome="execute",
                            reason="demo_only", backend="fixture")
        return Decision(observation["detail"])

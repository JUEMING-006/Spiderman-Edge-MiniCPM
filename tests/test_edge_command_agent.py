"""Offline tests for the Feishu natural-language tool router."""
import json
import unittest

from board.edge.command_agent import AgentAction, CommandAgent, route_local, validate_action
from spiderman.agent.minicpm import MiniCPM


class FakePlanner:
    def __init__(self, value=None, error=None):
        self.value, self.error, self.calls = value, error, []

    def complete_json(self, system, user):
        self.calls.append((system, user))
        if self.error:
            raise self.error
        return self.value


class CommandAgentTests(unittest.TestCase):
    def test_local_volume_and_action_routes(self):
        self.assertEqual(route_local("把音量调到75"), AgentAction("set_volume", {"level": 75}))
        self.assertEqual(route_local("声音调到120"), AgentAction("set_volume", {"level": 100}))
        self.assertEqual(route_local("声音小一点"), AgentAction("adjust_volume", {"direction": "down"}))
        self.assertEqual(route_local("大点声"), AgentAction("adjust_volume", {"direction": "up"}))
        self.assertEqual(route_local("帮我拍张照看看").name, "capture_photo")
        self.assertEqual(route_local("打开实时视频看看").name, "view_live")
        self.assertEqual(route_local("开始值守").name, "arm_watch")
        self.assertEqual(route_local("把值守关掉").name, "disarm_watch")
        self.assertEqual(route_local("检查一下现场有没有火").name, "start_inspection")
        self.assertEqual(route_local("警告一下现场").name, "warning")
        self.assertEqual(route_local("现在情况怎么样").name, "get_status")
        self.assertEqual(route_local("你好").name, "unknown")
        self.assertIsNone(route_local("讲个笑话"))

    def test_model_fallback_is_whitelisted_and_strict(self):
        fake = FakePlanner({"tool": "capture_photo", "args": {}})
        agent = CommandAgent(fake)
        self.assertEqual(agent.plan("帮我看看那边现在是什么样子", {}), AgentAction("capture_photo", {}))
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("白名单", fake.calls[0][0])
        self.assertIn("工具清单", fake.calls[0][0])
        self.assertEqual(json.loads(fake.calls[0][1])["message"], "帮我看看那边现在是什么样子")
        for bad in (
                {"tool": "shell", "args": {}},
                {"tool": "capture_photo", "args": {"force": True}},
                {"tool": "set_volume", "args": {"level": 101}},
                {"tool": "set_volume", "args": {"level": True}},
                {"tool": "adjust_volume", "args": {"direction": "left"}},
                "not-an-object"):
            with self.assertRaises(ValueError):
                validate_action(bad)
        self.assertEqual(CommandAgent(FakePlanner(error=RuntimeError())).plan("讲个笑话", {}),
                         AgentAction("unknown", {}))
        self.assertEqual(CommandAgent(None).plan("讲个笑话", {}), AgentAction("unknown", {}))

    def test_complete_json_uses_text_only_messages_and_strict_envelope(self):
        captured = {}

        def transport(payload):
            captured.update(payload)
            return {"model": "m1", "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"tool":"get_status","args":{}}'}}]}

        model = MiniCPM(model_id="m1", transport=transport)
        self.assertEqual(model.complete_json("sys", "user"), {"tool": "get_status", "args": {}})
        self.assertEqual(captured["temperature"], 0)
        self.assertEqual([m["role"] for m in captured["messages"]], ["system", "user"])
        self.assertNotIn("tools", captured)


if __name__ == "__main__":
    unittest.main()

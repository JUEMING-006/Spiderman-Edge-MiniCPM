import json
from pathlib import Path
import unittest

from spiderman.app.controller import Controller
from spiderman.mocks.device import MockDevice
from spiderman.mocks.fixtures import DemoPolicy, FixtureAgent
from spiderman.protocol import ContractError, SCHEMA, correlation, message, validate
from jsonschema import Draft202012Validator


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def fixture(name):
    return json.loads((EXAMPLES / f"{name}.json").read_text("utf-8"))


def task(key):
    return {**fixture("task"), "task_id": key}


class SchemaTests(unittest.TestCase):
    def test_published_examples_and_language_neutral_schema_agree(self):
        public = Draft202012Validator(SCHEMA)
        for path in EXAMPLES.glob("*.json"):
            with self.subTest(file=path.name):
                body = fixture(path.stem)
                valid = not path.name.startswith("invalid-")
                self.assertEqual(public.is_valid(body), valid)
                if valid:
                    self.assertEqual(validate(body), body)
                else:
                    with self.assertRaises(ContractError):
                        validate(body)

    def test_invalid_version_missing_fields_and_unknown_messages(self):
        source = fixture("observation")
        for data in ([], {**source, "version": "9"}, {**source, "kind": []},
                     {**source, "action": "indicator.on"}, {**source, "finding": "maybe"}):
            with self.subTest(data=data), self.assertRaises(ContractError):
                validate(data)
        del source["source"]
        with self.assertRaises(ContractError):
            validate(source)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.agent = FixtureAgent()
        self.slow = MockDevice("desk", ["indicator.on", "indicator.read"], deferred=True)
        self.sensor = MockDevice("sensor", ["sample.inspect"], deferred=True)
        self.core = Controller([self.slow, self.sensor])

    def test_two_devices_and_reverse_receipts(self):
        desk = self.core.start(task("desk-task"), self.agent, DemoPolicy())
        sensor = self.core.start(task("sensor-task"), self.agent, DemoPolicy("sample.inspect"))
        self.assertEqual(desk.command["device_id"], "desk")
        self.assertEqual(sensor.command["device_id"], "sensor")
        reply = self.sensor.finish(sensor.command["command_id"])
        self.assertFalse(self.core.receive({**reply, "task_id": desk.task_id}))
        self.assertFalse(self.core.receive({**reply, "assignment_id": "stale"}))
        self.assertTrue(self.core.receive(reply))
        self.assertEqual(desk.state, "accepted")
        self.assertTrue(self.core.receive(self.slow.finish(desk.command["command_id"])))
        self.assertEqual((desk.state, sensor.state), ("succeeded", "succeeded"))
        self.assertTrue(self.slow.indicator)

    def test_progress_cancel_and_late_success(self):
        run = self.core.start(task("long"), self.agent, DemoPolicy())
        ids = correlation(run.command)
        self.assertTrue(self.core.receive(message("receipt", **ids, status="running", detail="busy")))
        self.assertFalse(self.core.receive(message("receipt", **ids, status="accepted", detail="late ACK")))
        self.assertEqual(run.state, "running")
        self.assertEqual(self.core.cancel("long").state, "cancelled")
        self.assertFalse(self.core.receive(message("receipt", **ids, status="succeeded", detail="late result")))
        self.assertEqual(run.state, "cancelled")
        self.assertEqual(self.slow.finish(ids["command_id"])["status"], "cancelled")
        self.assertFalse(self.slow.indicator)

    def test_expiration_at_execution_time_and_deduplication(self):
        device = MockDevice("desk-1", ["indicator.on"], deferred=True, clock=lambda: 1000)
        cmd = fixture("command")
        self.assertEqual(device.submit(cmd)["status"], "accepted")
        self.assertEqual(device.submit(cmd)["status"], "accepted")
        device.clock = lambda: cmd["expires_at_ms"]
        self.assertEqual(device.finish(cmd["command_id"])["status"], "failed")
        self.assertFalse(device.indicator)
        self.assertEqual(device.submit(cmd)["status"], "failed")
        for invalid in ({**cmd, "command_id": "fresh-but-expired"},
                        {**cmd, "expires_at_ms": 5000},
                        {**cmd, "device_id": "other", "command_id": "wrong-device"}):
            self.assertEqual(device.submit(invalid)["status"], "failed")

    def test_device_state_query_and_duplicate_completed_command(self):
        device = MockDevice("desk-1", ["indicator.on", "indicator.off", "indicator.read"], clock=lambda: 1000)
        on = fixture("command")
        first = device.submit(on)
        self.assertTrue(first["indicator_on"])
        device.submit({**on, "command_id": "off", "action": "indicator.off"})
        self.assertEqual(device.submit(on), first)
        actual = device.submit({**on, "command_id": "read", "action": "indicator.read"})
        self.assertFalse(actual["indicator_on"])

    def test_reading_indicator_preserves_on_state(self):
        device = MockDevice("desk-1", ["indicator.on", "indicator.read"], clock=lambda: 1000)
        command = fixture("command")
        device.submit(command)
        reply = device.submit({**command, "command_id": "query", "action": "indicator.read"})
        self.assertTrue(reply["indicator_on"])
        self.assertTrue(device.indicator)

    def test_lost_ack_is_unknown_until_correlated_result(self):
        class LostAck(MockDevice):
            def submit(self, cmd):
                super().submit(cmd)
                raise TimeoutError("lost ACK")
        device = LostAck("desk", ["indicator.on"])
        controller = Controller([device])
        run = controller.start(task("lost"), self.agent, DemoPolicy())
        self.assertEqual(run.state, "unknown")
        self.assertTrue(device.indicator)
        self.assertTrue(controller.receive(device.finish(run.command["command_id"])))
        self.assertEqual(run.state, "succeeded")

    def test_no_device_and_no_cross_target_fallback(self):
        run = self.core.start(task("wrong"), self.agent, DemoPolicy(), target="sensor")
        self.assertEqual(run.state, "unsupported")
        self.assertTrue(run.report)
        self.assertIsNone(run.command)
        self.assertFalse(self.slow.commands or self.sensor.commands)

    def test_bad_or_uncertain_observations_never_dispatch(self):
        class Agent:
            def __init__(self, changes):
                self.changes = changes

            def observe(self, request):
                return {**fixture("observation"), "task_id": request["task_id"], **self.changes}

        for i, changes in enumerate(({"finding": "uncertain"}, {"finding": "error"},
                                     {"task_id": "other"}, {"finding": "bogus"})):
            run = self.core.start(task(f"bad-{i}"), Agent(changes), DemoPolicy())
            self.assertIsNone(run.command)
        self.assertFalse(self.slow.commands or self.sensor.commands)

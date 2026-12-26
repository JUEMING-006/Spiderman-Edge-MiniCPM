import sqlite3
import tempfile
import unittest
from pathlib import Path

from spiderman.security.lan.store import (
    CommandUnavailable,
    DeviceOffline,
    LanStore,
    PairingError,
    PairingRateLimited,
)


REPORT = {
    "version": "security-v1",
    "checked_at_ms": 1_100,
    "summary": {
        "normal": True,
        "events": 0,
        "warning": 0,
        "critical": 0,
        "unknown": 0,
    },
    "events": [],
    "limitations": [],
}


class Clock:
    def __init__(self, value=1_000):
        self.value = value

    def __call__(self):
        return self.value


class LanStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "control.sqlite"
        self.clock = Clock()
        self.store = LanStore(self.path, clock=self.clock)

    def tearDown(self):
        self.temporary.cleanup()

    def enroll(self, *, code=None, remote_ip="192.168.10.20"):
        pairing = code or self.store.create_pairing(remote_ip=remote_ip)["code"]
        return self.store.enroll(
            pairing,
            label="工作室电脑 A",
            agent_version="lan-agent-v1",
            capabilities=["security.check"],
            remote_ip=remote_ip,
        )

    def test_pairing_is_one_time_and_raw_secrets_are_not_stored(self):
        pairing = self.store.create_pairing(remote_ip="192.168.10.20")
        self.assertRegex(pairing["code"], r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        enrolled = self.enroll(code=pairing["code"])
        self.assertTrue(enrolled["device_id"].startswith("pc-"))
        self.assertGreaterEqual(len(enrolled["device_token"]), 32)
        self.assertEqual(
            self.store.authenticate(enrolled["device_token"])["device_id"],
            enrolled["device_id"],
        )
        with self.assertRaises(PairingError):
            self.enroll(code=pairing["code"])

        database = sqlite3.connect(self.path)
        try:
            pairing_text = " ".join(
                str(value)
                for row in database.execute("SELECT * FROM pairing_codes")
                for value in row
            )
            device_text = " ".join(
                str(value)
                for row in database.execute("SELECT * FROM devices")
                for value in row
            )
        finally:
            database.close()
        self.assertNotIn(pairing["code"], pairing_text)
        self.assertNotIn(enrolled["device_token"], device_text)

    def test_expired_pairing_and_repeated_guesses_are_rejected(self):
        pairing = self.store.create_pairing(ttl_ms=1_000, remote_ip="192.168.10.20")
        self.clock.value += 1_001
        with self.assertRaises(PairingError):
            self.enroll(code=pairing["code"])

        valid = self.store.create_pairing(remote_ip="192.168.10.21")["code"]
        for _ in range(10):
            with self.assertRaises(PairingError):
                self.store.enroll(
                    "AAAA-AAAA",
                    label="测试电脑",
                    agent_version="lan-agent-v1",
                    capabilities=["security.check"],
                    remote_ip="192.168.10.21",
                )
        with self.assertRaises(PairingRateLimited):
            self.enroll(code=valid, remote_ip="192.168.10.21")

    def test_heartbeat_command_and_idempotent_result_flow(self):
        enrolled = self.enroll()
        device_id = enrolled["device_id"]
        token = enrolled["device_token"]
        self.clock.value += 1_000
        self.store.heartbeat(
            device_id, agent_version="lan-agent-v1", status="ready",
            remote_ip="192.168.10.20",
        )
        command = self.store.create_command(device_id, "security.check")
        pending = self.store.pending_commands(device_id)
        self.assertEqual([item["command_id"] for item in pending],
                         [command["command_id"]])
        self.assertEqual(self.store.pending_commands(device_id), [])
        first = self.store.complete_command(
            device_id, command["command_id"], REPORT)
        second = self.store.complete_command(
            device_id, command["command_id"], REPORT)
        self.assertTrue(first["accepted"])
        self.assertTrue(second["duplicate"])
        overview = self.store.list_devices()
        self.assertEqual(overview[0]["last_report"]["summary"]["events"], 0)
        self.assertEqual(overview[0]["last_checked_at_ms"], 1_100)
        self.assertNotIn("token", repr(overview).lower())

    def test_offline_expiry_and_revoke_fail_closed(self):
        enrolled = self.enroll()
        device_id = enrolled["device_id"]
        token = enrolled["device_token"]
        self.clock.value += 20_000
        with self.assertRaises(DeviceOffline):
            self.store.create_command(device_id, "security.check")

        self.store.heartbeat(
            device_id, agent_version="lan-agent-v1", status="ready",
            remote_ip="192.168.10.20",
        )
        self.store.create_command(device_id, "security.check", ttl_ms=1_000)
        self.clock.value += 1_001
        self.assertEqual(self.store.pending_commands(device_id), [])
        with self.assertRaises(CommandUnavailable):
            self.store.complete_command(
                device_id, "missing-command", REPORT)

        self.store.revoke_device(device_id)
        self.assertIsNone(self.store.authenticate(token))
        self.assertEqual(self.store.list_devices(), [])

    def test_cancel_command_removes_undelivered_and_expires_delivered_work(self):
        enrolled = self.enroll()
        device_id = enrolled["device_id"]
        self.clock.value += 1_000
        self.store.heartbeat(
            device_id, agent_version="lan-agent-v1", status="ready",
            remote_ip="192.168.10.20",
        )

        queued = self.store.create_command(device_id, "security.check")
        self.assertTrue(
            self.store.cancel_command(device_id, queued["command_id"]))
        self.assertEqual(self.store.pending_commands(device_id), [])
        with self.assertRaises(CommandUnavailable):
            self.store.complete_command(
                device_id, queued["command_id"], REPORT)

        delivered = self.store.create_command(device_id, "security.check")
        self.assertEqual(
            [item["command_id"]
             for item in self.store.pending_commands(device_id)],
            [delivered["command_id"]],
        )
        self.assertTrue(
            self.store.cancel_command(device_id, delivered["command_id"]))
        self.assertEqual(self.store.pending_commands(device_id), [])
        with self.assertRaises(CommandUnavailable):
            self.store.complete_command(
                device_id, delivered["command_id"], REPORT)


if __name__ == "__main__":
    unittest.main()

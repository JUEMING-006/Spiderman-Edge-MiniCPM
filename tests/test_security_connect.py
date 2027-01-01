"""Real TLS and discovery on loopback. No LAN traffic, device, or remote account."""
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import os
from pathlib import Path
from queue import Queue
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from board.edge.security_console import SecurityConsole
from board.edge.security_join import Invitation
from board.edge.security_lan import SecurityLanService
from spiderman.security.lan.connect import discover, join, PinnedTransport, JOIN
from spiderman.security.lan.agent import LanAgent, _load_state, LanHttpError, AgentRevoked


class InvitationTests(unittest.TestCase):
    def test_request_cannot_be_replaced_reused_or_claimed_before_approval(self):
        inv = Invitation()
        inv.begin("first", 30)
        self.assertEqual(inv.poll("a", True), ())
        self.assertIsNone(inv.poll("b", False))
        name = inv.status()[0]
        self.assertFalse(inv.approve("other", name))
        self.assertFalse(inv.approve("first", "other"))
        self.assertTrue(inv.approve("first", name))
        self.assertIsNone(inv.poll("b", True))
        self.assertEqual(inv.poll("a", True), ("first", name))
        self.assertIsNone(inv.poll("a", True))
        inv.begin("second", 0)
        self.assertIsNone(inv.poll("a", False))


@unittest.skipUnless(find_spec("urllib3"), "optional desktop security dependency")
class ConnectTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("openssl"):
            binary = Path(shutil.which("git") or ".").resolve().parent.parent / "usr/bin/openssl.exe"
            if not binary.is_file():
                self.skipTest("OpenSSL CLI unavailable")
            env = patch.dict(os.environ, PATH=str(binary.parent) + os.pathsep + os.environ["PATH"])
            env.start()
            self.addCleanup(env.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "pc.json"
        self.service = SecurityLanService(self.root / "cam", host="127.0.0.1", port=0, secure=True)
        self.cards = Queue()
        self.console = SecurityConsole(self.cards.put, data_dir=self.root,
            wall_clock=self.service.now_ms, service_factory=lambda: self.service)
        self.addCleanup(self.console.close)
        self.generation = 1
        self.console.connect_generation(self.generation)
        self.console.open("om_menu")
        self.take()

    def take(self):
        card = self.cards.get(timeout=5)
        self.assertEqual(card.message_id, "om_menu")
        self.assertTrue(card.patch)
        self.console.mark_delivery(card, self.generation, "accepted", "om_menu")
        return card.view

    def find(self, pin=None):
        return discover(pin, addresses=[("127.0.0.1","127.0.0.1")],
                        port=self.service.port, timeout=.25)

    def test_double_click_approval_and_reconnect(self):
        self.assertFalse(self.service.running)
        # Even when listening, discovery must not invite a new PC before Add.
        self.service.start()
        self.addCleanup(self.service.stop)
        self.assertIsNone(self.find())
        self.console.handle("添加电脑")
        self.take()
        server, pin = self.find()
        self.assertEqual(server, self.service.base_url)
        def consent(label):
            self.assertFalse(self.state.exists())
            self.assertEqual(self.service.store.list_devices(), [])
            self.console.step()
            page = self.take()
            self.assertEqual(label, page.candidate)
            self.console.handle("允许接入")
            self.assertTrue(self.take().approved)
            return True
        self.assertTrue(join(server, pin, self.state, consent))
        state = _load_state(self.state)
        self.assertEqual(state["pin"], pin)
        self.assertEqual(self.find(pin), (server, pin))
        self.assertIsNone(self.find())
        self.console.step()
        self.assertEqual(self.take().rows[0].device_id, state["device_id"])
        self.console.handle("添加电脑")
        self.take()
        second = self.root / "second-pc.json"
        def allow_second(label):
            self.console._next_poll = 0
            self.console.step()
            self.assertEqual(self.take().candidate, label)
            self.console.handle("允许接入")
            self.assertTrue(self.take().approved)
            return True
        self.assertTrue(join(server, pin, second, allow_second))
        self.console._next_poll = 0
        self.console.step()
        self.assertEqual({r.device_id for r in self.take().rows},
                         {state["device_id"], _load_state(second)["device_id"]})
        transport = PinnedTransport(server, pin)
        report = dict(version="security-v1", checked_at_ms=self.service.now_ms(),
                      summary=dict(normal=True, warning=0, critical=0, unknown=0, events=0),
                      events=[], limitations=[])
        agent = LanAgent(self.state, self.root / "baseline.json", runner=lambda *a: report,
                         transport=transport)
        other = LanAgent(second, self.root / "other-baseline.json",
                         runner=lambda *a: dict(report, checked_at_ms=report["checked_at_ms"]-100),
                         transport=PinnedTransport(server, pin))
        with ThreadPoolExecutor(max_workers=2) as pool:
            def concurrent_status():
                results = pool.map(lambda pc: pc.run_once(), (agent, other), timeout=10)
                return [result["status"] for result in results]
            self.assertEqual(concurrent_status(), ["reported", "reported"])
            self.console.handle("立即检查", state["device_id"])
            self.assertEqual(self.take().selected.finding, "pending")
            self.assertEqual(concurrent_status(), ["command_reported", "heartbeat"])
            self.console.disconnect()
            self.generation += 1
            self.console.connect_generation(self.generation)
            self.assertEqual(concurrent_status(), ["heartbeat", "heartbeat"])
        self.console.open("om_menu")
        self.take()
        reports = {d["device_id"]: d["last_checked_at_ms"] for d in self.service.store.list_devices()}
        self.assertEqual(reports[state["device_id"]], report["checked_at_ms"])
        self.assertEqual(reports[_load_state(second)["device_id"]], report["checked_at_ms"]-100)
        self.console.handle("移除电脑", state["device_id"])
        self.take()
        self.console.handle("确认移除", state["device_id"])
        self.assertEqual(self.take().rows[0].device_id, _load_state(second)["device_id"])
        with self.assertRaises(AgentRevoked):
            agent.run_once()
        self.assertEqual(other.run_once()["status"], "heartbeat")
        self.assertFalse(self.state.exists())
        self.service.stop()
        restarted = SecurityLanService(self.root / "cam", host="127.0.0.1", port=0, secure=True)
        self.addCleanup(restarted.stop)
        restarted.start()
        self.assertEqual(restarted.invitation.pin, pin)
        self.assertIsNotNone(restarted.store.authenticate(_load_state(second)["device_token"]))

    def test_wrong_pin_disconnect_and_second_computer(self):
        self.console.handle("添加电脑")
        self.take()
        server, pin = self.find()
        with self.assertRaises(OSError):
            join(server, "0"*64, self.state, lambda _: True)
        self.assertFalse(join(server, pin, self.state, lambda _: False))
        self.assertFalse(self.state.exists())
        payload = dict(version="lan-join-v2", request="a"*64, claim=True)
        for _ in range(2):
            with self.assertRaises(LanHttpError):
                PinnedTransport(server, pin).post(server, JOIN, payload)
            self.console.disconnect()
        self.assertFalse(self.service.store.list_devices())

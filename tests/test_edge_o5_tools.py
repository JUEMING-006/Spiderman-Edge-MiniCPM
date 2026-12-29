"""Offline security and data-minimisation tests for the in-app O5 tool bridge."""
from contextlib import closing
import hashlib
import http.client
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from board.edge.o5_tools import LiveStudioReader, StudioToolBridge


NOW = 1_800_000_000_000


class ToolReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.binding = "private-binding"
        self.source = "private-source"
        self.now = [NOW]
        self.snapshot = {
            "captured_monotonic": 10.0,
            "detected_monotonic": 9.8,
            "online": True,
            "mode": "armed",
            "camera": True,
            "people_available": True,
            "people_count": 2,
            "hazards_available": True,
            "active_hazards": ("fire",),
            "privacy": False,
            "fault": False,
        }
        self.reader = LiveStudioReader(
            self.home,
            self.binding,
            self.source,
            lambda: dict(self.snapshot),
            clock_ms=lambda: self.now[0],
            monotonic=lambda: 10.5,
        )

    def save(self, relative, value):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf8")
        return path

    def incident(self, **changes):
        folder = (
            self.home
            / "incidents"
            / hashlib.sha256(self.binding.encode()).hexdigest()[:32]
            / "INC-12345678"
        )
        data = {
            "version": "incident-v1",
            "id": "INC-12345678",
            "kind": "fire",
            "source": self.source,
            "state": "recovered",
            "first_observed_ms": NOW - 7000,
            "last_seen_ms": NOW - 3000,
        }
        data.update(changes)
        return self.save(folder.relative_to(self.home) / "manifest.json", data)

    def report(self, **changes):
        db = self.home / "security-lan" / "control.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        event = {
            "version": "security-v1",
            "event_id": "SEC-12345678",
            "observed_at_ms": NOW - 5000,
            "source": "network",
            "event_type": "new_listening_port",
            "status": "suspected",
            "severity": "critical",
            "summary": "private-details",
            "evidence": {"port": 54321},
            "limitations": [],
        }
        data = {
            "version": "security-v1",
            "checked_at_ms": NOW - 5000,
            "events": [event],
            "limitations": ["limited-scope"],
            "summary": {
                "normal": False,
                "warning": 1,
                "events": 1,
                "critical": 1,
                "unknown": 0,
            },
        }
        data.update(changes)
        with closing(sqlite3.connect(db)) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS devices("
                "last_checked_at_ms,last_report_json,last_seen_at_ms)"
            )
            con.execute(
                "INSERT INTO devices VALUES(?,?,?)",
                (data["checked_at_ms"], json.dumps(data), NOW - 1000),
            )
            con.commit()
        return db

    def test_brief_combines_real_readers_with_no_raw_report_fields(self):
        self.incident()
        self.report()
        self.snapshot["recent_signals"] = (("smoke", 8.0),)
        answer = self.reader.query("/brief")
        for phrase in ("已设防", "2 人", "疑似火焰", "疑似烟雾", "留证", "历史报告",
                       "高风险1项", "优先", "范围有限", "未知"):
            self.assertIn(phrase, answer)
        for private in (self.binding, self.source, "54321", "private-details", "INC-", "SEC-"):
            self.assertNotIn(private, answer)
        self.assertLessEqual(len(answer), 256)

    def test_brief_keeps_good_results_but_never_invents_missing_evidence(self):
        self.incident(source="wrong-source")
        self.snapshot.update(active_hazards=(), recent_signals=(("cover", 9.0),))
        answer = self.reader.query("/brief")
        self.assertIn("疑似遮挡", answer)
        self.assertIn("留证不可用", answer)
        self.assertIn("电脑报告不可用", answer)
        self.assertNotIn("疑似火焰", answer)
        self.assertNotIn("安全正常", answer)
        self.assertFalse((self.home / "security-lan").exists())

    def test_brief_requires_fresh_live_permission_before_and_after_reads(self):
        self.snapshot["online"] = False
        self.snapshot["mode"] = "offline"
        self.reader._history = lambda **kwargs: self.fail("offline disk read")
        with self.assertRaises((ValueError, PermissionError)):
            self.reader.query("/brief")
        self.snapshot.update(online=True, mode="armed")
        def revoke(**kwargs):
            self.snapshot.update(mode="privacy", privacy=True)
            return "old"
        self.reader._history = revoke
        self.reader._computer = lambda **kwargs: self.fail("read after revoke")
        with self.assertRaises((PermissionError, ValueError)):
            self.reader.query("/brief")

    def test_brief_will_not_repeat_arbitrary_or_expired_signal_text(self):
        self.snapshot.update(active_hazards=(), recent_signals=(("private-details", 9.0),))
        with self.assertRaises(ValueError):
            self.reader.query("/brief")
        self.snapshot["recent_signals"] = (("fire", 1.0),)
        self.reader.monotonic = lambda: 122.0
        self.snapshot.update(captured_monotonic=121.0, detected_monotonic=120.9)
        self.assertNotIn("疑似火焰", self.reader.query("/brief"))

    def test_cross_tool_priorities_and_age_do_not_relabel_history_as_live(self):
        self.snapshot.update(active_hazards=())
        self.report()
        self.assertTrue(self.reader.query("/brief").startswith("请复核电脑历史提醒"))
        self.incident()
        self.assertTrue(self.reader.query("/brief").startswith("优先复核近期烟火留证"))
        self.snapshot["active_hazards"] = ("smoke",)
        self.assertTrue(self.reader.query("/brief").startswith("近两分钟提示：疑似烟雾"))
        self.snapshot["active_hazards"] = ()
        self.now[0] += 86400001
        answer = self.reader.query("/brief")
        self.assertTrue(answer.startswith("建议更新电脑检查"))
        self.assertEqual(2, answer.count("已超过24小时"))
        self.assertIn("未检出烟火候选", answer)
        self.assertNotIn("已排除", answer)

    def test_brief_drops_slow_side_read_and_does_not_queue_another(self):
        now = [10.0]
        self.reader.monotonic = lambda: now[0]
        def slow(**kwargs):
            now[0] += 0.8
            return "must not be retained"
        self.reader._history = slow
        self.reader._computer = lambda **kwargs: self.fail("exhausted budget")
        result = self.reader.query("/brief")
        self.assertIn("已设防", result)
        self.assertIn("烟火留证不可用", result)
        self.assertIn("电脑报告不可用", result)
        self.assertNotIn("retained", result)

    def test_brief_real_bridge_reports_untrusted_database_as_partial(self):
        self.report(checked_at_ms=NOW - 6000)  # events newer than the report
        self.incident()
        bridge = StudioToolBridge(self.reader, owner=lambda *_: True)
        self.addCleanup(bridge.close)
        bridge.start()
        spec = next(t for t in bridge.specs() if t["name"] == "studio_brief")
        with closing(http.client.HTTPConnection(*bridge.address, timeout=3)) as con:
            con.request("POST", "/brief", b"{}", {
                "Content-Type": "application/json", **spec["headers"]})
            response = con.getresponse()
            self.assertEqual(200, response.status)
            result = json.loads(response.read())["answer"]
        self.assertIn("最近烟火留证", result)
        self.assertIn("电脑报告不可用", result)
        self.assertNotIn("高风险", result)
        self.assertLessEqual(len(result), spec["maxResultChars"])

    def test_longest_brief_stays_bounded_and_scoped(self):
        self.snapshot.update(people_count=9999, mode="pending",
                             active_hazards=("fire", "smoke"),
                             recent_signals=(("cover", 8.0),))
        self.incident()
        db = self.report()
        with closing(sqlite3.connect(db)) as con:
            for _ in range(7):
                con.execute("INSERT INTO devices SELECT * FROM devices LIMIT 1")
            con.commit()
        self.now[0] += 86400001
        result = self.reader.query("/brief")
        self.assertIn("多台电脑中最新一份", result)
        self.assertIn("待校准", result)
        self.assertLessEqual(len(result), 256)

    def test_device_never_turns_unknown_or_unarmed_into_safe(self):
        answer = self.reader.query("/device")
        self.assertIn("2 人", answer)
        self.assertIn("疑似火焰候选", answer)
        self.assertIn("仅表示本轮检测结果", answer)

        self.snapshot.update(
            mode="unarmed", camera=False, people_available=False,
            people_count=None, hazards_available=False,
            active_hazards=(), detected_monotonic=None,
        )
        answer = self.reader.query("/device")
        self.assertIn("未在值守", answer)
        self.assertIn("未知", answer)
        self.assertNotIn("无人", answer)

        self.snapshot.update(
            mode="armed", camera=True, people_available=False,
            people_count=None, hazards_available=False,
            detected_monotonic=None,
        )
        answer = self.reader.query("/device")
        self.assertIn("人数未知", answer)
        self.assertIn("烟火情况未知", answer)

    def test_stale_privacy_fault_and_foreign_snapshot_fail_closed(self):
        for change in (
            {"privacy": True},
            {"fault": True},
            {"captured_monotonic": 1.0},
            {"mode": "private-value"},
            {"people_count": 999999},
        ):
            with self.subTest(change=change):
                original = dict(self.snapshot)
                self.snapshot.update(change)
                with self.assertRaises((RuntimeError, PermissionError, ValueError)):
                    self.reader.query("/device")
                self.snapshot = original

    def test_contradictory_or_stale_detection_snapshot_fails_closed(self):
        changes = (
            {"mode": "armed", "online": False},
            {"mode": "offline", "online": True},
            {"mode": "privacy", "privacy": False},
            {"mode": "fault", "fault": False},
            {
                "mode": "armed",
                "camera": False,
                "people_available": True,
                "people_count": 2,
            },
            {"mode": "unarmed", "people_available": True},
            {
                "mode": "unarmed",
                "people_available": False,
                "people_count": None,
                "hazards_available": True,
                "active_hazards": ("fire",),
            },
            {
                "people_available": False,
                "people_count": 2,
            },
            {
                "hazards_available": False,
                "active_hazards": ("fire",),
            },
            {"detected_monotonic": 5.0},
            {"detected_monotonic": None},
            {"detected_monotonic": "bad"},
        )
        for change in changes:
            with self.subTest(change=change):
                original = dict(self.snapshot)
                self.snapshot.update(change)
                with self.assertRaises((PermissionError, ValueError)):
                    self.reader.query("/device")
                self.snapshot = original

    def test_history_is_scoped_to_binding_and_never_returns_ids_or_images(self):
        answer = self.reader.query("/history")
        self.assertIn("暂无记录", answer)

        (self.home / "incidents").mkdir()
        answer = self.reader.query("/history")
        self.assertIn("暂无记录", answer)

        self.incident()
        image = self.home / "incidents" / hashlib.sha256(self.binding.encode()).hexdigest()[:32] / "INC-12345678" / "frame.jpg"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"private-image")
        answer = self.reader.query("/history")
        self.assertIn("疑似火焰", answer)
        self.assertIn("人工核实", answer)
        self.assertNotIn("INC-", answer)
        self.assertNotIn("private-image", answer)

        self.incident(source="foreign-source")
        with self.assertRaises(ValueError):
            self.reader.query("/history")

    def test_computer_reads_live_wal_and_returns_only_counts(self):
        db = self.report()
        with closing(sqlite3.connect(db)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            event = {
                "version": "security-v1",
                "event_id": "SEC-87654321",
                "observed_at_ms": NOW - 1000,
                "source": "network",
                "event_type": "host_resource_high",
                "status": "suspected",
                "severity": "warning",
                "summary": "private-details",
                "evidence": {"metric": "memory_percent", "value": 96.0, "threshold": 90.0},
                "limitations": [],
            }
            report = {
                "version": "security-v1",
                "checked_at_ms": NOW - 1000,
                "events": [event],
                "limitations": ["limited-scope"],
                "summary": {
                    "normal": False,
                    "warning": 1,
                    "events": 1,
                    "critical": 0,
                    "unknown": 0,
                },
            }
            con.execute(
                "INSERT INTO devices VALUES(?,?,?)",
                (report["checked_at_ms"], json.dumps(report), NOW - 500),
            )
            con.commit()
        answer = self.reader.query("/computer")
        self.assertIn("近15秒收到心跳", answer)
        self.assertIn("提醒1项", answer)
        self.assertIn("历史报告", answer)
        self.assertIn("当前状态未知", answer)
        for secret in ("private-details", "54321", "SEC-", "limited-scope"):
            self.assertNotIn(secret, answer)

    def test_computer_rejects_lab_report_and_missing_database(self):
        with self.assertRaises(OSError):
            self.reader.query("/computer")
        db = self.report()
        db.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            self.reader.query("/computer")


class ToolBridgeTests(unittest.TestCase):
    class Reader:
        def __init__(self):
            self.calls = []

        def query(self, path):
            self.calls.append(path)
            return "已核验的最小摘要"

    def setUp(self):
        self.now = [0.0]
        self.reader = self.Reader()
        self.bridge = StudioToolBridge(
            self.reader,
            owner=lambda *_: True,
            clock=lambda: self.now[0],
        )
        self.addCleanup(self.bridge.close)
        self.bridge.start()
        self.specs = self.bridge.specs()

    def send(self, path="/device", data=b"{}", headers=None, method="POST"):
        headers = dict(headers or {})
        with closing(http.client.HTTPConnection(*self.bridge.address, timeout=2)) as con:
            con.request(method, path, data, headers)
            response = con.getresponse()
            response.read()
            return response.status

    def valid_headers(self):
        return {
            "Content-Type": "application/json",
            "X-Studio-Session": self.specs[0]["headers"]["X-Studio-Session"],
        }

    def test_specs_are_read_only_loopback_and_fresh_per_session(self):
        self.assertEqual(4, len(self.specs))
        self.assertEqual("studio_brief", self.specs[-1]["name"])
        self.assertEqual(200, self.send("/brief", headers=self.valid_headers()))
        self.assertEqual(["/brief"], self.reader.calls)
        self.assertEqual("127.0.0.1", self.bridge.address[0])
        self.assertTrue(all(item["foreground"] and not item["background"] for item in self.specs))
        self.assertTrue(all(item["parameters"]["additionalProperties"] is False for item in self.specs))
        other = StudioToolBridge(self.reader, owner=lambda *_: True, clock=lambda: self.now[0])
        self.addCleanup(other.close)
        self.assertNotEqual(self.specs[0]["headers"], other.specs()[0]["headers"])
        self.assertNotEqual(self.bridge.address[1], other.address[1])

    def test_strict_http_contract_and_owner_are_enforced_before_reader(self):
        self.assertEqual(200, self.send(headers=self.valid_headers()))
        before = len(self.reader.calls)
        cases = [
            ("/device?x=1", b"{}", self.valid_headers()),
            ("/unknown", b"{}", self.valid_headers()),
            ("/device", b'{"command":1}', self.valid_headers()),
            ("/device", b"{}", {**self.valid_headers(), "X-Studio-Session": "wrong"}),
            ("/device", b"{}", {**self.valid_headers(), "Content-Type": "text/plain"}),
            ("/device", b"{}", {**self.valid_headers(), "X-Forwarded-For": "127.0.0.1"}),
        ]
        for path, data, headers in cases:
            with self.subTest(path=path, headers=headers):
                self.assertIn(self.send(path, data, headers), (400, 403, 404, 415))
        self.assertEqual(before, len(self.reader.calls))

        rejected = StudioToolBridge(self.reader, owner=lambda *_: False, clock=lambda: self.now[0])
        self.addCleanup(rejected.close)
        rejected.start()
        with closing(http.client.HTTPConnection(*rejected.address, timeout=2)) as con:
            con.request(
                "POST",
                "/device",
                b"{}",
                {
                    "Content-Type": "application/json",
                    "X-Studio-Session": rejected.specs()[0]["headers"]["X-Studio-Session"],
                },
            )
            self.assertEqual(403, con.getresponse().status)
        self.assertEqual(before, len(self.reader.calls))

    def test_only_an_empty_json_object_is_accepted(self):
        before = len(self.reader.calls)
        for data in (
                b"[]", b"[{}]", b'{"command":1}', b'{"x":1,"x":2}',
                b"null", b'"value"', b"1"):
            with self.subTest(data=data):
                self.assertEqual(400, self.send(data=data, headers=self.valid_headers()))
        self.assertEqual(before, len(self.reader.calls))
        self.assertEqual(200, self.send(data=b" { } ", headers=self.valid_headers()))
        self.assertEqual(before + 1, len(self.reader.calls))

    def test_call_budget_expiry_and_close_clear_token(self):
        for _ in range(12):
            self.assertEqual(200, self.send(headers=self.valid_headers()))
            self.now[0] += 4
        self.assertEqual(403, self.send(headers=self.valid_headers()))
        self.bridge.close()
        self.assertNotIn("X-Studio-Session", self.bridge.specs()[0]["headers"])
        self.assertNotIn("已核验", str(self.bridge.audit()))

    def test_revoke_between_answer_and_write_turns_success_into_denial(self):
        self.bridge.handle = lambda _request: (
            200, {"answer": "private-answer"}, True
        )
        self.bridge.revoke()
        writes = []

        status = self.bridge.respond(
            SimpleNamespace(path="/device"),
            lambda code, payload: writes.append((code, payload)) or True,
        )

        self.assertEqual(403, status)
        self.assertEqual([(403, {})], writes)
        self.assertNotIn("private-answer", str(self.bridge.audit()))

    def test_revoke_waits_for_an_accepted_response_to_finish(self):
        self.bridge.handle = lambda _request: (
            200, {"answer": "accepted-answer"}, True
        )
        entered = threading.Event()
        release = threading.Event()
        writes = []

        def writer(status, payload):
            entered.set()
            self.assertTrue(release.wait(2))
            writes.append((status, payload))
            return True

        response = {}
        response_thread = threading.Thread(
            target=lambda: response.setdefault(
                "status",
                self.bridge.respond(SimpleNamespace(path="/device"), writer),
            )
        )
        response_thread.start()
        self.assertTrue(entered.wait(2))

        revoked = threading.Event()
        revoke_thread = threading.Thread(
            target=lambda: (self.bridge.revoke(), revoked.set())
        )
        revoke_thread.start()
        self.assertFalse(revoked.wait(0.15))
        release.set()
        response_thread.join(2)
        revoke_thread.join(2)

        self.assertFalse(response_thread.is_alive())
        self.assertFalse(revoke_thread.is_alive())
        self.assertTrue(revoked.is_set())
        self.assertEqual(200, response["status"])
        self.assertEqual([(200, {"answer": "accepted-answer"})], writes)

    def test_revoke_does_not_wait_for_a_slow_read_before_denying(self):
        class BlockingReader:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()

            def query(self, _path):
                self.entered.set()
                self.release.wait(2)
                return "must-not-leak"

        reader = BlockingReader()
        bridge = StudioToolBridge(
            reader, owner=lambda *_: True, clock=lambda: self.now[0]
        )
        self.addCleanup(bridge.close)
        bridge.start()
        spec = bridge.specs()[0]
        result = {}

        def request():
            with closing(http.client.HTTPConnection(*bridge.address, timeout=2)) as con:
                con.request(
                    "POST", "/device", b"{}",
                    {
                        "Content-Type": "application/json",
                        "X-Studio-Session": spec["headers"]["X-Studio-Session"],
                    },
                )
                response = con.getresponse()
                result["body"] = response.read()
                result["status"] = response.status

        thread = threading.Thread(target=request)
        thread.start()
        self.assertTrue(reader.entered.wait(2))
        started = time.monotonic()
        bridge.revoke()
        self.assertLess(time.monotonic() - started, 0.5)
        reader.release.set()
        thread.join(2)

        self.assertEqual(403, result["status"])
        self.assertNotIn(b"must-not-leak", result["body"])

    def test_revoke_invalidates_immediately_and_late_queries_cannot_return(self):
        self.assertEqual(200, self.send(headers=self.valid_headers()))
        self.bridge.revoke()
        self.assertEqual(403, self.send(headers=self.valid_headers()))
        self.assertNotIn("X-Studio-Session", self.bridge.specs()[0]["headers"])
        self.bridge.close()


if __name__ == "__main__":
    unittest.main()

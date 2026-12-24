"""Synthetic Feishu replay. No platform, camera, network or model required."""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from spiderman.app.workflow import SqliteWorkflowStore, Workflow
from spiderman.decision.rules import CheckConfig
from spiderman.device_adapter.pineacam import Frame
from spiderman.notifications.feishu import COMMANDS, Event, FeishuReplay, Scope
from spiderman.protocol import message


class FeishuReplayTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(root) / "cases.sqlite"
        store = self.enterContext(SqliteWorkflowStore(self.path))
        self.now = 1000
        self.flow = Workflow(store, clock=lambda: self.now)
        self.config = CheckConfig("studio", "lighting", "r1", "fixture-camera", "absent", max_age_ms=500)
        self.flow.create("case-1", self.config)
        self.scope = Scope("operator", "private-chat", "p2p", "studio", "case-1")
        self.other = replace(self.scope, actor="other", chat_id="other-chat")
        self.group = replace(self.scope, chat_type="group", chat_id="group-chat")
        self.viewer = replace(self.scope, actor="viewer", chat_id="viewer-chat")
        self.grants = {self.scope: COMMANDS, self.other: COMMANDS, self.group: COMMANDS,
                       self.viewer: {"状态"}}
        self.finding = "present"
        self.photo = Mock(side_effect=self.frame)
        self.inspect = Mock(side_effect=self.observation)
        self.bot = self.replay()

    def replay(self, flow=None):
        return FeishuReplay(flow or self.flow, grants=self.grants, photo=self.photo,
                            inspect=self.inspect, max_event_age_ms=200)

    def reopen(self, *, readonly=False):
        store = self.enterContext(SqliteWorkflowStore(self.path, readonly=readonly))
        return self.replay(Workflow(store, clock=lambda: self.now))

    def frame(self, scene_id, task_id):
        self.assertEqual(scene_id, "studio")
        return Frame(task_id, self.config.source, "fixture-photo", self.now, b"fixture")

    def observation(self, case_id, task_id):
        self.assertEqual(case_id, "case-1")
        obs = message("observation", task_id=task_id, source=self.config.source,
                      observed_at_ms=self.now, finding=self.finding,
                      intent="report_marker", detail="合成观察")
        return obs, "fixture-" + task_id

    def event(self, command, *, scope=None, key=None):
        return Event(key or command, scope or self.scope, command, self.now)

    def send(self, command, **kwargs):
        return self.bot.dispatch(self.event(command, **kwargs))

    def test_six_commands_use_existing_workflow_and_new_tasks(self):
        before = self.flow.get("case-1")
        self.assertEqual(self.send("拍照"), {"evidence_id": "fixture-photo", "observed_at_ms": 1000})
        self.inspect.assert_not_called()
        self.assertEqual(self.flow.get("case-1"), before)
        self.assertEqual(self.send("检查")["state"], "awaiting_confirmation")
        before = self.flow.get("case-1")
        self.assertEqual(self.send("状态", scope=self.viewer), {
            "case_id": "case-1", "state": "awaiting_confirmation",
            "observed_at_ms": 1000, "evidence_fresh": True,
        })
        self.assertEqual(self.flow.get("case-1"), before)
        self.assertEqual(self.send("接手")["state"], "handling")
        self.now += 10
        self.assertEqual(self.send("处理完成")["state"], "awaiting_verification")
        self.now += 10
        self.finding = "absent"
        self.assertEqual(self.send("复查")["state"], "resolved")
        case = self.flow.get("case-1")
        self.assertEqual(len({e["observation"]["task_id"] for e in case["evidence"]}), 2)
        self.assertEqual([e["actor"] for e in case["history"] if "actor" in e], ["operator"] * 2)
        self.photo.assert_called_once()
        self.assertEqual(self.inspect.call_count, 2)

    def test_scope_command_and_private_photo_are_checked_before_capture(self):
        for scope in (replace(self.scope, actor="unknown"), replace(self.scope, case_id="case-2"),
                      replace(self.scope, chat_id="unrelated"), replace(self.scope, scene_id="elsewhere"),
                      self.viewer, self.group):
            with self.subTest(scope=scope), self.assertRaises(PermissionError):
                self.send("拍照", scope=scope)
        with self.assertRaises(PermissionError):
            self.send("关闭电源")
        self.photo.assert_not_called()
        self.inspect.assert_not_called()

    def test_misconfigured_grant_cannot_switch_scenes(self):
        wrong = replace(self.scope, scene_id="elsewhere")
        self.grants[wrong] = COMMANDS
        with self.assertRaises(PermissionError):
            self.replay().dispatch(self.event("检查", scope=wrong))
        self.inspect.assert_not_called()

    def test_event_expiry_and_future_time(self):
        initial = self.event("检查")
        for at in (800, 1001, True):
            with self.subTest(at=at), self.assertRaises(ValueError):
                self.bot.dispatch(replace(initial, created_at_ms=at))
        self.inspect.assert_not_called()

    def test_duplicate_callback_does_not_repeat_or_return_old_photo(self):
        for command in ("拍照", "检查", "接手"):
            self.send(command)
            self.assertIsNone(self.send(command))
        with self.assertRaises(ValueError):
            self.send("状态", key="检查")
        self.photo.assert_called_once()
        self.inspect.assert_called_once()

    def test_no_retry_after_unknown_capture_outcome(self):
        self.photo.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.send("拍照")
        self.assertIsNone(self.send("拍照"))
        self.assertIsNone(self.reopen().dispatch(self.event("拍照")))
        self.photo.assert_called_once()

    def test_duplicate_after_restart_or_state_change_does_not_reapply(self):
        event = self.event("检查")
        self.bot.dispatch(event)
        self.now += 10
        self.send("接手")
        bot = self.reopen()
        self.assertIsNone(bot.dispatch(event))
        self.assertIsNone(bot.dispatch(self.event("接手")))
        self.assertEqual(bot.dispatch(self.event("状态"))["state"], "handling")
        for conflict in (replace(event, scope=self.other), replace(event, command="拍照"),
                         replace(event, command="状态"), replace(event, created_at_ms=self.now)):
            with self.subTest(event=conflict), self.assertRaisesRegex(ValueError, "conflicting"):
                bot.dispatch(conflict)
        self.inspect.assert_called_once()
        self.photo.assert_not_called()

    def test_claim_committed_before_callback_and_contains_only_digests(self):
        event = self.event("拍照", key="fixture-private-event")
        other = self.reopen()

        def capture(scene, task):
            self.assertIsNone(other.dispatch(event))
            return self.frame(scene, task)

        self.photo.side_effect = capture
        self.bot.dispatch(event)
        self.photo.assert_called_once()
        row, = self.flow.store.db.connection.execute("SELECT * FROM feishu_claims")
        self.assertEqual(len(row), 2)
        self.assertTrue(all(isinstance(value, bytes) and len(value) == 32 for value in row))

    def test_crash_during_capture_is_not_retried_by_next_process(self):
        # A hard exit in a disposable child skips all normal cleanup.
        script = """
import os, sys
from spiderman.app.workflow import SqliteWorkflowStore, Workflow
from spiderman.notifications.feishu import Event, FeishuReplay, Scope
scope = Scope("operator", "private-chat", "p2p", "studio", "case-1")
flow = Workflow(SqliteWorkflowStore(sys.argv[1]), clock=lambda: 1000)
bot = FeishuReplay(flow, grants={scope: {"拍照"}}, max_event_age_ms=200,
                   photo=lambda *_: os._exit(19), inspect=None)
bot.dispatch(Event("crash", scope, "拍照", 1000))
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.path)], capture_output=True,
                                timeout=30)
        self.assertEqual(result.returncode, 19, result.stderr)
        self.assertIsNone(self.send("拍照", key="crash"))
        self.photo.assert_not_called()
        self.assertEqual(self.send("状态")["state"], "awaiting_observation")
        self.send("拍照", key="new-request")
        self.photo.assert_called_once()

    def test_status_on_read_only_database_does_not_create_claims(self):
        event = self.event("状态")
        reader = self.reopen(readonly=True)
        self.assertEqual(reader.dispatch(event)["state"], "awaiting_observation")
        self.assertIsNone(reader.dispatch(event))
        db = self.flow.store.db.connection
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='feishu_claims'").fetchone())
        self.send("检查")
        self.assertEqual(reader.dispatch(self.event("状态", key="second"))["state"], "awaiting_confirmation")
        self.assertEqual(db.execute("SELECT count(*) FROM feishu_claims").fetchone(), (1,))
        self.photo.assert_not_called()
        self.inspect.assert_called_once()

    def test_wrong_or_cached_photo_is_never_returned(self):
        for key, value in (("task_id", "other"), ("source_id", "other"),
                           ("observed_at_ms", 999), ("observed_at_ms", 1001), ("jpeg", b"")):
            self.photo.side_effect = lambda *args: replace(self.frame(*args), **{key: value})
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.send("拍照", key=repr((key, value)))

    def test_expired_status_reads_old_record_without_recollecting(self):
        self.send("检查")
        self.now += self.config.max_age_ms
        self.assertFalse(self.send("状态")["evidence_fresh"])
        with self.assertRaises(ValueError):
            self.send("接手")
        self.photo.assert_not_called()
        self.inspect.assert_called_once()

    def test_late_command_cannot_target_a_newer_case_state(self):
        self.send("检查")
        early_completion = self.event("处理完成")
        self.now += 10
        self.send("接手")
        with self.assertRaises(ValueError):
            self.bot.dispatch(early_completion)
        self.assertEqual(self.send("状态")["state"], "handling")

    def test_inspection_cannot_skip_active_confirmation_but_may_refresh_expired_evidence(self):
        self.send("检查")
        with self.assertRaises(ValueError):
            self.send("检查", key="skip")
        self.inspect.assert_called_once()
        self.now += self.config.max_age_ms
        self.assertTrue(self.send("检查", key="refresh")["evidence_fresh"])
        self.assertEqual(self.send("接手")["state"], "handling")

    def test_verification_requires_completion_by_assigned_actor(self):
        self.send("检查")
        self.send("接手")
        with self.assertRaises(PermissionError):
            self.send("处理完成", scope=self.other, key="other")
        with self.assertRaises(ValueError):
            self.send("复查")
        self.send("处理完成")
        with self.assertRaises(ValueError):
            self.send("检查", key="check-again")
        self.inspect.assert_called_once()
        self.now += 10
        self.finding = "uncertain"
        self.assertEqual(self.send("复查", key="obscured")["state"], "awaiting_verification")

    def test_wrong_task_or_cached_observation_cannot_resolve(self):
        self.finding = "absent"
        for key, value in (("task_id", "other"), ("source", "other"),
                           ("observed_at_ms", 999), ("observed_at_ms", 1001)):
            def inspect(*args):
                obs, evidence = self.observation(*args)
                return {**obs, key: value}, evidence
            self.inspect.side_effect = inspect
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.send("检查", key=f"{key}-{value}")
        self.assertEqual(self.flow.get("case-1")["state"], "awaiting_observation")

    def test_still_lit_after_handling_requires_another_handling_cycle(self):
        self.send("检查")
        self.send("接手")
        self.send("处理完成")
        self.now += 10
        self.assertEqual(self.send("复查")["state"], "awaiting_confirmation")
        with self.assertRaises(ValueError):
            self.send("复查", key="skip-handling")
        self.send("接手", key="again")
        self.send("处理完成", key="done-again")
        self.now += 10
        self.finding = "absent"
        self.assertEqual(self.send("复查", key="verify-again")["state"], "resolved")

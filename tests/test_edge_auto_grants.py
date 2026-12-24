"""Offline tests for persistent local automatic-watch grants."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import json
import os
import unittest

from board.edge.auto_grants import AutoGrants, VERSION, default_policy
from board.edge.auto_policy import AutoPolicy
from board.edge.permissions import Access
from board.edge.service import Monitor
from tests.test_edge_remote import CONFIG


class AutoGrantStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_first_run_closes_automatic_outgoing_and_keeps_only_local_voice(self):
        store = AutoGrants(self.home, CONFIG)
        self.assertEqual(store.policy, default_policy())
        self.assertFalse(store.policy.capture or store.policy.feishu or store.policy.map)
        self.assertFalse(store.policy.recapture or store.policy.recapture_map
                         or store.policy.safe_recapture)
        self.assertFalse(store.policy.record or store.policy.retain_images)
        self.assertTrue(store.policy.voice)
        self.assertEqual(store.error, "")

    def test_legacy_edge_auto_1_settings_preserved_without_new_image_grants(self):
        store = AutoGrants(self.home, CONFIG)
        legacy = {"capture": True, "feishu": True, "map": False, "recapture": False,
                  "recapture_map": False, "safe_recapture": False, "voice": False,
                  "feishu_paused": False, "map_paused": False,
                  "recapture_paused": False, "voice_paused": False}
        store.path.write_text(json.dumps(dict(version="edge-auto-1",
                                              binding=store.binding, **legacy)), "utf-8")
        store.path.chmod(0o600)
        loaded = AutoGrants(self.home, CONFIG)
        self.assertEqual(loaded.error, "")
        self.assertTrue(loaded.policy.capture and loaded.policy.feishu)
        self.assertFalse(loaded.policy.record or loaded.policy.retain_images)
        self.assertTrue(loaded.save(loaded.policy))
        written = json.loads(store.path.read_text("utf-8"))
        self.assertEqual(written["version"], VERSION)
        self.assertFalse(written["record"] or written["retain_images"])

    def test_explicit_local_save_round_trips_and_retains_pauses(self):
        store = AutoGrants(self.home, CONFIG)
        chosen = AutoPolicy(capture=True, feishu=True, map=True, recapture=True,
                            recapture_map=True, safe_recapture=False, voice=False)
        self.assertTrue(store.save(chosen))
        self.assertLess(len(store.path.read_bytes()), 2048)
        if os.name == "posix":
            self.assertEqual(store.path.stat().st_mode & 0o077, 0)
        again = AutoGrants(self.home, CONFIG)
        self.assertEqual(again.policy, chosen)
        paused = chosen.remote_outgoing(True)
        self.assertTrue(again.save(paused))
        third = AutoGrants(self.home, CONFIG)
        self.assertTrue(third.policy.feishu_paused)
        self.assertTrue(third.policy.map_paused)
        self.assertTrue(third.policy.recapture_paused)

    def test_foreign_binding_or_corrupt_file_falls_back_closed(self):
        store = AutoGrants(self.home, CONFIG)
        store.save(AutoPolicy.standard())
        data = json.loads(store.path.read_text("utf-8"))
        data["binding"] = "0" * 64
        store.path.write_text(json.dumps(data), encoding="utf-8")
        bad = AutoGrants(self.home, CONFIG)
        self.assertEqual(bad.policy, AutoPolicy())
        self.assertTrue(bad.error)
        store.path.write_text('{"version":"x","version":"y"}', encoding="utf-8")
        dup = AutoGrants(self.home, CONFIG)
        self.assertEqual(dup.policy, AutoPolicy())
        self.assertTrue(dup.error)

    def test_save_failure_keeps_session_policy_but_keeps_previous_file(self):
        store = AutoGrants(self.home, CONFIG)
        first = AutoPolicy(capture=True, map=True)
        store.save(first)
        second = AutoPolicy(capture=True, feishu=True)
        with patch("board.edge.auto_grants.os.replace", side_effect=OSError("disk full")):
            self.assertFalse(store.save(second))
        self.assertEqual(store.policy, second)
        self.assertIn("保存失败", store.error)
        self.assertEqual(AutoGrants(self.home, CONFIG).policy, first)


class PersistentMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.store = AutoGrants(self.home, CONFIG)
        self.access = Access(self.home, CONFIG)
        self.m = Monitor("cam1", None, Mock(), lambda _: None, access=self.access,
                         auto_grants=self.store)
        self.addCleanup(self.m.close)

    def test_monitor_starts_with_saved_default_and_keeps_it_after_close_and_restart(self):
        self.assertEqual(self.m.auto_policy, default_policy())
        chosen = AutoPolicy.standard().local(voice=True).remote_voice(True)
        self.m.save_auto_policy(chosen)
        self.m.close()
        self.assertEqual(self.m.auto_policy, chosen)
        restarted = Monitor("cam1", None, Mock(), lambda _: None,
                            auto_grants=AutoGrants(self.home, CONFIG))
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.auto_policy, chosen)
        self.assertTrue(restarted.auto_policy.voice_paused)

    def test_privacy_does_not_erase_grants_and_phone_pause_persists(self):
        chosen = AutoPolicy.standard()
        self.m.save_auto_policy(chosen)
        self.m.local_privacy()
        self.assertTrue(self.m.private)
        self.assertTrue(self.m.auto_grants.policy.capture)
        self.m.local_privacy()
        self.assertFalse(self.m.private)
        self.m.command("暂停自动外发", 1000)
        self.assertTrue(self.m.auto_policy.feishu_paused)
        self.assertTrue(self.m.auto_policy.map_paused)
        restarted = AutoGrants(self.home, CONFIG)
        self.assertTrue(restarted.policy.feishu_paused)
        self.assertTrue(restarted.policy.map_paused)
        self.assertTrue(restarted.policy.capture)

    def test_persistent_store_keeps_grants_after_camera_recovery_failure(self):
        chosen = AutoPolicy.standard()
        self.m.save_auto_policy(chosen)
        self.m._auto_recovery_failed(None)
        self.assertEqual(self.m.auto_policy, chosen)
        self.assertEqual(AutoGrants(self.home, CONFIG).policy, chosen)


if __name__ == "__main__":
    unittest.main()

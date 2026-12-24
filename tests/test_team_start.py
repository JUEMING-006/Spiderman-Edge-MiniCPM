"""Synthetic logins, isolated locks and no real Credential Manager access."""
from contextlib import redirect_stdout
import gc
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from spiderman.app import desktop_start as desktop, feishu_start as app
from spiderman.notifications.team_credentials import TeamLogin, TeamVault, VaultError


class TeamStartTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(app, "LOCAL", self.folder))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.folder)))
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.login = TeamLogin("cli_fixture", "synthetic-token")
        self.vault = self.enterContext(patch.object(TeamVault, "local"))
        self.child = self.enterContext(patch("subprocess.Popen"))

    def tearDown(self):
        self.assertNotIn(self.login.secret, self.log.getvalue())
        self.assertNotIn(self.login.app_id, self.log.getvalue())

    def test_workspace_scoped_update_read_and_clear(self):
        api = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)
        vault = TeamVault(self.folder, api)
        self.assertNotEqual(vault.target, TeamVault(self.folder / "other", api).target)
        self.assertNotIn(self.login.secret, repr(self.login))
        missing = OSError()
        missing.winerror = 1168
        api.CredRead.side_effect = missing
        self.assertIsNone(vault.read())
        api.CredRead.side_effect = None
        for login in (self.login, TeamLogin("cli_fixture", "updated")):
            vault.save(login)
            data, = api.CredWrite.call_args.args
            self.assertEqual((data["TargetName"], data["Persist"]), (vault.target, 2))
            api.CredRead.return_value = dict(data, CredentialBlob=data["CredentialBlob"].encode("utf-16-le"))
            self.assertEqual(TeamVault(self.folder, api).read(), login)
        vault.clear()
        api.CredDelete.assert_called_once_with(vault.target, 1)
        api.CredDelete.side_effect = missing
        vault.clear()

    def test_native_failures_redacted(self):
        api = Mock()
        vault = TeamVault(self.folder, api)
        for method, action in ((api.CredRead, vault.read), (api.CredWrite, lambda: vault.save(self.login)),
                               (api.CredDelete, vault.clear)):
            method.side_effect = OSError(self.login.secret)
            with self.assertRaises(VaultError) as error:
                action()
            self.assertNotIn(self.login.secret, str(error.exception))
        api.CredRead.side_effect = None
        api.CredRead.return_value = dict(UserName="invalid", CredentialBlob=b"x")
        with self.assertRaises(VaultError):
            vault.read()

    def test_no_opt_in_never_writes_and_status_only_never_opens_camera(self):
        status = app.LaunchStatus("")
        status(False, "")
        status(True, "")
        self.vault.assert_not_called()
        self.child.assert_not_called()

    def test_connect_once_does_not_pass_any_login_to_window(self):
        for mode in ("live", "replay"):
            with self.subTest(mode=mode), patch.dict(os.environ, FEISHU_APP_SECRET=self.login.secret,
                                                     MODELBEST_API_KEY="test", SPIDERMAN_HEARTBEAT_KEY="synthetic"):
                self.vault.reset_mock()
                self.child.reset_mock()
                status = app.LaunchStatus(mode, self.login)
                status(False, "等待画面")
                self.child.assert_not_called()
                self.vault.assert_not_called()
                status(True, "等待画面")
                status(True, "待设防")
                status(True, "已设防")
                status(False, "已设防")
                status(True, "已设防")
                self.vault.return_value.save.assert_called_once_with(self.login)
                self.child.assert_called_once()
                args, = self.child.call_args.args
                self.assertEqual("--replay" in args, mode == "replay")
                self.assertNotIn(self.login.secret, str(args))
                self.assertFalse(any(k.upper().startswith(("FEISHU_", "MODELBEST_", "SPIDERMAN_"))
                                     for k in self.child.call_args.kwargs["env"]))
                for label in ("启动中", "已连接", "待设防", "已设防", "重连中"):
                    self.assertIn(label, self.log.getvalue())

    def test_save_failure_is_nonfatal_and_existing_preview_is_reused(self):
        self.vault.return_value.save.side_effect = VaultError(self.login.secret)
        app.LaunchStatus("live", self.login)(True, "待设防")
        self.assertIn("未能保存", self.log.getvalue())
        self.child.assert_not_called()

    def test_duplicate_guards_release_on_exit(self):
        with desktop.single_instance(self.folder / "team" / "launcher.lock"), patch.object(app, "dialog") as dialog:
            self.assertEqual(app.main(team=True), 1)
            dialog.assert_not_called()
        with desktop.receiver_lock("cli_test"), desktop.receiver_lock("cli_other"):
            with self.assertRaises(desktop.AlreadyRunning), desktop.receiver_lock("cli_test"):
                self.fail("duplicate receiver")
        with desktop.receiver_lock("cli_test"), desktop.watch_lock(self.folder, False):
            self.assertFalse(desktop.open_watch(self.folder, False))
            self.child.assert_not_called()
            self.assertTrue(desktop.open_watch(self.folder, True))
        self.assertTrue(desktop.open_watch(self.folder, False))

    def test_team_dialog_manual_reuse_update_clear_and_read_failure(self):
        # Tk variables held in mock callback cycles must be released on the
        # creating thread before a later replay test starts its decoder.
        self.addCleanup(gc.collect)
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("no tkinter")

        def descendants(parent):
            for widget in parent.winfo_children():
                yield widget
                yield from descendants(widget)

        for case in ("new", "remember", "reuse", "manual", "update", "clear", "unreadable", "unsupported"):
            with self.subTest(case=case):
                try:
                    root = tk.Tk()
                except tk.TclError:
                    self.skipTest("no display")
                root.withdraw()
                vault = Mock()
                vault.read.return_value = None if case in ("new", "remember") else self.login
                if case == "unreadable":
                    vault.read.side_effect = VaultError()
                self.vault.return_value = None if case == "unsupported" else vault

                def interact():
                    widgets = list(descendants(root))

                    def click(label):
                        next(w for w in widgets if "text" in w.keys() and w.cget("text").startswith(label)).invoke()

                    entry, secret, key = [w for w in widgets if w.winfo_class() == "TEntry"]
                    self.assertEqual((entry.get(), secret.get(), key.get()), ("", "", ""))
                    if case in ("manual", "remember"):
                        click("记住凭据")
                    elif case == "update":
                        click("更新")
                    elif case == "clear":
                        click("清除")
                        vault.clear.assert_called_once()
                    if case != "reuse":
                        entry.insert(0, "cli_manual")
                        secret.insert(0, "manual-token")
                    click("模拟回放")
                    [w for w in widgets if w.winfo_class() == "TButton"][-1].invoke()

                # Drive Tk synchronously so failures propagate instead of opening a real dialog.
                with patch("tkinter.Tk", return_value=root), patch.object(root, "mainloop", interact), \
                        patch("tkinter.messagebox.askyesno", return_value=True), patch.object(app, "watch_ready", return_value=True):
                    options = app.dialog("fixture", True, False, team=True)
                self.assertEqual(options["remember"], case in ("remember", "update"))
                self.assertEqual(options["app_id"], self.login.app_id if case == "reuse" else "cli_manual")
                self.assertEqual(options["watch"], "replay")
                self.assertFalse(any(options[k] for k in ("map_key", "new", "photo", "photos", "cards", "voice")))
                vault.save.assert_not_called()

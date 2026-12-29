"""Offline tests for the minimal parent-death supervisor."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from board.edge import o5_watchdog


WATCHDOG = Path(o5_watchdog.__file__)


class WatchdogParsingTests(unittest.TestCase):
    def test_native_harness_requires_exact_session_scope(self):
        from board.edge import o5_session
        runtime = Path("/tmp/.o5-voice-0123456789abcdef")
        args = o5_session._watchdog_command("o5-harness-rs", runtime, WATCHDOG)
        unit = "spiderman-o5-0123456789abcdef.scope"
        self.assertEqual(args[:5], ["/usr/bin/systemd-run", "--scope", "--quiet",
                                   "--unit=" + unit, "--"])
        self.assertEqual(args[5:], [sys.executable, "-I", "-S", str(WATCHDOG)])
        good = "0::/system.slice/" + unit
        for content in ("", "0::/system.slice/launcher.service", good + ".other",
                        "0::/system.slice/spiderman-o5-0000000000000000.scope",
                        good + "\n1:name=systemd:/system.slice/launcher.service"):
            with self.subTest(content=content):
                self.assertFalse(o5_watchdog._in_voice_scope(runtime, content))
        self.assertTrue(o5_watchdog._in_voice_scope(runtime, good + "\n"))
        self.assertEqual(o5_session._watchdog_command("fake", runtime, WATCHDOG),
                         args[5:])

    def test_launcher_or_unreadable_membership_never_spawns_harness(self):
        payload = json.dumps(dict(version="o5-watchdog-v1", cwd="/tmp",
            runtime_dir="/tmp/.o5-voice-0123456789abcdef",
            command=["/tmp/o5-harness-rs", "--headless"])).encode()
        for value in ("0::/system.slice/launcher.service", OSError("unavailable")):
            with mock.patch.object(o5_watchdog.signal, "signal"), \
                    mock.patch.object(o5_watchdog, "_enable_subreaper", return_value=True), \
                    mock.patch.object(o5_watchdog, "_read_line", return_value=payload), \
                    mock.patch.object(Path, "read_text", side_effect=[value]), \
                    mock.patch.object(o5_watchdog.subprocess, "Popen") as popen:
                self.assertEqual(0, o5_watchdog.main())
                popen.assert_not_called()

    def test_request_is_bounded_and_has_no_shell_fields(self):
        runtime_dir = str(
            Path(tempfile.gettempdir()) / ".o5-voice-0123456789abcdef"
        )
        valid = json.dumps({
            "version": "o5-watchdog-v1",
            "command": ["/bin/true", "--audio"],
            "cwd": "/tmp",
            "runtime_dir": runtime_dir,
        }).encode()
        self.assertEqual(
            (
                ["/bin/true", "--audio"],
                "/tmp",
                runtime_dir,
            ),
            o5_watchdog._parse_request(valid),
        )
        for invalid in (
            b"",
            b"{}",
            json.dumps({
                "version": "o5-watchdog-v1",
                "command": [],
                "cwd": "/tmp",
                "runtime_dir": runtime_dir,
            }).encode(),
            json.dumps({
                "version": "o5-watchdog-v1",
                "command": ["/bin/true"],
                "cwd": "/tmp",
                "runtime_dir": runtime_dir,
                "shell": True,
            }).encode(),
            json.dumps({
                "version": "o5-watchdog-v1",
                "command": ["/bin/true"],
                "cwd": "/tmp",
                "runtime_dir": "relative",
            }).encode(),
        ):
            with self.assertRaises(ValueError):
                o5_watchdog._parse_request(invalid)

    def test_group_scan_ignores_zombies(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            for pid, state in ((10, "S"), (11, "Z"), (12, "S")):
                path = proc / str(pid)
                path.mkdir()
                fields = ["S", "1", str(10 if pid != 12 else 99)] + ["0"] * 18
                fields[0] = state
                (path / "stat").write_text(
                    f"{pid} (test) " + " ".join(fields) + "\n",
                    encoding="ascii",
                )
            self.assertEqual(
                {10},
                o5_watchdog.group_members(10, proc=proc),
            )

    def test_cleanup_failure_preserves_identity_and_returns_nonzero(self):
        class Child:
            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder)
            marker = runtime_dir / "process.json"
            marker.write_text("{}", encoding="ascii")
            with mock.patch.object(
                o5_watchdog, "terminate_group", return_value=False
            ), mock.patch.object(o5_watchdog, "_reap_adopted"):
                self.assertEqual(
                    1,
                    o5_watchdog._finish_cleanup(Child(), runtime_dir),
                )
            self.assertTrue(marker.exists())

    def test_successful_cleanup_removes_identity_marker(self):
        class Child:
            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder)
            marker = runtime_dir / "process.json"
            marker.write_text("{}", encoding="ascii")
            info = marker.stat()
            with mock.patch.object(
                o5_watchdog, "terminate_group", return_value=True
            ), mock.patch.object(o5_watchdog, "_reap_adopted"):
                self.assertEqual(
                    0,
                    o5_watchdog._finish_cleanup(
                        Child(), runtime_dir, (info.st_dev, info.st_ino)
                    ),
                )
            self.assertFalse(marker.exists())

    def test_cleanup_preserves_a_replaced_marker(self):
        class Child:
            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder)
            marker = runtime_dir / "process.json"
            marker.write_text("original", encoding="ascii")
            info = marker.stat()
            # Keep the old inode allocated so POSIX cannot immediately reuse it.
            marker.rename(runtime_dir / "previous.json")
            marker.write_text("replacement", encoding="ascii")
            with mock.patch.object(
                o5_watchdog, "terminate_group", return_value=True
            ), mock.patch.object(o5_watchdog, "_reap_adopted"):
                self.assertEqual(
                    1,
                    o5_watchdog._finish_cleanup(
                        Child(), runtime_dir, (info.st_dev, info.st_ino)
                    ),
                )
            self.assertEqual(
                "replacement", marker.read_text(encoding="ascii")
            )

    def test_subreaper_setup_failure_aborts_before_spawn(self):
        with mock.patch.object(
            o5_watchdog, "_enable_subreaper", return_value=False
        ), mock.patch.object(o5_watchdog.signal, "signal"), mock.patch.object(
            o5_watchdog.subprocess, "Popen"
        ) as spawn:
            self.assertEqual(1, o5_watchdog.main())
        spawn.assert_not_called()

    def test_main_propagates_cleanup_failure_without_removing_marker(self):
        class Child:
            pid = 1234

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder) / ".o5-voice-0123456789abcdef"
            runtime_dir.mkdir(mode=0o700)
            marker = runtime_dir / "process.json"
            marker.write_text("{}", encoding="ascii")
            with mock.patch.object(
                        o5_watchdog, "_enable_subreaper", return_value=True
                    ), \
                    mock.patch.object(o5_watchdog.signal, "signal"), \
                    mock.patch.object(
                        o5_watchdog, "_read_line", return_value=b"request"
                    ), \
                    mock.patch.object(
                        o5_watchdog,
                        "_parse_request",
                        return_value=(["official"], folder, str(runtime_dir)),
                    ), \
                    mock.patch.object(
                        o5_watchdog.subprocess, "Popen", return_value=Child()
                    ), \
                    mock.patch.object(
                        o5_watchdog, "process_start", return_value="11"
                    ), \
                    mock.patch.object(
                        o5_watchdog, "_write_process_identity"
                    , return_value=None), \
                    mock.patch.object(o5_watchdog, "_write_ready"), \
                    mock.patch.object(
                        o5_watchdog, "terminate_group", return_value=False
                    ), \
                    mock.patch.object(o5_watchdog, "_reap_adopted"):
                self.assertEqual(1, o5_watchdog.main())
            self.assertTrue(marker.exists())

    def test_main_proves_cleanup_success_before_marker_creation(self):
        class Child:
            pid = 1234

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder) / ".o5-voice-0123456789abcdef"
            runtime_dir.mkdir(mode=0o700)
            child = Child()
            cleanup = mock.Mock(return_value=0)
            with mock.patch.object(
                o5_watchdog, "_enable_subreaper", return_value=True
            ), mock.patch.object(o5_watchdog.signal, "signal"), \
                    mock.patch.object(
                        o5_watchdog, "_read_line", return_value=b"request"
                    ), \
                    mock.patch.object(
                        o5_watchdog,
                        "_parse_request",
                        return_value=(["official"], folder, str(runtime_dir)),
                    ), \
                    mock.patch.object(
                        o5_watchdog.subprocess, "Popen", return_value=child
                    ), \
                    mock.patch.object(
                        o5_watchdog, "process_start", return_value="11"
                    ), \
                    mock.patch.object(
                        o5_watchdog,
                        "_write_process_identity",
                        side_effect=OSError("synthetic marker failure"),
                    ), \
                    mock.patch.object(
                        o5_watchdog, "_finish_cleanup", cleanup
                    ):
                self.assertEqual(0, o5_watchdog.main())
            cleanup.assert_called_once_with(
                child, str(runtime_dir), marker_identity=None
            )

    def test_main_reports_unknown_cleanup_before_marker_creation(self):
        class Child:
            pid = 1234

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder) / ".o5-voice-0123456789abcdef"
            runtime_dir.mkdir(mode=0o700)
            child = Child()
            cleanup = mock.Mock(return_value=1)
            with mock.patch.object(
                o5_watchdog, "_enable_subreaper", return_value=True
            ), mock.patch.object(o5_watchdog.signal, "signal"), \
                    mock.patch.object(
                        o5_watchdog, "_read_line", return_value=b"request"
                    ), \
                    mock.patch.object(
                        o5_watchdog,
                        "_parse_request",
                        return_value=(["official"], folder, str(runtime_dir)),
                    ), \
                    mock.patch.object(
                        o5_watchdog.subprocess, "Popen", return_value=child
                    ), \
                    mock.patch.object(
                        o5_watchdog, "process_start", return_value="11"
                    ), \
                    mock.patch.object(
                        o5_watchdog,
                        "_write_process_identity",
                        side_effect=OSError("synthetic marker failure"),
                    ), \
                    mock.patch.object(
                        o5_watchdog, "_finish_cleanup", cleanup
                    ):
                self.assertEqual(1, o5_watchdog.main())
            cleanup.assert_called_once_with(
                child, str(runtime_dir), marker_identity=None
            )


@unittest.skipUnless(
    os.name == "posix" and Path("/proc").is_dir(),
    "Linux process-group semantics required",
)
class WatchdogProcessTests(unittest.TestCase):
    def test_parent_pipe_close_reaps_official_and_helper_processes(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime_dir = Path(folder) / ".o5-voice-0123456789abcdef"
            runtime_dir.mkdir(mode=0o700)
            helper_file = Path(folder) / "helper.pid"
            helper_code = (
                "import signal,time;"
                "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                "time.sleep(60)"
            )
            code = (
                "import subprocess,sys,time;"
                f"p=subprocess.Popen([sys.executable,'-c',{helper_code!r}],"
                "start_new_session=True);"
                f"open({str(helper_file)!r},'w').write(str(p.pid));"
                "time.sleep(60)"
            )
            request = json.dumps({
                "version": "o5-watchdog-v1",
                "command": [sys.executable, "-I", "-S", "-c", code],
                "cwd": folder,
                "runtime_dir": str(runtime_dir),
            }).encode() + b"\n"
            process = subprocess.Popen(
                [sys.executable, "-I", "-S", str(WATCHDOG)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            def cleanup_process():
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=2)

            self.addCleanup(cleanup_process)
            process.stdin.write(request)
            process.stdin.flush()
            ready = json.loads(process.stdout.readline())
            self.assertEqual("o5-watchdog-v1", ready["version"])
            identity = json.loads(
                (runtime_dir / "process.json").read_text("ascii")
            )
            self.assertEqual(ready["pid"], identity["official_pid"])
            self.assertEqual(ready["starttime"], identity["official_starttime"])
            deadline = time.monotonic() + 3
            while not helper_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            helper_pid = int(helper_file.read_text("ascii"))

            process.stdin.close()
            self.assertEqual(0, process.wait(timeout=8))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.kill(ready["pid"], 0)
                    os.kill(helper_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            with self.assertRaises(ProcessLookupError):
                os.kill(ready["pid"], 0)
            with self.assertRaises(ProcessLookupError):
                os.kill(helper_pid, 0)


if __name__ == "__main__":
    unittest.main()

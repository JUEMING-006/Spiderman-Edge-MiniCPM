"""Local SSH settings shared by preview and the interactive Feishu launcher."""
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import shutil
import subprocess

from .pineacam import _check_id, _unique_fields


LOCAL = Path(".spiderman")


def connection():
    """Use a verified SSH alias or the USB host manually pinned on this computer."""
    path = LOCAL / "camera.local.json"
    if not path.exists():
        path = LOCAL / "lamp.local.json"
    config = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique_fields)
    source = config["source_id"]
    _check_id(source)
    if source in ("simulated-pineacam", "example-camera"):
        raise ValueError("bind a real camera")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MODELBEST_", "FEISHU_", "SPIDERMAN_"))}
    opts = ["-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=6",
            "-o", "ServerAliveInterval=4", "-o", "ServerAliveCountMax=2"]
    if "usb_host" in config:
        ip = IPv4Address(config["usb_host"])
        known = LOCAL / "pineacam.known_hosts"
        if not known.is_file():
            raise FileNotFoundError("missing USB host key")
        if not ip.is_private or ip.is_loopback or ip.is_unspecified:
            raise ValueError("expected a private USB address")
        # Use Git for Windows' password dialog. The app never sees the password.
        git = Path(shutil.which("git") or "").resolve().parent.parent
        ssh = git / "usr/bin/ssh.exe"
        ask = next((git / d / "bin/git-askpass.exe" for d in ("ucrt64", "mingw64")
                    if (git / d / "bin/git-askpass.exe").is_file()), None)
        if ask is None or not ssh.is_file():
            raise FileNotFoundError("Git for Windows required for USB prompt")
        env.update(SSH_ASKPASS=ask.as_posix(), SSH_ASKPASS_REQUIRE="force", DISPLAY="local")
        opts += ["-F", "/dev/null", "-o", "UserKnownHostsFile=" + known.as_posix(),
                 "-o", "UpdateHostKeys=no", "-o", "NumberOfPasswordPrompts=1",
                 "-o", "HostKeyAlgorithms=ssh-ed25519", "root@" + str(ip)]
    else:
        alias = config["ssh_host"]
        _check_id(alias)
        ssh = "ssh"
        opts += ["-o", "BatchMode=yes", alias]
    return source, [str(ssh), *opts], env


# Keep SSH open between commands, never the camera. Each child owns its own
# busy marker, releases the camera and exits before the next task can start.
_LOOP = (
    "test -r spiderman-pineacam/main.py && test -r spiderman-pineacam/source_id.txt "
    "|| exit 1; echo ready; while IFS= read -r task; do "
    'python3 -B spiderman-pineacam/main.py "$task" </dev/null || exit 1; done'
)


class CameraSession:
    """A single serial caller. A broken connection requires a fresh login."""

    def __init__(self, command, env):
        self.command, self.env = command, env
        self.process = None

    def __enter__(self):
        self.process = subprocess.Popen(
            [*self.command, _LOOP], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=self.env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.reader = ThreadPoolExecutor(max_workers=1)
        try:
            if self._line(90) != b"ready\n":
                raise OSError("camera login failed")
        except BaseException:
            self.close()
            raise
        return self

    def _line(self, timeout):
        data = self.reader.submit(self.process.stdout.readline, 3_000_000).result(timeout)
        if not data.endswith(b"\n"):
            raise OSError("incomplete camera response")
        return data

    def __call__(self, task_id):
        _check_id(task_id)
        if self.process is None:
            raise OSError("camera disconnected")
        try:
            self.process.stdin.write(task_id.encode("ascii") + b"\n")
            self.process.stdin.flush()
            return self._line(20)
        except OSError:
            self.close()
            raise

    def close(self):
        proc, self.process = self.process, None
        if proc is None:
            return
        try:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        finally:
            self.reader.shutdown()
            proc.stdout.close()

    def __exit__(self, *_):
        self.close()

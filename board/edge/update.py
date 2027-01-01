"""Replace a stopped Edge Watch bundle without transferring credentials."""
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile


def _check_windows_format(home, stage):
    """Refuse incompatible rollbacks before replacing the working application."""
    import ast
    import json

    root = home / "security-lan/windows"
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("unsafe Windows pairing directory")
    records = list(root.glob("win-*/device.json"))
    if not records:
        return
    # Read the format declaration without executing staged code or copying keys.
    module = stage / "windows_devices.py"
    if not module.is_file():
        raise ValueError("bundle lacks Windows pairing support")
    tree = ast.parse(module.read_text("utf-8"))
    version = next((ast.literal_eval(node.value) for node in tree.body
                    if isinstance(node, ast.Assign)
                    and getattr(node.targets[0], "id", "") == "_VERSION"), None)
    supported = {"windows-device-1": {"windows-device-1"},
                 "windows-device-2": {"windows-device-1", "windows-device-2"}}
    if version not in supported or any(
            p.parent.is_symlink() or p.is_symlink() or p.stat().st_size > 16384
            or json.loads(p.read_text("utf-8"))["version"] not in supported[version]
            for p in records):
        raise ValueError("incompatible Windows pairing format")


def replace(apps, home, payload, refresh):
    target = apps / "spiderman_edge"
    if (target.is_symlink() or home.is_symlink() or not (target / "app.yaml").is_file()
            or not (home / "settings.json").is_file()
            or any(p.is_symlink() for p in target.rglob("*"))):
        raise ValueError("not an installed Edge Watch")
    with TemporaryDirectory(dir=apps.parent) as tmp:
        stage = Path(tmp) / "app"
        with ZipFile(BytesIO(payload)) as z:
            for name in z.namelist():
                if name.endswith(".py"):
                    compile(z.read(name), name, "exec")
            if not z.read("app.yaml").startswith(b"id: spiderman_edge\n"):
                raise ValueError("wrong app")
            z.extractall(stage)
        _check_windows_format(home, stage)
        backup = home / ("backup-app-" + uuid4().hex)
        shutil.copytree(target, backup)
        previous = Path(tmp) / "previous"
        target.rename(previous)
        try:
            stage.rename(target)
            refresh()
            with ZipFile(BytesIO(payload)) as z:
                if any((target / name).read_bytes() != z.read(name) for name in z.namelist()):
                    raise OSError("readback mismatch")
        except BaseException:
            if target.exists():
                target.rename(stage)
            previous.rename(target)
            refresh()
            raise


if __name__ == "__main__":
    import fcntl
    import time

    os.umask(0o077)
    apps = Path("/maixapp/apps")
    home = Path("/root/.spiderman-edge")

    def refresh():
        subprocess.run([sys.executable, str(apps / "gen_app_info.py")], cwd=apps,
                       capture_output=True, check=True, timeout=30)

    with (home / "running.lock").open("a") as lock:
        for attempt in range(91):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 90:
                    print("edge-error exists")
                    raise SystemExit(1)
                time.sleep(.5)
        # Optional provisioning runs under the same application lock. The
        # secret is a separate stdin line, never part of the zip or backup.
        setup = globals().get("prepare_map")
        try:
            provision = setup(home, sys.stdin.buffer) if setup else None
        except Exception:
            print("edge-error temporary")
            raise SystemExit(1)
        replace(apps, home, sys.stdin.buffer.read(), refresh)
        if provision:
            try:
                provision()
            except Exception:
                print("edge-error provision")
                raise SystemExit(1)
    print("edge-install-ok")

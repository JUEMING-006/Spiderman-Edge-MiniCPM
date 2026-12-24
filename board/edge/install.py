"""First install only. Executed by tools.install_edge over SSH, never in the app."""
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def fail(reason):
    print("edge-error " + reason, flush=True)
    raise SystemExit(1)


def install():
    os.umask(0o077)
    home = Path("/root/.spiderman-edge")
    apps = Path("/maixapp/apps")
    target = apps / "spiderman_edge"
    settings = home / "settings.json"
    home.mkdir(exist_ok=True)
    if home.is_symlink() or home.stat().st_uid or home.stat().st_mode & 0o077:
        fail("config")
    if os.path.lexists(target) or os.path.lexists(settings):
        fail("exists")
    sdk = home / "sdk-1.9.0"
    data = ZipFile(BytesIO(sys.stdin.buffer.read()))
    raw = data.read("settings.json")
    if json.loads(raw)["source_id"] != Path("spiderman-pineacam/source_id.txt").read_text().strip():
        fail("source")
    if not sdk.exists():
        with TemporaryDirectory(dir=home) as tmp:
            dest = Path(tmp) / "lib"
            for name in data.namelist():
                if name.startswith("sdk/") and name.endswith(".whl"):
                    with ZipFile(BytesIO(data.read(name))) as whl:
                        whl.extractall(dest)
            if not (dest / "lark_oapi-1.9.0.dist-info").is_dir():
                fail("sdk")
            dest.rename(sdk)
    if sdk.is_symlink() or not (sdk / "lark_oapi-1.9.0.dist-info").is_dir():
        fail("sdk")
    with TemporaryDirectory(dir=apps.parent) as tmp:
        stage = Path(tmp) / "app"
        with ZipFile(BytesIO(data.read("app.zip"))) as bundle:
            bundle.extractall(stage)
        sys.path[:0] = [str(stage), str(stage / "edge-im.zip"), str(sdk)]
        try:
            import camera_watch, exclusive, service, panel
            from spiderman.notifications import feishu_sdk
            from maix import app, camera, image, display, touchscreen
            import yaml
            assert yaml.safe_load((stage / "app.yaml").read_text())["id"] == target.name
            image.from_bytes(16, 16, image.Format.FMT_RGB888, bytes(768), copy=True)
        except Exception:
            fail("import")
        refresh = [sys.executable, str(apps / "gen_app_info.py")]
        with settings.open("xb") as f:
            f.write(raw)
        placed = False
        try:
            stage.rename(target)
            placed = True
            subprocess.run(refresh, cwd=apps, check=True, capture_output=True, timeout=30)
            if settings.stat().st_mode & 0o077 or settings.read_bytes() != raw:
                fail("config")
            for path in target.rglob("*.py"):
                if "__pycache__" not in path.parts:
                    compile(path.read_bytes(), str(path), "exec")
        except BaseException:
            settings.unlink()
            if placed:
                shutil.rmtree(target)
                subprocess.run(refresh, cwd=apps, capture_output=True, timeout=30)
            fail("register")
    print("edge-install-ok", flush=True)


if __name__ == "__main__":
    install()

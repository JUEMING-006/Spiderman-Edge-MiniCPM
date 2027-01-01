"""Verify the committed source ZIP offline before saving a local release candidate."""
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
_PRIVATE = {".spiderman", ".venv", ".git", "secrets", "captures", "recordings", "evidence",
            "logs", "backups", "source_id.txt", "__pycache__"}
_SECRET = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:ghp_|github_pat_|sk-)[A-Za-z0-9_]{20,}")
_REVIEWED_WEB = frozenset({
    "board/edge/lan_demo.html",
    "board/edge/lan_probe.html",
    "board/edge/lan_recording.js",
    "board/edge/lan_voice.js",
    "board/edge/web_center.css",
    "board/edge/web_center.html",
    "board/edge/web_center.js",
})
_REVIEWED_BRAND = {
    "assets/branding/favicon.svg": (1883, "8fda65ffb73ac03f9353c04d736587672ce83a326e082450db4aeee8c0b202f6"),
    "assets/branding/icon-1024.png": (35869, "c1bae10d697f838fafac076c026dc92cdde418959c57ec05365be639bc4bb30a"),
    "assets/branding/icon-512.png": (53815, "e1b47e1a09fd78ab0f1c4acd67004c7adb272d9023173585596f8fb6b6a25188"),
    "assets/branding/icon.svg": (1942, "bbeecaa324acedd37d88c0149e039fc789c27f5784d6f2158d09f7bdbf09899a"),
    "assets/branding/logo-dark.png": (107935, "059cd8c9e22fae6b79c4c495d2921f216cdadebe883b6b14504828edb53b1f4c"),
    "assets/branding/logo-dark.svg": (2411, "b14a86cedf1b71a3a4649fe8a3db1e44021f868caa3327526b5874ebf89e5870"),
    "assets/branding/logo-light.png": (106027, "7ed686f706abd16bea4ca709644ec5f8d2a08b57d492e2ae8be1a67a718e7e79"),
    "assets/branding/logo-light.svg": (2411, "a6672e66ef7bc845dbed92ff923330651c155ecc8304c113cc83ee5014f2c38a"),
    "assets/branding/preview.png": (158487, "22f64be655ce9fcd6a070e3099a89345be7990f432781ab012ce0eb42d979f5f"),
    "assets/branding/symbol.svg": (1884, "58dddb07e98edb4c1efa9203c89b85ae225571a44354f5ceba2dbc6c0ccbf002"),
    "board/edge/icon.png": (12932, "e6601a2801509e1905a5a66de2186649d74312a3fc152b87d67bda6c564ed741"),
}
# One reviewed, optimized 640x480 JPEG is the only pet bitmap. Motion is
# rendered locally as small overlays; no GIF, video or second full frame ships.
_REVIEWED_PET = {
    "board/edge/pet_bg.jpg": (
        29932, "0d6e2f25a893060d69ddcec48f0a26805c2f408fe740c855c2a2d1a08c74a69e"),
}
# These are the reviewed 16 kHz mono signed 16-bit little-endian PCM prompts.
# Also pin the generator's prompt and asset-mapping source, not its dependencies.
# Regenerating audio requires reviewing it afresh and updating this inventory.
_AUDIO_GENERATOR = "tools/generate_alert_audio.py"
_AUDIO_GENERATOR_SHA256 = "ff74bccdd5036bddc3f854ae7190475dda7ebba1ea0cfcf09317a0564a8cd3fb"
# Pin the exported LF bytes that Git archive/checkout uses for this text source.
_AUDIO_PROMPTS = "board/edge/announcer.py"
_AUDIO_PROMPTS_SHA256 = "397fe97d335eab9d019209dde8218b93ce0fd0b7ad0812e9fe2d847e1a5e8560"
_REVIEWED_AUDIO = {
    "board/edge/manual_warning.pcm": (
        116170, "f8f933a0f5c5c52d23d103993918f3599a00fe5a32af289c17f7df1b5c432b0a"),
    "board/edge/alert_audio/cover.pcm": (
        96456, "79d11691e79d8ac74d5e4e37b836fb0180eda16737841954e574297fb18bb2f0"),
    "board/edge/alert_audio/fire.pcm": (
        94092, "697374432aa23b910fc33aa5dc7bcc3ffcfdfac6e0b7c5d4ebffc2b9352669da"),
    "board/edge/alert_audio/smoke.pcm": (
        92672, "1cd46ba60f1a08ee2f2f9e807e3ad5afe002d4fcf2ab66947479b33b78e8e47a"),
    "board/edge/alert_audio/more.pcm": (
        55824, "caeebcd6655cb0df6590aaa8dae777f7fa348d3c1a1f610b2c1a665dd76f8ed4"),
    "board/edge/alert_audio/person.pcm": (
        52090, "b00d7b1727165637ab8442fac3be42904a26cca56ef886da34ecbb1bb051b367"),
}
_WAKE_BANK = "board/edge/wake_audio.bank"
_WAKE_GENERATOR = "tools/generate_wake_audio.py"
_WAKE_HASH = "088c829e6d2ee0a592f270577e51a2f99731c4de89cdec895c8594a661dac629"
_WAKE_SOURCE_HASH = "7c432fecddcca37437bdd667ce5f212ecd663116987f4bbce0c9d1ee090d9c5c"
_AUDIO_MIN_SAMPLES, _AUDIO_MAX_SAMPLES = 16000, 64000


def _check_audio(name, data):
    expected_bytes, expected_digest = _REVIEWED_AUDIO[name]
    samples = len(data) // 2
    if (not data or len(data) % 2 or len(data) != expected_bytes
            or not _AUDIO_MIN_SAMPLES <= samples <= _AUDIO_MAX_SAMPLES
            or sha256(data).hexdigest() != expected_digest):
        raise ValueError("unapproved or invalid PCM audio asset")
    if max(abs(value) for value in struct.unpack(f"<{samples}h", data)) < 256:
        raise ValueError("silent PCM audio asset")


def _check_brand(name, data):
    expected_bytes, expected_digest = _REVIEWED_BRAND[name]
    if len(data) != expected_bytes or sha256(data).hexdigest() != expected_digest:
        raise ValueError("unapproved or invalid brand asset")
    if name.endswith(".svg"):
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("invalid UTF-8 in brand asset") from None
        if b"\x00" in data or _SECRET.search(data):
            raise ValueError("binary data or possible credential in brand asset")
    elif not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("invalid PNG brand asset")


def _check_pet(name, data):
    expected_bytes, expected_digest = _REVIEWED_PET[name]
    if (len(data) != expected_bytes or not data.startswith(b"\xff\xd8")
            or not data.endswith(b"\xff\xd9") or sha256(data).hexdigest() != expected_digest):
        raise ValueError("unapproved or invalid pet image")


def check_archive(archive):
    """Fail closed on unexpected media or local files. Never print their contents."""
    for entry in archive.infolist():
        name = entry.filename
        is_dir = entry.is_dir()
        if entry.orig_filename != name or "\\" in name or name.startswith("/"):
            raise ValueError("unexpected or private file in source archive")
        check_name = name[:-1] if is_dir else name
        raw_parts = check_name.split("/")
        path = PurePosixPath(check_name.lower())
        if (not check_name or not raw_parts
                or any(part in {"", ".", ".."} or ":" in part for part in raw_parts)
                or stat.S_ISLNK(entry.external_attr >> 16) or _PRIVATE.intersection(path.parts)
                or any(part.startswith((".env", ".venv")) for part in path.parts)
                or ".local." in path.name):
            raise ValueError("unexpected or private file in source archive")
        if is_dir:
            continue
        ordinary = (path.suffix in {".md", ".py", ".cmd", ".json", ".yaml", ".yml", ".toml", ".txt"}
                    or path.name in {"license", "notice", "copying", ".gitattributes", ".gitignore"}
                    or str(path) in {"examples/marker.ppm", "spiderman/app/media.html",
                                     "spiderman/app/local_view.html", "spiderman/app/center.html",
                                     "spiderman/app/center.js", "spiderman/app/center.css",
                                     "android/androidmanifest.xml",
                                     "android/viewer.java", "android/session.java"})
        reviewed = (check_name == "tools/WindowsReadOnly.ps1"
                    or check_name in _REVIEWED_WEB or check_name in _REVIEWED_AUDIO
                    or check_name in _REVIEWED_BRAND or check_name in _REVIEWED_PET
                    or check_name == _WAKE_BANK)
        if not (ordinary or reviewed):
            raise ValueError("unexpected file type in source archive")
        data = archive.read(entry)
        if check_name == _WAKE_BANK:
            if sha256(data).hexdigest() != _WAKE_HASH:
                raise ValueError("unapproved wake audio bank")
        elif check_name in _REVIEWED_AUDIO:
            _check_audio(check_name, data)
        elif check_name in _REVIEWED_BRAND:
            _check_brand(check_name, data)
        elif check_name in _REVIEWED_PET:
            _check_pet(check_name, data)
        elif check_name in _REVIEWED_WEB:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("invalid UTF-8 in reviewed text resource") from None
            if b"\x00" in data or _SECRET.search(data):
                raise ValueError("binary data or possible credential in reviewed text resource")
        elif b"\x00" in data or _SECRET.search(data):
            raise ValueError("binary data or possible credential in source archive")


def check_release_archive(archive):
    check_archive(archive)
    seen = set()
    files = set()
    for entry in archive.infolist():
        key = PurePosixPath(entry.filename.rstrip("/").lower())
        if key in seen:
            raise ValueError("duplicate entry in source archive")
        seen.add(key)
        if not entry.is_dir():
            files.add(str(key))
    required = (_REVIEWED_WEB | frozenset(_REVIEWED_AUDIO) | frozenset(_REVIEWED_BRAND)
                | frozenset(_REVIEWED_PET)
                | {_AUDIO_GENERATOR, _AUDIO_PROMPTS, _WAKE_BANK, _WAKE_GENERATOR})
    missing = sorted(required - files)
    if missing:
        raise ValueError("missing release asset: " + ", ".join(missing))
    if sha256(archive.read(_WAKE_GENERATOR)).hexdigest() != _WAKE_SOURCE_HASH:
        raise ValueError("wake audio generator differs from reviewed source")
    if sha256(archive.read(_AUDIO_GENERATOR)).hexdigest() != _AUDIO_GENERATOR_SHA256:
        raise ValueError("audio generator differs from reviewed source")
    if sha256(archive.read(_AUDIO_PROMPTS)).hexdigest() != _AUDIO_PROMPTS_SHA256:
        raise ValueError("audio prompt source differs from reviewed source")


def check_licenses(root):
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        if not (root / name).read_bytes().strip():
            raise ValueError("missing project notices")
    inventory = json.loads((root / "third_party/runtime-inventory.json").read_text("utf-8"))
    pins = {line.strip() for line in (root / "requirements.txt").read_text("utf-8").splitlines()
            if line.strip() and not line.startswith("#")}
    packages = inventory["packages"]
    if not pins or pins != {p["name"] + "==" + p["version"] for p in packages}:
        raise ValueError("offline requirements differ from license inventory")
    for package in packages:
        if not package["license_files"]:
            raise ValueError("missing dependency license")
        for item in package["license_files"]:
            path = (root / item["file"]).resolve()
            if not path.is_relative_to(root.resolve()) or sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                raise ValueError("dependency license mismatch")
    return len(packages)


def verify(root):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("FEISHU_", "MODELBEST_", "PYTHONPATH", "PYTHONHOME"))}
    env["PYTHONUTF8"] = "1"

    def run(*args):
        result = subprocess.run([sys.executable, "-m", *args], cwd=root, env=env,
                                capture_output=True, encoding="utf-8", timeout=600)
        if result.returncode:
            raise ValueError("offline verification failed in " + " ".join(args[:2]))
        return result

    count = check_licenses(root)
    suite = run("unittest", "discover", "-s", "tests", "-v")
    match = re.search(r"^Ran (\d+) tests? in ", suite.stderr, re.M)
    if not match or int(match[1]) == 0:
        raise ValueError("no tests discovered")
    skipped = re.search(r"skipped=(\d+)", suite.stderr)
    if json.loads(run("spiderman", "demo").stdout)["state"] != "succeeded":
        raise ValueError("mock protocol demo failed")
    run("spiderman", "acceptance", "--output", "acceptance.md")
    return (int(match[1]), int(skipped[1]) if skipped else 0, count)


def main():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT)

    if git("status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("commit the intended changes first or verify from a clean checkout")
    revision = git("rev-parse", "HEAD").decode().strip()
    folder = ROOT / ".spiderman" / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as tmp:
        workspace = Path(tmp)
        source = workspace / "source"
        bundle = workspace / "bundle"
        bundle.mkdir()
        path = bundle / f"Spiderman-Edge-{revision[:12]}.zip"
        git("archive", "--format=zip", "--output", str(path), revision)
        with ZipFile(path) as archive:
            check_release_archive(archive)
            archive.extractall(source)
        total, skipped, count = verify(source)
        report = (source / "acceptance.md").read_text("utf-8")
        report += (f"\n## 源码复现\n\n提交 `{revision}`，Python {sys.version.split()[0]}。"
                   f"从提交导出的 ZIP 解压到空目录，使用当前解释器及已安装依赖，"
                   f"测试共 {total} 项，通过 {total - skipped} 项，跳过 {skipped} 项。"
                   f"模拟协议演示成功，已核对 {count} 个基础依赖的许可文件。\n\n"
                   "已检查常见本地文件、媒体文件与凭据格式，发布前仍需人工检查内容与授权。\n")
        (bundle / "acceptance.md").write_text(report, encoding="utf-8")
        target = folder / revision[:12]
        if target.exists():
            # A repeated check should preserve any previous report or user notes.
            target = folder / (revision[:12] + "-" + workspace.name)
        bundle.rename(target)
        print(f"Verified {revision[:12]} ({total - skipped} passed, {skipped} skipped)")
        print(target.relative_to(ROOT))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))

"""First installation or code-only update over the project's pinned SSH connection."""
import argparse
import base64
from hashlib import sha256, sha384
from io import BytesIO
import json
from pathlib import Path
import subprocess
import zlib
from zipfile import ZipFile, ZIP_DEFLATED

from spiderman.app.feishu_start import BOT, LOCAL, load_bot
from spiderman.device_adapter.camera_ssh import connection
from spiderman.notifications.team_credentials import TeamVault
from .edge_sdk import WHEEL, im_archive


ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "main.py": "board/edge/main.py",
    "app.yaml": "board/edge/app.yaml",
    "panel.py": "board/edge/panel.py",
    "startup_panel.py": "board/edge/startup_panel.py",
    "pet_panel.py": "board/edge/pet_panel.py",
    "pet_bg.jpg": "board/edge/pet_bg.jpg",
    "ui_preferences.py": "board/edge/ui_preferences.py",
    "permissions.py": "board/edge/permissions.py",
    "service.py": "board/edge/service.py",
    "security_agent.py": "spiderman/security/agent.py",
    "security_explain.py": "spiderman/security/explain.py",
    "security_summary.py": "board/edge/security_summary.py",
    "security_console.py": "board/edge/security_console.py",
    "windows_devices.py": "board/edge/windows_devices.py",
    "windows_probe.py": "board/edge/windows_probe.py",
    "windows_pair.py": "board/edge/windows_pair.py",
    "security_join.py": "board/edge/security_join.py",
    "security_lan.py": "board/edge/security_lan.py",
    "security_lan_store.py": "spiderman/security/lan/store.py",
    "security_validate.py": "spiderman/security/validate.py",
    "camera_quality.py": "board/edge/camera_quality.py",
    "camera_watch.py": "board/edge/camera_watch.py",
    "detectors.py": "board/edge/detectors.py",
    "live.py": "board/edge/live.py",
    "lan_probe.py": "board/edge/lan_probe.py",
    "lan_probe.html": "board/edge/lan_probe.html",
    "lan_demo.py": "board/edge/lan_demo.py",
    "lan_voice.py": "board/edge/lan_voice.py",
    "inspection.py": "board/edge/inspection.py",
    "map_session.py": "board/edge/map_session.py",
    "auto_policy.py": "board/edge/auto_policy.py",
    "auto_grants.py": "board/edge/auto_grants.py",
    "auto_events.py": "board/edge/auto_events.py",
    "announcer.py": "board/edge/announcer.py",
    "feishu_voice.py": "board/edge/feishu_voice.py",
    "command_agent.py": "board/edge/command_agent.py",
    "incident_archive.py": "board/edge/incident_archive.py",
    "recording.py": "board/edge/recording.py",
    "recording_backend.py": "board/edge/recording_backend.py",
    "wake_assistant.py": "board/edge/wake_assistant.py",
    "speech_wake.py": "board/edge/speech_wake.py",
    "kws_worker.py": "board/edge/kws_worker.py",
    "speech_session.py": "board/edge/speech_session.py",
    "wake_reply.py": "board/edge/wake_reply.py",
    "wake_audio.bank": "board/edge/wake_audio.bank",
    "wake_access.py": "board/edge/wake_access.py",
    "o5_tools.py": "board/edge/o5_tools.py",
    "studio_analysis.py": "board/edge/studio_analysis.py",
    "o5_session.py": "board/edge/o5_session.py",
    "o5_watchdog.py": "board/edge/o5_watchdog.py",
    "alert_audio/fire.pcm": "board/edge/alert_audio/fire.pcm",
    "alert_audio/smoke.pcm": "board/edge/alert_audio/smoke.pcm",
    "alert_audio/cover.pcm": "board/edge/alert_audio/cover.pcm",
    "alert_audio/person.pcm": "board/edge/alert_audio/person.pcm",
    "alert_audio/more.pcm": "board/edge/alert_audio/more.pcm",
    "manual_warning.pcm": "board/edge/manual_warning.pcm",
    "web_server.py": "board/edge/web_server.py",
    "web_auth.py": "board/edge/web_auth.py",
    "web_center.html": "board/edge/web_center.html",
    "web_center.css": "board/edge/web_center.css",
    "web_center.js": "board/edge/web_center.js",
    "telemetry.py": "board/edge/telemetry.py",
    "exclusive.py": "board/pineacam/main.py",
}
SHARED = ("__init__", "agent/__init__", "agent/minicpm", "agent/voice", "app/__init__", "app/watch", "app/intercom", "notifications/__init__",
          "notifications/feishu_scope", "notifications/feishu_input",
          "notifications/feishu_output", "notifications/feishu_sdk", "notifications/watch_card",
    "notifications/device_card",
          "notifications/feishu_web")


def icon():
    reviewed = ROOT / "board/edge/icon.png"
    if reviewed.is_file():
        return reviewed.read_bytes()
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (112, 112), "#0d1620")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((12, 23, 100, 88), 16, fill="#203549", outline="#61dfbe", width=5)
    draw.ellipse((34, 34, 78, 78), fill="#0d1620", outline="white", width=4)
    draw.ellipse((45, 45, 67, 67), fill="#61dfbe")
    draw.ellipse((81, 33, 89, 41), fill="#ffc271")
    buf = BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def h5_sdk():
    cache = LOCAL / "h5-js-sdk-1.5.16.js"
    if cache.is_file():
        data = cache.read_bytes()
    else:
        import requests
        url = "https://lf1-cdn-tos.bytegoofy.com/goofy/lark/op/h5-js-sdk-1.5.16.js"
        with requests.get(url, timeout=12) as response:
            response.raise_for_status()
            data = response.content
    digest = "luCqj4GTsz9CSeBaA0JhzgduqYlKPhfonLYtC7j5/psrnsd3Jwo6J26grVTGRSDX"
    if base64.b64encode(sha384(data).digest()).decode() != digest:
        raise ValueError("Unexpected Feishu H5 SDK digest")
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(data)
    return data


def package(*, wheel=None, lan_demo=False):
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as z:
        for dest, src in FILES.items():
            z.write(ROOT / src, dest)
        if lan_demo:
            z.write(ROOT / "board/edge/lan_demo.html", "lan_demo.html")
            z.write(ROOT / "board/edge/lan_recording.js", "lan_recording.js")
            z.write(ROOT / "board/edge/lan_voice.js", "lan_voice.js")
            z.writestr("h5-sdk.js", h5_sdk())
        for name in SHARED:
            path = "spiderman/" + name + ".py"
            z.write(ROOT / path, path)
        z.writestr("icon.png", icon())
        if wheel is not None:
            z.writestr("edge-im.zip", im_archive(wheel.read_bytes()))
    return buf.getvalue()


def deployment_package(full_sdk=False, *, lan_demo=False):
    wheel = LOCAL / "board-wheels" / WHEEL
    if full_sdk:
        return package(lan_demo=lan_demo)
    if not wheel.is_file():
        print("未找到锁定的飞书 wheel，本次使用板端完整 SDK。")
        return package(lan_demo=lan_demo)
    return package(wheel=wheel, lan_demo=lan_demo)


def send(ssh, env, program, data):
    encoded = base64.b64encode(zlib.compress(program.encode())).decode()
    command = 'python3 -c "import base64,zlib;exec(zlib.decompress(base64.b64decode(\'' + encoded + '\')))"'
    result = subprocess.run([*ssh, command], input=data, capture_output=True, env=env, timeout=360)
    if result.returncode or b"edge-install-ok" not in result.stdout.splitlines():
        # Never show arbitrary remote output or a copy of stdin.
        errors = [s for s in result.stdout.splitlines() if s.startswith(b"edge-error ")]
        reason = errors[-1] if errors else b""
        raise RuntimeError(reason.decode("ascii") if reason in
                           {b"edge-error exists", b"edge-error config", b"edge-error sdk",
                            b"edge-error import", b"edge-error register", b"edge-error source",
                            b"edge-error temporary", b"edge-error provision"}
                           else "SSH or board setup failed")


def update(full_sdk=False, *, lan_demo=False, map_demo=False, reuse_map_session=False,
           map_persist=False):
    payload = deployment_package(full_sdk, lan_demo=lan_demo)
    _, ssh, env = connection()
    program = (ROOT / "board/edge/update.py").read_text("utf-8")
    if reuse_map_session:
        program = ("REUSE_MAP_SESSION=True\n" +
                   (ROOT / "board/edge/map_session.py").read_text("utf-8") + "\n" + program)
    elif map_demo or map_persist:
        from tkinter import Tk, simpledialog
        root = Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            key = simpledialog.askstring("松果 CAM · 智能巡检", "请保持板端应用已退出并停在首页。输入个人 MAP API Key。\n"
                                         + ("仅存板端私有文件，重启仍保留，本地不限次数。\n"
                                            if map_persist else "仅存板端内存，重启失效，本地不限次数。\n") +
                                         "每次需另在绑定私聊确认，上传一张无人静物图，可能计费。",
                                         show="*", parent=root)
        finally:
            root.destroy()
        if not key or not key.isascii() or not key.isprintable() or " " in key or len(key)>1024:
            raise SystemExit("已取消或密钥格式无效，未连接开发板。")
        prefix = "MAP_PERSIST=True\n" if map_persist else ""
        program = prefix + (ROOT / "board/edge/map_session.py").read_text("utf-8") + "\n" + program
        payload = key.encode("ascii") + b"\n" + payload
    send(ssh, env, program, payload)


def install_features():
    from .edge_world import LABELS
    folder = LOCAL / "edge-models"
    if (folder / "world-labels.txt").read_text("ascii") != LABELS:
        raise ValueError("incorrect YOLO-World labels")
    _, ssh, env = connection()
    send(ssh, env, (ROOT / "board/edge/features.py").read_text("utf-8"),
         (folder / "world.bin").read_bytes())


def sdk_wheels(folder):
    lock = (ROOT / "board/edge/requirements.txt").read_text("ascii")
    expected = {line.split("sha256:")[1] for line in lock.splitlines() if "sha256:" in line}
    for file in folder.glob("*.whl"):
        content = file.read_bytes()
        digest = sha256(content).hexdigest()
        if digest in expected:
            expected.remove(digest)
            yield file.name, content
    if expected:
        raise ValueError("missing or modified board dependencies")


def install(send_sdk, full_sdk=False):
    payload = deployment_package(full_sdk)
    source, ssh, env = connection()
    folder = LOCAL / "team"
    vault = TeamVault.local(folder)
    login = vault and vault.read()
    if not login:
        raise ValueError("save the team login first")
    bot = load_bot(folder / BOT.name)
    config = {k: bot[k] for k in ("open_id", "chat_id", "tenant_key", "max_event_age_ms")}
    config.update(app_id=login.app_id, secret=login.secret, source_id=source)
    data = BytesIO()
    with ZipFile(data, "w") as z:
        z.writestr("app.zip", payload)
        z.writestr("settings.json", json.dumps(config))
        if send_sdk:
            for name, content in sdk_wheels(LOCAL / "board-wheels"):
                z.writestr("sdk/" + name, content)
    send(ssh, env, (ROOT / "board/edge/install.py").read_text("utf-8"), data.getvalue())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install-with-team-login", action="store_true")
    action.add_argument("--update-app", action="store_true")
    action.add_argument("--install-features", action="store_true")
    parser.add_argument("--include-sdk", action="store_true")
    session = parser.add_mutually_exclusive_group()
    session.add_argument("--map-demo", action="store_true", help="provision per-photo MAP on tmpfs until reboot")
    session.add_argument("--map-persist", action="store_true",
                         help="save personal MAP key in /root/.spiderman-edge/map_key.json, kept across reboot")
    session.add_argument("--reuse-map-session", action="store_true",
                         help="convert a valid temporary MAP key to per-photo use until reboot (no local quota)")
    parser.add_argument("--lan-demo", action="store_true", help="include temporary plaintext private Wi-Fi demo for staged scenes")
    parser.add_argument("--full-sdk", action="store_true", help="use the unmodified board SDK")
    args = parser.parse_args()
    if (args.lan_demo or args.map_demo or args.map_persist or args.reuse_map_session) and not args.update_app:
        parser.error("demo options require --update-app")
    if args.install_features:
        install_features()
    elif args.update_app:
        if args.include_sdk:
            parser.error("code-only updates cannot change dependencies")
        update(args.full_sdk, lan_demo=args.lan_demo, map_demo=args.map_demo,
               reuse_map_session=args.reuse_map_session, map_persist=args.map_persist)
    else:
        install(args.include_sdk, args.full_sdk)
    print("工作室巡隙智检已安装，请从板端首页打开。")

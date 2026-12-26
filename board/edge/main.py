"""MaixCAM2 menu entry. Start disarmed, hold the touch screen to exit."""
import json
import os
from pathlib import Path
import signal
import sys
import time


HOME = Path("/root/.spiderman-edge")
APP = Path(__file__).resolve().parent


def settings(folder):
    path = folder / "settings.json"
    for p in (folder, path):
        if p.is_symlink() or p.stat().st_uid != 0 or p.stat().st_mode & 0o077:
            raise PermissionError("unsafe edge configuration")
    return json.loads(path.read_text("utf-8"))


def configure_tls():
    # On MaixCAM2, importing maix first loads an OpenSSL build with no
    # usable default CA directory. Requests already uses certifi, but the
    # SDK's asyncio WebSocket relies on OpenSSL's default trust paths.
    import certifi
    import ssl

    bundle = certifi.where()
    os.environ["SSL_CERT_FILE"] = bundle
    context = ssl.create_default_context()
    if not context.get_ca_certs() or not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise RuntimeError("TLS trust store unavailable")


def run():
    from maix import app, camera, display, image, touchscreen, nn
    from detectors import Detectors
    from live import Audio, Live
    from announcer import Announcer
    from lan_voice import H5Signer
    from map_session import MapSession
    from command_agent import CommandAgent
    from incident_archive import IncidentArchive
    from camera_watch import camera_only, now_ms, read_sample
    from service import Commands, Link, Monitor
    from security_console import SecurityConsole
    from telemetry import Metrics
    from web_server import WebCenter
    from exclusive import busy, BUSY
    from panel import Panel
    from permissions import Access
    from auto_grants import AutoGrants

    metrics = Metrics()
    configure_tls()
    config = settings(HOME)
    commands = Commands(config, HOME / "seen.sqlite", now_ms())
    panel = Panel(display.Display(), image)
    touch = touchscreen.TouchScreen()
    link = Link(config["chat_id"])
    security_console = SecurityConsole(
        link.send,
        data_dir=HOME / "security-lan",
        wall_clock=now_ms,
    )
    link.security_console = security_console
    web = None
    try:
        web = WebCenter.from_config(config, HOME, static_dir=APP)
    except Exception:
        web = None
        metrics.count("web_config_unavailable")
    access = Access(HOME, config)
    auto_grants = AutoGrants(HOME, config)
    audio = Audio(volume_path=HOME / "audio_volume.txt")
    announcer = Announcer(audio)
    persistent_map = HOME / "map_key.json"
    map_model = (MapSession(access.binding, path=persistent_map)
                 if persistent_map.is_file() else MapSession(access.binding))
    link.agent = CommandAgent(map_model)
    security_console.model = map_model
    archive = IncidentArchive(HOME, access.binding)

    def live_factory(notify, *, purpose="video", flags="V"):
        return Live(notify, audio, purpose=purpose, flags=flags)

    monitor = Monitor(config["source_id"], lambda: camera_only(camera),
                      lambda cam, source: read_sample(cam, source, monitor.detectors), link.send,
                      session_for=lambda profile: camera_only(
                          camera, profile, image.Format.FMT_YVU420SP),
                      read_for=lambda cam, source, profile: read_sample(
                          cam, source, monitor.detectors, profile),
                      photo=link.photo, live_factory=live_factory, menu=link.send, access=access,
                      auto_grants=auto_grants,
                      inspection_model=map_model, auto_model=map_model,
                      announcer=announcer, notice=link.notice, wall_clock=now_ms,
                      lease=lambda: busy(BUSY), web=web, online=lambda: link.connected(),
                      photo_status=lambda: dict(link.last_photo), metrics=metrics,
                      signer=H5Signer(config), archive=archive,
                      security_console=security_console)
    reason = None
    try:
        panel.show(link, monitor)
        link.start(config)
        if web is not None:
            try:
                web.start()
                metrics.mark("web_ready")
            except Exception:
                try:
                    web.stop()
                except Exception:
                    pass
                web = None
                monitor.web = None
                metrics.count("web_start_failed")
        metrics.mark("link_started")
        # Keep Maix calls on the main thread. No command runs before NPU warmup.
        start = time.monotonic()
        monitor.detectors = Detectors(HOME, nn, image)
        npu_ms = round((time.monotonic() - start) * 1000)
        metrics.mark("npu_ready")
        marked_sdk = marked_online = False
        while not app.need_exit():
            if panel.touch(monitor, touch.read(), time.monotonic()):
                break
            link.poll(commands, monitor, now_ms())
            if not marked_sdk and link.sdk_ms is not None:
                metrics.mark("feishu_sdk", at=link.started + link.sdk_ms / 1000)
                marked_sdk = True
            if not marked_online and link.online_ms is not None:
                metrics.mark("feishu_online", at=link.started + link.online_ms / 1000)
                marked_online = True
            monitor.step(now_ms)
            if reason != link.reason:
                reason = link.reason
                (HOME / "status.txt").write_text(reason, "ascii")
                if reason == "online":
                    (HOME / "startup.json").write_text(json.dumps(
                        dict(npu_ms=npu_ms, sdk_ms=link.sdk_ms, online_ms=link.online_ms)), "ascii")
            panel.show(link, monitor)
            time.sleep(.09 if monitor.watch else .06)
    finally:
        monitor.close()
        security_console.close()
        if web is not None:
            try:
                web.stop()
            except Exception:
                pass
        commands.db.close()
        metrics.write(HOME / "metrics.json")


def quit_app(*_):
    raise SystemExit


if __name__ == "__main__":
    import fcntl
    os.umask(0o077)
    sys.path[:0] = [str(APP), str(APP / "edge-im.zip"), str(HOME / "sdk-1.9.0")]
    signal.signal(signal.SIGTERM, quit_app)
    signal.signal(signal.SIGHUP, quit_app)
    with (HOME / "running.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            run()
        except Exception as exc:
            # Do not write a traceback, identifiers, incoming messages or keys.
            (HOME / "error.txt").write_text(type(exc).__name__ + "\n", "ascii")
            raise SystemExit(1) from None

"""MaixCAM2 menu entry. Start disarmed, hold the touch screen to exit."""
import json
import gc
import os
from pathlib import Path
import re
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


def report_link(link, npu_ms, metrics):
    """Diagnostic files are optional even when the network is flapping."""
    reason = link.reason
    try:
        (HOME / "status.txt").write_text(reason, "ascii")
        if reason == "online":
            (HOME / "startup.json").write_text(json.dumps(
                dict(npu_ms=npu_ms, sdk_ms=link.sdk_ms, online_ms=link.online_ms)), "ascii")
    except OSError:
        metrics.count("link_status_write_failed")
    return reason


def run():
    started = time.monotonic()
    # Draw a useful first frame with only the display dependencies loaded.
    # The full monitor, SDK client and voice runtime are prepared afterwards.
    from maix import app, display, image, touchscreen
    from startup_panel import StartupPanel
    from telemetry import Metrics

    metrics = Metrics(started=started)
    metrics.mark("app_entry", at=started)
    screen = display.Display()
    metrics.mark("display_ready")
    boot_panel = StartupPanel(screen, image)
    boot_panel.show("正在加载值守组件")
    metrics.mark("first_frame")
    touch = touchscreen.TouchScreen()
    metrics.mark("touch_ready")
    def leaving():
        return app.need_exit() or boot_panel.poll_exit(touch, time.monotonic())

    if leaving():
        return
    metrics.mark("touch_polled")

    from maix import audio as maix_audio, camera, nn
    import speech_session
    from detectors import Detectors
    from live import Audio, Live
    from announcer import Announcer
    from lan_voice import H5Signer
    from map_session import MapSession
    from command_agent import CommandAgent
    from incident_archive import IncidentArchive
    from camera_watch import camera_only, now_ms, read_sample
    if leaving():
        return
    from service import Commands, Link, Monitor
    from security_console import SecurityConsole
    from web_server import WebCenter
    from exclusive import busy, BUSY
    from panel import Panel
    from permissions import Access
    from wake_access import WakeAccess
    from speech_wake import MaixSpeechRuntime, SpeechConfig
    from wake_reply import ReplyPlayer
    from recording_backend import MaixRecordingBackend
    from auto_grants import AutoGrants
    from ui_preferences import UiPreferences
    from o5_session import OfficialVoiceSession
    from o5_tools import LiveStudioReader

    metrics.mark("modules_ready")
    if leaving():
        return
    boot_panel.show("正在准备隐私设置" if boot_panel.privacy else "正在准备安全连接")
    configure_tls()
    config = settings(HOME)
    if leaving():
        return
    metrics.mark("config_ready")
    commands = Commands(config, HOME / "seen.sqlite", now_ms())
    link = Link(config["chat_id"], metrics=metrics)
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
    wake_access = WakeAccess(HOME, access.binding)
    ui_preferences = UiPreferences(HOME)
    audio = Audio(volume_path=HOME / "audio_volume.txt")
    wake_runtime = MaixSpeechRuntime(
        nn,
        reply=ReplyPlayer(audio),
        app_module=app,
        audio_module=maix_audio,
        sensevoice_module=speech_session,
        config=SpeechConfig(record_ms=6_000),
        private_worker=True,
        isolated_kws=True,
    )
    auto_grants = AutoGrants(HOME, config)
    announcer = Announcer(audio)
    persistent_map = HOME / "map_key.json"
    map_model = (MapSession(access.binding, path=persistent_map)
                 if persistent_map.is_file() else MapSession(access.binding))
    link.agent = CommandAgent(map_model)
    security_console.model = map_model
    archive = IncidentArchive(HOME, access.binding)
    metrics.mark("resources_ready")

    def live_factory(notify, *, purpose="video", flags="V"):
        return Live(notify, audio, purpose=purpose, flags=flags)

    def release_wake_vision():
        monitor.detectors = None
        gc.collect()

    def restore_wake_vision():
        if monitor.detectors is None:
            monitor.detectors = Detectors(HOME, nn, image)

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
                      recording_backend=MaixRecordingBackend(lease=lambda: busy(BUSY)),
                      recording_upload=link.video, recording_chat=link.chat,
                      security_console=security_console,
                      wake_runtime=wake_runtime, wake_access=wake_access,
                      wake_vision_release=release_wake_vision,
                      wake_vision_restore=restore_wake_vision,
                      language_model=map_model)

    def official_memory_ok():
        try:
            available = None
            with open("/proc/meminfo", "rb") as handle:
                for line in handle:
                    if line.startswith(b"MemAvailable:"):
                        available = int(line.split()[1]) // 1024
                        break
            if available is None:
                return False
            cmm = None
            with open("/proc/ax_proc/mem_cmm_info", "rb") as handle:
                for line in handle:
                    match = re.search(rb"remain=(\d+)KB", line)
                    if match:
                        cmm = int(match.group(1)) // 1024
                        break
            return available >= 160 and cmm is not None and cmm >= 200
        except (OSError, ValueError):
            return False

    official_reader = LiveStudioReader(
        HOME,
        access.binding,
        config["source_id"],
        monitor.tool_snapshot,
    )
    monitor.official_voice = OfficialVoiceSession(
        HOME,
        snapshot=monitor.tool_snapshot,
        permitted=lambda: bool(
            not monitor.private
            and not monitor.fault
            and not access.error
            and link.connected()
            and monitor.lease_owner is not None
        ),
        memory_ok=official_memory_ok,
        reader=official_reader,
        metrics=metrics,
    )
    if not monitor.official_voice.recover_stale():
        monitor.fault = True
        monitor.problem = "旧语音资源清理异常，请到现场检查"
    metrics.mark("monitor_ready")

    def make_panel():
        if os.environ.get("SPIDERMAN_EDGE_LEGACY_UI") == "1":
            return Panel(screen, image)
        try:
            from pet_panel import PetPanel
            return PetPanel(screen, image, asset_dir=APP,
                            animation_enabled=ui_preferences.animation,
                            save_animation=ui_preferences.save)
        except Exception:
            # The tested legacy panel remains available if the richer UI
            # cannot be imported or its optional artwork is unavailable.
            metrics.count("pet_ui_fallback")
            return Panel(screen, image)

    def render(current):
        try:
            current.show(link, monitor, time.monotonic())
        except Exception:
            if type(current) is Panel:
                raise
            metrics.count("pet_render_fallback")
            # Ignore any finger already on the screen until it is released.
            current = Panel(screen, image)
            current.down = (None, time.monotonic())
            current.show(link, monitor)
        return current

    reason = None
    try:
        if leaving():
            return
        if boot_panel.privacy and not monitor.private:
            monitor.local_privacy()
        boot_panel.show("隐私模式" if monitor.private else "正在连接飞书")
        link.start(config)
        metrics.mark("link_started")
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
        # Keep Maix calls on the main thread. No command runs before NPU warmup.
        if leaving():
            return
        start = time.monotonic()
        monitor.detectors = Detectors(HOME, nn, image)
        npu_ms = round((time.monotonic() - start) * 1000)
        metrics.mark("npu_ready")
        panel = make_panel()
        if leaving():
            return
        if boot_panel.privacy and not monitor.private:
            monitor.local_privacy()
        panel.down = ("exit", boot_panel._down) if boot_panel._down is not None else (None, time.monotonic())
        del boot_panel
        panel = render(panel)
        metrics.mark("ui_ready")
        marked_sdk = marked_online = False
        while not app.need_exit():
            now = time.monotonic()
            point = touch.read()
            if point is None:
                point = (0, 0, False)
            was_down = panel.down is not None
            if panel.touch(monitor, point, now):
                break
            # Draw local UI feedback before waiting on Feishu or monitor work.
            if (point[2] and not was_down
                    or was_down and (not point[2] or panel.down is None)):
                panel = render(panel)
            link.poll(commands, monitor, now_ms())
            if not marked_sdk and link.sdk_ms is not None:
                metrics.mark("feishu_sdk", at=link.started + link.sdk_ms / 1000)
                marked_sdk = True
            if not marked_online and link.online_ms is not None:
                metrics.mark("feishu_online", at=link.started + link.online_ms / 1000)
                marked_online = True
            if link.connected() and "query_ready" not in metrics.stages:
                metrics.mark("query_ready")
            monitor.step(now_ms)
            metrics.sample_resources()
            if reason != link.reason:
                reason = report_link(link, npu_ms, metrics)
            panel = render(panel)
            if monitor._wake_started and "wake_ready" not in metrics.stages and monitor.wake_view()["state"] == "idle":
                metrics.mark("wake_ready")
            time.sleep(.05 if monitor.watch else .04)
    finally:
        monitor.close()
        security_console.close()
        if web is not None:
            try:
                web.stop()
            except Exception:
                pass
        commands.flush_audio()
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

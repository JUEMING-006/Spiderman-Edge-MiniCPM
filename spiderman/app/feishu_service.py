"""One private Feishu chat, one lamp case and a bounded serial worker."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
import os
import re
import secrets
import sys
from threading import BoundedSemaphore, Event, Thread
from uuid import uuid4

from .controller import now_ms
from .desktop_start import receiver_lock
from .lamp_chat import LampChat
from .lamp_host import build_inspector, load_config, preflight
from .workflow import SqliteWorkflowStore, Workflow
from ..agent.minicpm import MiniCPM
from ..device_adapter.pineacam import PineaCAM, SSHCapture
from ..notifications.feishu import Scope
from ..notifications.feishu_input import decode_payload, parse_message, private_text


_FIELDS = {"tenant_key", "open_id", "chat_id", "case_id"}
_EXAMPLES = {"fixture-tenant", "ou_fixture", "oc_fixture", "example-case"}


def load_bot(path):
    return validate_bot(decode_payload(path.read_bytes()))


def validate_bot(data):
    if set(data) != _FIELDS | {"version", "max_event_age_ms"} or data["version"] != "1":
        raise ValueError("expected v1 private chat settings without additional fields")
    for name in _FIELDS:
        if not isinstance(data[name], str) or not re.fullmatch("[A-Za-z0-9_-]{1,80}", data[name]):
            raise ValueError("invalid " + name)
    if not data["open_id"].startswith("ou_") or not data["chat_id"].startswith("oc_"):
        raise ValueError("expected open_id and chat_id for the authorized private chat")
    if type(data["max_event_age_ms"]) is not int or data["max_event_age_ms"] <= 0:
        raise ValueError("max_event_age_ms must be a positive integer")
    return data


def _binding(bot, app_id, inspector):
    scope = Scope(bot["open_id"], bot["chat_id"], "p2p", inspector.config.scene_id, bot["case_id"])
    return dict(app_id=app_id, tenant_key=bot["tenant_key"], scope=scope, max_age_ms=bot["max_event_age_ms"])


class Pairing:
    """One local challenge for a new private chat. Never log incoming text."""

    def __init__(self, path):
        self.path = path
        self.code = "配对 " + secrets.token_hex(6)
        self.started = now_ms()

    def match(self, payload, app_id, inspector):
        now = now_ms()
        if not self.code or not self.started <= now < self.started + 900_000:
            return None
        try:
            event = payload["event"]
            bot = validate_bot(dict(
                version="1", tenant_key=payload["header"]["tenant_key"],
                open_id=event["sender"]["sender_id"]["open_id"],
                chat_id=event["message"]["chat_id"], case_id="lamp-" + uuid4().hex[:12],
                max_event_age_ms=30_000))
            binding = _binding(bot, app_id, inspector)
            _, created, text = private_text(payload, now_ms=now, **binding)
        except (KeyError, TypeError, ValueError, PermissionError):
            return None
        if (created < self.started or text != self.code or _EXAMPLES.intersection(bot.values())):
            return None
        self.code = None
        return bot, binding


def _bind(flow, inspector, app_id, tenant, scope, host):
    """Never reuse a case for a different operator, deployment or model."""
    db = flow.store.db.connection
    identity = [app_id, tenant, scope.chat_id, scope.actor, host]
    fingerprint = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    owner = sha256(json.dumps([app_id, tenant]).encode()).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS bot_owner (id INTEGER PRIMARY KEY, identity TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO bot_owner VALUES (1,?)", (owner,))
        if db.execute("SELECT identity FROM bot_owner WHERE id=1").fetchone()[0] != owner:
            raise ValueError("use a separate database for a different application or tenant")
        db.execute("CREATE TABLE IF NOT EXISTS bot_bindings (case_id TEXT PRIMARY KEY, identity TEXT)")
        existing = db.execute("SELECT identity FROM bot_bindings WHERE case_id=?", (scope.case_id,)).fetchone()
        if existing is None:
            if db.execute("SELECT 1 FROM workflows WHERE case_id=?", (scope.case_id,)).fetchone():
                raise ValueError("cannot adopt an unrelated workflow")
            db.execute("INSERT INTO bot_bindings VALUES (?,?)", (scope.case_id, fingerprint))
        elif existing[0] != fingerprint:
            raise ValueError("private chat or lamp settings changed for this case")
    if not db.execute("SELECT 1 FROM workflows WHERE case_id=?", (scope.case_id,)).fetchone():
        flow.create(scope.case_id, inspector.config)


def _listen(database, host, inspector, app_id, secret, commands, binding, pairing=None,
            on_bound=None, watch=None, *, watch_cards=False, watch_photos=False,
            on_status=None, voice_player=None):
    from ..notifications.feishu_sdk import run_bot

    # The SDK callback must not block on the camera or MAP. SQLite objects
    # are opened, used and closed on the same worker thread.
    slots = BoundedSemaphore(8)
    stopping = Event()
    chat = None
    output = None
    paired_at = None
    bridge = None
    timer = None
    inbox = None

    def open_chat(output):
        nonlocal inbox
        store = SqliteWorkflowStore(database)
        try:
            flow = Workflow(store)
            _bind(flow, inspector, app_id, binding["tenant_key"], binding["scope"], host)
            if watch:
                store.close()
                return None
            if voice_player is not None:
                from .voice import VoiceInbox
                inbox = VoiceInbox(store.db.connection, binding, output, voice_player,
                                   stopping=stopping.is_set)
            return LampChat(flow, inspector, output, **binding, commands=commands, mode="live")
        except BaseException:
            store.close()
            raise

    def audio_event(payload):
        return (inbox is not None and payload.get("event", {}).get("message", {}).get("message_type") == "audio")

    def process(payload):
        try:
            if stopping.is_set():
                return
            if audio_event(payload):
                status = inbox.receive(payload)
                if status:
                    print("Feishu voice", status, flush=True)
                return
            if bridge:
                status = bridge.receive(payload)
                if status:
                    print("Feishu watch reply", status, flush=True)
                return
            result = chat.handle_verified(payload)
            if result:
                statuses = [reply["platform"] for reply in result["replies"]]
                print("Feishu reply", result["command"], ",".join(statuses), flush=True)
        except (PermissionError, ValueError):
            print("Feishu command rejected or expired", file=sys.stderr)
        except Exception:
            # Worker exceptions otherwise remain on an unobserved Future.
            print("Feishu command failed. Check local workflow before retrying.", file=sys.stderr)
        finally:
            slots.release()

    def accept(payload):
        nonlocal binding, chat, paired_at
        if binding is None:
            match = pairing.match(payload, app_id, inspector)
            if match is None:
                return
            bot, binding = match
            try:
                chat = worker.submit(open_chat, output).result()
                with pairing.path.open("x", encoding="utf-8") as stream:
                    json.dump(bot, stream, indent=2)
                paired_at = now_ms()
            except Exception:
                if chat is not None:
                    worker.submit(chat.flow.store.close).result()
                    chat = None
                print("配对失败，请检查本地配置和数据库后重新启动。", flush=True)
                return
            print("私聊已绑定。请在同一会话发送「状态」测试。", flush=True)
            return
        # Filter before queueing. LampChat checks freshness again after waiting.
        try:
            if audio_event(payload):
                inbox.parse(payload)
            elif bridge:
                bridge.parse(payload)
            else:
                event = parse_message(payload, now_ms=now_ms(), **binding)
                if chat is None or event.command not in commands:
                    return
                if paired_at is not None and event.created_at_ms < paired_at:
                    return
        except (ValueError, PermissionError):
            return
        if not slots.acquire(blocking=False):
            raise RuntimeError("Feishu worker busy")
        worker.submit(process, payload)

    def notify():
        if stopping.is_set():
            return
        if on_status:
            on_status(output.is_connected(), bridge.phase() if bridge else "")
        if bridge:
            status = bridge.notify()
            if status:
                print("Feishu watch alert", status, flush=True)

    def pump():
        while not stopping.wait(.5):
            try:
                worker.submit(notify).result()
            except Exception:
                print("Watch notification unavailable. Check local records.", file=sys.stderr)

    def ready(adapter):
        nonlocal chat, output, bridge, timer
        output = adapter
        if pairing is None:
            chat = worker.submit(open_chat, output).result()
            if watch:
                from .watch_chat import WatchChat
                path, replay = watch
                bridge = worker.submit(WatchChat, path, replay, output, binding,
                                       cards=watch_cards, photos=watch_photos,
                                       source=None if replay else host["source_id"]).result()
            if on_bound:
                on_bound()
        else:
            print("请在 15 分钟内私聊机器人发送以下整行文字，勿分享配对码。", flush=True)
            print(pairing.code, flush=True)
        if watch or on_status:
            timer = Thread(target=pump, daemon=True)
            timer.start()

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            run_bot(app_id, secret, accept, ready)
        except BaseException:
            # Finish the in-flight operation, but never start another after Ctrl+C.
            stopping.set()
            raise
        finally:
            if timer:
                stopping.set()
                timer.join()
            if bridge:
                worker.submit(bridge.close).result()
            if chat is not None:
                worker.submit(chat.flow.store.close).result()


def run_service(host_path, bot_path, database, *, serve=False, allow_capture=False,
                allow_map=False, allow_photo=False):
    host = load_config(host_path)
    bot = load_bot(bot_path)
    if allow_capture != (allow_map or allow_photo):
        raise ValueError("pair --allow-capture with --allow-map and/or --allow-photo")
    return start_service(host, bot, database, serve=serve, allow_map=allow_map, allow_photo=allow_photo)


def start_service(host, bot, database, *, serve, allow_map, allow_photo,
                  pairing=None, capture=None, on_bound=None, watch=None,
                  watch_cards=False, watch_photos=False, on_status=None, login=None, map_key=None,
                  voice_player=None):
    if (bot is None) != (pairing is not None):
        raise ValueError("expected a private chat binding or pairing challenge")
    allow_capture = allow_photo or allow_map
    commands = {"状态"}
    if voice_player is not None:
        if not bot or watch or allow_capture or capture is not None or on_bound is not None:
            raise ValueError("voice needs an existing binding and an idle camera")
        if not callable(voice_player):
            raise ValueError("invalid voice player")
    if (watch_cards or watch_photos) and not watch:
        raise ValueError("watch options require an active watch binding")
    if watch:
        from .watch_chat import COMMANDS
        if not bot or allow_capture or capture is not None or on_bound is not None:
            raise ValueError("watch requires a paired service without lamp capture")
        commands = COMMANDS.copy()
        if watch_photos:
            from .watch_photo import PHOTO_COMMANDS
            commands.update(PHOTO_COMMANDS)
    if allow_photo:
        commands.add("拍照")
    if allow_map:
        commands.update(("检查", "接手", "处理完成", "复查"))
    app_id = login.app_id if login else os.environ.get("FEISHU_APP_ID", "").strip()
    secret = login.secret if login else os.environ.get("FEISHU_APP_SECRET", "").strip()
    try:
        sdk_ok = version("lark-oapi") == "1.9.0"
    except PackageNotFoundError:
        sdk_ok = False
    flags = preflight(host)
    flags.update(sdk_installed=sdk_ok, app_id_present=bool(app_id), app_secret_present=bool(secret),
                 commands=sorted(commands), voice_enabled=voice_player is not None, connection_requested=False,
                 uses_example_values=flags["uses_example_values"] or bool(_EXAMPLES.intersection((bot or {}).values())))
    if not serve:
        return flags
    if flags["uses_example_values"] or (bot and bot["case_id"].startswith("chat-demo-")):
        raise ValueError("replace all example bindings before connecting")
    if not sdk_ok:
        raise ValueError("install requirements-feishu.txt for the optional bot")
    if not re.fullmatch("cli_[A-Za-z0-9_-]+", app_id) or not secret or not secret.isprintable():
        raise ValueError("configure FEISHU_APP_ID and FEISHU_APP_SECRET locally")
    if voice_player is not None:
        try:
            import av
        except ImportError:
            raise ValueError("install requirements-media.txt for voice") from None
        if not flags["ssh_installed"]:
            raise ValueError("SSH is required for voice")
    if allow_capture and capture is None and not flags["ssh_installed"]:
        raise ValueError("SSH is required for capture")
    camera = PineaCAM(host["source_id"], capture if capture is not None else SSHCapture(host["ssh_host"]))
    model = MiniCPM.from_map(model_id=host["model_id"], key=map_key) if allow_map else None
    inspector = build_inspector(host, camera, model)
    binding = _binding(bot, app_id, inspector) if bot else None
    try:
        with receiver_lock(app_id):
            _listen(database, host, inspector, app_id, secret, commands, binding, pairing, on_bound, watch,
                    watch_cards=watch_cards, watch_photos=watch_photos, on_status=on_status,
                    voice_player=voice_player)
    except KeyboardInterrupt:
        pass
    return {"mode": "stopped"}

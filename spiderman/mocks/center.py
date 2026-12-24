"""Single synthetic source and bound chat. No access to real settings or transports."""
import base64
from dataclasses import asdict, dataclass
from collections import deque
from io import BytesIO
import json
import secrets
import time
from types import SimpleNamespace
from uuid import uuid4

from PIL import Image, ImageStat

from board.edge.service import Menu
from ..app.heartbeat import Monitor
from ..agent.minicpm import MiniCPM
from ..app.center_settings import Alerts, Preferences, save_settings
from ..app.watch_zones import Assessment, assess, load_zones, mask, parse_zones
from ..app.watch import NAMES, Watch, WatchError
from ..app.watch_chat import WatchChat
from ..notifications.feishu_output import FeishuOutput
from ..notifications.feishu_scope import Scope
from ..notifications.watch_card import private_control
from .studio import scene


SOURCE = "replay-center"
KINDS = ("normal", "cover", "up", "down", "window", "person", "smoke", "fire")
# Ground truth for the generated scene, in percent of the fixture frame.
BOXES = {"person": [(7, 30, 34, 100), (50, 30, 78, 100)], "window": [(0, 0, 20, 40)],
         "fire": [(75, 52, 92, 82)], "smoke": [(72, 12, 95, 85)]}
CUES = {"window": "reflection", "cover": "blocked", "fire": "flame", "smoke": "smoke",
        "up": "bright", "down": "dark"}
SCOPE = Scope("ou_fixture", "oc_fixture", "p2p", "studio", "rehearsal")
BINDING = dict(scope=SCOPE, tenant_key="fixture", app_id="cli_fixture", max_age_ms=30000)


def image_url(jpeg):
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


def encode(image, quality=87):
    buf = BytesIO()
    image.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


@dataclass
class Evidence:
    identity: tuple
    assessment: Assessment
    fixture: str
    masked: bool
    note: str = ""


def simulate_observation(jpeg, fixture):
    # Exercise the real adapter, with a deterministic in-memory response only.
    def transport(payload):
        reply = dict(target="watch-scene", state=CUES.get(fixture, "uncertain"))
        choice = dict(finish_reason="stop", message=dict(content=json.dumps(reply)))
        return dict(model=payload["model"], choices=[choice])

    return MiniCPM(model_id="fixture-watch", transport=transport).inspect_watch(jpeg)


class Studio:
    def __init__(self, clock=time.monotonic, *, seed=False, settings_path=None):
        self.clock = clock
        self.settings_path = settings_path
        self.prefs = Preferences.load(settings_path)
        self.zone_path = settings_path.with_suffix(".zones.json") if settings_path else None
        self.zones = load_zones(self.zone_path)
        self.evidence = {}
        self.last_person = None
        self.alerts = Alerts()
        self.decisions = {}
        self.reviewed = {}
        self.begin = clock()
        self.wall = time.time_ns() // 1_000_000
        self.offset = -780000 if seed else 0
        self.online = self.armed = True
        self.kind = "normal"
        self.watch = Watch(SOURCE)
        self.watch.reference = (150, 3, .1)
        self.heartbeat = Monitor()
        self.notices = deque(maxlen=12)
        self.cards = {}
        self.thumbnails = {}
        self.key = secrets.token_urlsafe(16)
        self.photo = None
        self.output = FeishuOutput(self.deliver)
        self.chat = WatchChat(":memory:", True, self.output, BINDING, clock=self.now,
                              cards=True, source=SOURCE)
        self.history = self.chat.history
        self.pulse()
        if seed:
            # Place three synthetic alerts on the rehearsal timeline before entry.
            for kind, offset in (("person", -780000), ("up", -320000), ("cover", -46000),
                                 ("normal", 0)):
                self.offset = offset
                self.change(kind)
            # Historical examples must not suppress the first operator-triggered alert.
            self.alerts = Alerts()

    def now(self):
        return self.wall + int((self.clock()-self.begin)*1000) + self.offset

    def deliver(self, path, payload):
        if "image" in payload:
            self.photo = payload["image"]
            return {"code": 0, "data": {"image_key": "local_image"}}
        if payload["receive_id"] != SCOPE.chat_id:
            raise PermissionError
        mid = "om_" + uuid4().hex
        content = json.loads(payload["content"])
        if payload["msg_type"] == "interactive":
            buttons = content["elements"][1]["actions"]
            code = buttons[0]["value"]["code"]
            self.cards[code] = (mid, buttons)
            row = self.event(code)
            kind = row["kind"]
            risk = self.evidence[code].assessment
            decision = "区域忽略" if risk.muted else self.alerts.decide(
                SOURCE, kind, row["at"], self.prefs, urgent=risk.level == "紧急")
            self.decisions[code] = decision
            if decision == "已提醒":
                self.notice(risk.level+" · "+NAMES[kind], code)
        elif payload["msg_type"] == "text":
            self.notice(content["text"])
        else:
            self.notice("【模拟回放】已接收新照片")
        return {"code": 0, "data": {"message_id": mid, "chat_id": SCOPE.chat_id}}

    def notice(self, text, code=None):
        self.notices.appendleft(dict(text=text, at=self.now(), code=code))

    def configure(self, data):
        prefs = Preferences.parse(data)
        prefs.save(self.settings_path)
        self.prefs = prefs
        self.key = secrets.token_urlsafe(16)

    def set_zones(self, items):
        zones = parse_zones(items)
        added = [z for z in zones if z.kind == "privacy" and z not in self.zones]
        # Also redact both sides of existing comparisons in the in-memory rehearsal.
        # Removing a mask later must never reveal pixels already redacted.
        thumbs = {}
        with self.history.db as db:
            if added:
                for item in self.history.recent():
                    row = self.history.get(item["id"])
                    original = mask(Image.open(BytesIO(row["jpeg"])), added)
                    after = row["new_jpeg"]
                    if after:
                        after = encode(mask(Image.open(BytesIO(after)), added))
                    thumbs[row["code"]] = image_url(encode(original.resize((168, 126)), 82))
                    db.execute("UPDATE events SET jpeg=?, new_jpeg=? WHERE id=?",
                               (encode(original), after, row["id"]))
            save_settings(self.zone_path, {"zones": [asdict(z) for z in zones]})
        for code in thumbs:
            self.evidence[code].masked = True
            self.evidence[code].note = ""
        self.thumbnails.update(thumbs)
        self.zones = zones
        self.photo = None
        self.key = secrets.token_urlsafe(16)

    def pulse(self):
        if not self.online:
            return
        now = self.now()
        if self.heartbeat.last is None or now > self.heartbeat.last:
            change = self.heartbeat.accept(dict(version="heartbeat-v1", sent=now,
                                                frame=now if self.armed else None), now)
            if change and change.startswith("心跳恢复"):
                self.notice("心跳恢复 · 已撤防，请重新开启值守")
        self.history.pulse(SOURCE, now, self.armed, 2 if self.kind=="person" else 0)

    def connection(self, online):
        if online == self.online:
            return
        if not online:
            self.pulse()
            self.offset += 31000  # advance only the fixture clock, never the access grant
            lost = self.heartbeat.tick(self.now())
            self.history.interrupt(self.now())
            self.chat.notify()
            self.notice(lost + " · 已撤防")
        self.online, self.armed, self.kind = online, False, "normal"
        self.last_person = None
        self.key = secrets.token_urlsafe(16)
        self.pulse()

    def video(self, seconds):
        return mask(scene(seconds, self.kind), self.zones) if self.online and self.armed else None

    def capture(self, *, thumbnail=False):
        at = self.now()
        image = self.video(self.clock()-self.begin)
        if image is None:
            raise WatchError("请先恢复连接并开启值守")
        small = encode(image.resize((168, 126)), 82) if thumbnail else None
        gray = image.convert("L")
        hist = gray.histogram()
        frame = SimpleNamespace(source_id=SOURCE, task_id=uuid4().hex, evidence_id=uuid4().hex,
                                observed_at_ms=at, jpeg=encode(image))
        return SimpleNamespace(frame=frame, mean=ImageStat.Stat(gray).mean[0],
                               dark=sum(hist[:26])*100/sum(hist), bright=sum(hist[230:])*100/sum(hist),
                               measured={"video_ms": at-self.chat.started},
                               thumbnail=image_url(small) if small else None)

    def change(self, kind):
        if kind not in KINDS or not self.online or not self.armed:
            raise WatchError("当前不能切换场景")
        if self.kind == kind:
            return
        self.kind = kind
        self.pulse()
        if kind == "normal":
            return
        sample = self.capture(thumbnail=True)
        event_kind = "up" if kind == "window" else kind
        f = sample.frame
        if kind == "person":
            self.last_person = f.observed_at_ms
        recent = self.last_person is not None and 0 <= f.observed_at_ms - self.last_person <= 60000
        risk = assess(event_kind, BOXES.get(kind, []), self.zones, recent_person=recent)
        self.history.add(self.watch, sample, [None]*2 if kind=="person" else [], [event_kind])
        rows = self.history.recent()
        code = rows[0]["code"]
        self.evidence[code] = Evidence((f.source_id, f.task_id, f.evidence_id, f.observed_at_ms),
                                       risk, kind, any(z.kind == "privacy" for z in self.zones))
        self.thumbnails[code] = sample.thumbnail
        self.chat.notify()
        if len(rows)>24:
            self.evidence.pop(rows[-1]["code"], None)
            self.decisions.pop(rows[-1]["code"], None)
            self.reviewed.pop(rows[-1]["code"], None)
            self.thumbnails.pop(rows[-1]["code"], None)
            self.cards.pop(rows[-1]["code"], None)
            self.history.delete(rows[-1]["id"])

    def menu(self):
        actions = ("查看现场", "拍照", "异常", "关闭值守") if self.armed else ("开启值守", "异常")
        if not self.prefs.photos:
            actions = tuple(c for c in actions if c != "拍照")
        if not self.online:
            actions = ("异常",)
        return Menu("模拟回放", actions, 0).card(self.key)

    def callback(self, mid, value):
        return dict(schema="2.0",
                    header=dict(event_type="card.action.trigger", event_id=uuid4().hex,
                                tenant_key="fixture", app_id="cli_fixture", create_time=self.now()),
                    event=dict(operator=dict(open_id=SCOPE.actor, tenant_key="fixture"),
                               context=dict(open_chat_id=SCOPE.chat_id, open_message_id=mid),
                               action=dict(tag="button", value=value)))

    def control(self, value):
        mid, _, command, code = private_control(self.callback("om_menu", value),
                                               now_ms=self.now(), **BINDING)
        offered = [b["value"] for row in self.menu()["elements"] if row["tag"]=="action"
                   for b in row["actions"]]
        if mid != "om_menu" or code != self.key or value not in offered:
            raise WatchError("菜单已更新，请刷新")
        if command in ("开启值守", "关闭值守"):
            self.armed = command == "开启值守"
            self.last_person = None
            self.kind = "normal"
            self.key = secrets.token_urlsafe(16)
            self.pulse()
        if command == "拍照":
            if self.kind == "person":
                raise WatchError("画面含人员候选，本次不回图")
            self.photo = None
            shot = self.capture().frame
            if self.output.send_photo(SCOPE.chat_id, shot.jpeg).status != "accepted":
                raise WatchError("模拟回图失败")
        return command

    def event(self, code):
        for item in self.history.recent():
            if item["code"] == code:
                return self.history.get(item["id"])
        raise WatchError("未找到事件")

    def blocked_reason(self, row, evidence):
        if row["private_frame"] or row["people"]:
            return "含人员候选，已停用模型复核"
        if evidence.masked:
            return "抓拍含隐私区，已停用模型复核"
        return ""

    def inspect(self, code):
        row = self.event(code)
        evidence = self.evidence[code]
        blocked = self.blocked_reason(row, evidence)
        if blocked:
            raise WatchError(blocked)
        if evidence.identity != (row["source"], row["task"], row["evidence"], row["at"]):
            raise WatchError("抓拍与事件不匹配")
        if not evidence.note:
            try:
                evidence.note = simulate_observation(row["jpeg"], evidence.fixture)
            except (ValueError, TimeoutError):
                raise WatchError("未取得有效观察，原提醒保留，请人工核对") from None

    def detail(self, code):
        row = self.event(code)
        evidence = self.evidence[code]
        risk = evidence.assessment
        return dict(code=code, kind=row["kind"], title=NAMES[row["kind"]], at=row["at"],
                    handled=row["handled"], compared=row["new_at"], review=row["review"],
                    reviewed=self.reviewed.get(code), comparison=row["comparison"],
                    priority=risk.level, alert=self.decisions[code],
                    reasons=risk.reasons, advice=risk.advice, observation=evidence.note,
                    blocked=self.blocked_reason(row, evidence),
                    original=image_url(row["jpeg"]),
                    after=image_url(row["new_jpeg"]) if row["new_at"] else None,
                    buttons=[b["value"] for b in self.cards[code][1]])

    def act(self, value):
        if not isinstance(value, dict):
            raise ValueError
        row = self.event(value.get("code"))
        mid, buttons = self.cards[row["code"]]
        if value not in [b["value"] for b in buttons] or row["new_at"]:
            raise WatchError("请使用该事件的有效按钮")
        if value["command"] == "申请复查" and (not row["handled"] or not self.online or not self.armed):
            raise WatchError("需先确认处理并保持原设备在线、已设防")
        self.pulse()
        self.chat.receive(self.callback(mid, value))
        return self.event(row["code"])["requested"]

    def compare(self, code, requested):
        row = self.event(code)
        if not requested or row["requested"] != requested or not self.armed:
            raise WatchError("复查已取消")
        sample = self.capture()
        finding = "疑似遮挡" if self.kind=="cover" else (
            f"亮度 {round(sample.mean)}，估计 {2 if self.kind=='person' else 0} 人")
        self.history.compare(row["id"], sample.frame, requested, self.now(), comparison=finding)
        self.chat.notify()

    def review(self, code, result):
        row = self.event(code)
        if not row["new_at"] or result not in ("已查看", "标为误报"):
            raise WatchError("请先取得复查对照")
        self.history.review(row["id"], result)
        self.reviewed[code] = self.now()

    def state(self):
        rows = [dict(code=r["code"], kind=r["kind"], title=NAMES[r["kind"]], at=r["at"],
                     priority=self.evidence[r["code"]].assessment.level, alert=self.decisions[r["code"]],
                     thumbnail=self.thumbnails[r["code"]],
                     phase=r["review"] if r["review"]!="待查看" else
                     "待核对" if r["new_at"] else "待复查" if r["handled"] else
                     "仅记录" if self.evidence[r["code"]].assessment.muted else "待处理")
                for r in self.history.recent()]
        return dict(online=self.online, armed=self.armed, kind=self.kind,
                    zones=[asdict(z) for z in self.zones],
                    preferences=asdict(self.prefs), heartbeat=self.heartbeat.last, source=SOURCE,
                    last=self.heartbeat.frame, menu=self.menu(), events=rows,
                    notices=list(self.notices))

"""Serial, opt-in, private Feishu access to one watch database."""
from datetime import datetime
from hashlib import sha256
import re
from uuid import uuid4

from . import watch_photo
from .controller import now_ms
from .watch import GUIDANCE, History, NAMES, PEOPLE_EVENTS, guidance
from ..notifications.feishu_input import private_text
from ..notifications.watch_card import private_action, watch_card


COMMANDS = {"状态", "值守状态", "异常", "查看异常", "确认处理", "申请复查"}


def stamp(at):
    return datetime.fromtimestamp(at/1000).strftime("%m-%d %H:%M:%S")


class WatchChat:
    def __init__(self, path, replay, output, binding, *, clock=now_ms, cards=False, photos=False, source=None):
        self.history = History(path, replay=replay)
        self.db = self.history.db
        self.output, self.binding, self.clock = output, binding, clock
        self.chat_id = binding["scope"].chat_id
        self.tag = "【模拟回放】" if replay else "【工作室值守】"
        self.prefix = "R" if replay else "W"
        self.cards = cards
        self.photos = photos
        self.owner = uuid4().hex
        self.connection = getattr(output, "disconnects", 0)
        self.source = source
        self.started = clock()
        # Existing records may be queried explicitly, never pushed on startup.
        self.floor = self.db.execute("SELECT coalesce(max(seq),0) FROM followup").fetchone()[0]
        self.gap_floor = self.db.execute("SELECT coalesce(max(seq),0) FROM watch_gaps").fetchone()[0]
        self.offline_since = self.stalled = None

    def close(self):
        if self.photos:
            watch_photo.discard(self.db, self.owner)
        self.db.close()

    def disconnected(self):
        return (getattr(self.output, "reconnecting", False) is True or
                getattr(self.output, "disconnects", 0) != self.connection)

    def parse(self, payload):
        if self.cards and self._callback(payload):
            mid, created, command, code = private_action(payload, now_ms=self.clock(), **self.binding)
        else:
            mid, created, text = private_text(payload, now_ms=self.clock(), **self.binding)
            command, _, code = text.strip().partition(" ")
        if (command not in COMMANDS and not (self.photos and command in watch_photo.PHOTO_COMMANDS)
                or created < self.started):
            raise ValueError("unknown or old watch command")
        code = code.strip()
        if code and not re.fullmatch(self.prefix + "[0-9a-f]{8}", code):
            raise ValueError("invalid or cross-mode event code")
        return mid, created, command, code

    @staticmethod
    def _callback(payload):
        return isinstance(payload, dict) and isinstance(payload.get("header"), dict) and (
            payload["header"].get("event_type") == "card.action.trigger")

    def _alert(self, row):
        body = self._summary(row)
        if self.cards and row["new_at"] is None:
            card = watch_card(self.tag + NAMES[row["kind"]], body, row["code"])
            receipt = self.output.send_card(self.chat_id, card)
            if receipt.status == "accepted":
                with self.db:
                    self.db.execute("""INSERT INTO watch_cards(message,event)
                        SELECT ?,event FROM followup WHERE code=?""",
                        (sha256(receipt.message_id.encode()).hexdigest(), row["code"]))
            if receipt.status != "failed":
                return receipt.status
        return self._send(body)

    def _send(self, body):
        return self.output.send_text(self.chat_id, self.tag + body).status

    def _state(self):
        state = self.db.execute("SELECT * FROM watch_state WHERE id=1").fetchone()
        if not state or not state["source"] or not 0 <= self.clock()-state["at"] < 3000:
            return None
        if state["source"].startswith("replay-") != self.history.replay:
            return None
        if self.source and state["source"] != self.source:
            return None
        return state

    def phase(self):
        state = self._state()
        if not state:
            return "待开始回放或回放已中断" if self.history.replay else "无新画面，请检查设备连接或开始预览"
        return "已设防" if state["armed"] else "待设防"

    def _summary(self, row):
        name = NAMES[row["kind"]]
        if row["kind"] in PEOPLE_EVENTS:
            name += f'，估计 {row["people"]} 人'
        if row["kind"] in ("fire", "smoke"):
            name = "优先核实 · " + name + "（视觉候选）"
        at = stamp(row["at"])
        action = f'确认处理 {row["code"]}'
        if row["new_at"] is not None:
            comparison = row["comparison"] or ""
            if comparison != "疑似遮挡" and not re.fullmatch(r"亮度 \d{1,3}，估计 \d{1,4} 人", comparison):
                comparison = "已取得对照帧"
            action = f"复查对照 · {comparison}。仍需在电脑人工核实。"
        elif row["requested"] and self.clock()-row["requested"] <= 10000:
            action = "已申请复查，等待后续画面"
        elif row["handled"]:
            action = f'已登记处理，可发送「申请复查 {row["code"]}」'
        else:
            action = f"处理后发送「{action}」"
        return f'{name} · {row["code"]}\n{at} · {row["review"]}\n{action}'

    def _reply(self, created, command, code):
        if command in ("状态", "值守状态"):
            state = self._state()
            if not state:
                summary = "回放未运行或中断" if self.history.replay else "无新画面，无法确认现场"
            elif not state["armed"]:
                summary = "预览或校准中，尚未设防"
            else:
                count = state["people"]
                summary = "画面疑似被挡，人数未知" if count < 0 else f"已设防，估计 {count} 人"
            return summary + "。发送「异常」查看最近记录。"
        base = """SELECT code,id,kind,at,people,review,source,handled,requested,new_at,comparison,finding,
                  EXISTS(SELECT 1 FROM watch_private WHERE event=id) AS private_frame
                  FROM events JOIN followup ON id=event WHERE substr(code,1,1)=?"""
        if command in ("异常", "查看异常") and not code:
            rows = self.db.execute(base + " ORDER BY id DESC LIMIT 3", (self.prefix,)).fetchall()
            return "\n\n".join(self._summary(r) for r in rows) or "暂无事件。"
        if not code:
            return f"请发送「{command} 事件编号」，发送「异常」查看编号。"
        row = self.db.execute(base+" AND code=?", (self.prefix, code)).fetchone()
        if not row or row["at"] > created:
            return "未找到对应事件。"
        if command in watch_photo.PHOTO_COMMANDS:
            if not self.photos or self.disconnected() or self.offline_since is not None:
                return "回图不可用。"
            return watch_photo.request(self.db, self.owner, row, command, created,
                                       self.clock(), self._state())
        if command in ("异常", "查看异常"):
            # Only allowlisted observations may enter a text summary.
            result = row["finding"]
            advice = ""
            if result in GUIDANCE:
                advice = f"\nMiniCPM 历史图观察 · {result}，{guidance(row['kind'], result)}"
            last = self.db.execute("""SELECT mode,taken,status FROM watch_photo_receipts
                WHERE event=? ORDER BY seq DESC LIMIT 1""", (row["id"],)).fetchone()
            if last:
                status = {"accepted": "平台接受，手机实收待核对", "failed": "提交失败",
                          "unknown": "回执未知"}[last["status"]]
                advice += f'\n最近回图 · {last["mode"]} · 采集 {stamp(last["taken"])} · {status}'
            return self._summary(row) + advice
        if row["new_at"] is not None:
            return self._summary(row)
        now = self.clock()
        if command == "确认处理":
            self.db.execute("UPDATE followup SET handled=coalesce(handled,?) WHERE code=?", (now, code))
            return f"已登记处理，尚未复核。发送「申请复查 {code}」获取对照帧。"
        if row["handled"] is None or created < row["handled"]:
            return f"请先处理并发送「确认处理 {code}」。"
        state = self._state()
        if not state or not state["armed"] or state["source"] != row["source"]:
            return "原来源未在值守，无法复查。保留待核实。"
        if row["requested"] is None or now-row["requested"] > 10000:
            self.db.execute("UPDATE followup SET requested=? WHERE code=?", (now, code))
        return f"已申请复查 {code}。等待同来源后续画面，超时请查询「异常」。"

    def receive(self, payload):
        mid, created, command, code = self.parse(payload)
        callback = self._callback(payload)
        identity = "action/" + mid + "/" + command if callback else mid
        key = sha256((self.chat_id + "/" + identity).encode()).hexdigest()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if callback and not self.db.execute("""SELECT 1 FROM watch_cards JOIN followup USING(event)
                    WHERE message=? AND code=?""", (sha256(mid.encode()).hexdigest(), code)).fetchone():
                raise PermissionError("unrecognized card or mismatched event")
            if callback and command == "申请复查":
                # An early click should not consume the button before handling.
                handled = self.db.execute("SELECT handled FROM followup WHERE code=?", (code,)).fetchone()[0]
                if handled is None or created < handled:
                    key = sha256((identity + "/" + payload["header"]["event_id"]).encode()).hexdigest()
            if not self.db.execute("INSERT OR IGNORE INTO watch_messages VALUES (?)", (key,)).rowcount:
                return
            body = self._reply(created, command, code)
        return self._send(body)

    def _monitor(self, now):
        state = self.db.execute("SELECT * FROM watch_state WHERE id=1").fetchone()
        if (state and state["armed"] and state["at"] >= self.started-3000
                and now-state["at"] >= 3000 and self.stalled != (state["source"], state["at"])):
            self.history.interrupt(now, stalled=True)
            self.stalled = state["source"], state["at"]

    def _gap(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            gap = self.db.execute("""SELECT * FROM watch_gaps WHERE seq>? AND delivery IS NULL
                AND (substr(source,1,7)='replay-')=? ORDER BY seq LIMIT 1""",
                                  (self.gap_floor, self.history.replay)).fetchone()
            if not gap:
                return
            self.db.execute("UPDATE watch_gaps SET delivery='unknown' WHERE seq=?", (gap["seq"],))
        body = (f'画面中断记录 · {stamp(gap["noticed"])}\n最后有效画面 {stamp(gap["last_at"])}。'
                '请发送「状态」检查当前值守，必要时在电脑重新设防。')
        status = self._send(body)
        with self.db:
            self.db.execute("UPDATE watch_gaps SET delivery=? WHERE seq=?", (status, gap["seq"]))
        return status

    def _recovered(self, now):
        """Group only unattempted events. Never resend an ambiguous POST."""
        since = self.offline_since
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            start = max(self.started, since-30000)
            rows = self.db.execute("""SELECT seq,code,kind,at FROM events JOIN followup ON event=id
                WHERE seq>? AND substr(code,1,1)=? AND delivery IS NULL AND at BETWEEN ? AND ?
                AND (requested IS NULL OR new_at IS NULL)
                ORDER BY kind='fire' DESC,kind='smoke' DESC,at DESC""",
                (self.floor, self.prefix, start, now)).fetchall()
            reviews = self.db.execute("""SELECT seq,code,new_at FROM events JOIN followup ON event=id
                WHERE substr(code,1,1)=? AND result IS NULL AND requested>=?
                AND new_at BETWEEN requested AND requested+10000 AND new_at BETWEEN ? AND ?
                ORDER BY new_at DESC""", (self.prefix, self.started, start, now)).fetchall()
            def mark(status):
                for field, items in (("delivery", rows), ("result", reviews)):
                    self.db.executemany(f"UPDATE followup SET {field}=? WHERE seq=?",
                                        [("digest-"+status, r["seq"]) for r in items])

            mark("unknown")
        self.offline_since = None
        body = (f"飞书长连接已恢复 · {stamp(now)}\n约中断 {max(0, now-since)//1000} 秒。"
                f"待发事件 {len(rows)} 条。")
        if rows:
            body += "\n历史摘要，非实时画面。"
            for r in rows[:3]:
                body += f'\n{stamp(r["at"])} {NAMES[r["kind"]]} · {r["code"]}'
            body += "\n完整记录请在电脑查看。"
        if reviews:
            body += f'\n另有 {len(reviews)} 条历史复查对照。最近一次 {stamp(reviews[0]["new_at"])}。'
            body += f'发送「查看异常 {reviews[0]["code"]}」查询，仍需人工核实。'
        body += "\n" + self._reply(now, "状态", "")
        status = self._send(body)
        with self.db:
            mark(status)
        return status

    def notify(self):
        """Claim before posting. A missing receipt must not cause a repeat send."""
        now = self.clock()
        if not self.history.replay:
            self._monitor(now)
        if self.disconnected():
            self.connection = getattr(self.output, "disconnects", 0)
            if self.photos:
                watch_photo.discard(self.db, self.owner)
            if self.offline_since is None:
                self.offline_since = now
            return
        if self.offline_since is not None:
            return self._recovered(now)
        gap_status = self._gap()
        if gap_status:
            return gap_status
        if self.photos:
            status = watch_photo.deliver(self)
            if status:
                return status
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""SELECT code,id,kind,at,people,review,handled,requested,new_at,comparison,
                    (requested IS NOT NULL AND new_at IS NOT NULL) AS compared
                FROM events JOIN followup ON event=id
                WHERE substr(code,1,1)=? AND (
                    (seq>? AND at BETWEEN ? AND ? AND delivery IS NULL
                        AND (requested IS NULL OR new_at IS NULL))
                    OR (requested>=? AND new_at BETWEEN requested AND requested+10000
                        AND new_at BETWEEN ? AND ? AND result IS NULL))
                ORDER BY kind='fire' DESC,kind='smoke' DESC,id LIMIT 1""", (self.prefix, self.floor, max(self.started, now-30000),
                                         now, self.started, now-30000, now)).fetchone()
            if not row:
                return
            field = "result" if row["compared"] else "delivery"
            self.db.execute(f"UPDATE followup SET {field}='unknown' WHERE code=?", (row["code"],))
        status = self._alert(row)
        with self.db:
            self.db.execute(f"UPDATE followup SET {field}=? WHERE code=?", (status, row["code"]))
        return status

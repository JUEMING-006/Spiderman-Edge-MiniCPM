"""Local watch rules and private history. No commands or shared observations."""
from dataclasses import dataclass
from math import sqrt
from statistics import median
import sqlite3
from uuid import uuid4

NAMES = {"cover": "疑似遮挡", "person": "疑似有人", "up": "光线变亮", "down": "光线变暗",
         "more": "人数增加", "less": "人数减少", "fire": "疑似火焰", "smoke": "疑似烟雾"}
PEOPLE_EVENTS = {"person", "more", "less"}
GUIDANCE = {"有明显高亮区域": "检查光源或反光后复拍", "整体昏暗": "核对照明后复拍",
            "疑似遮挡": "检查镜头后复拍", "无法确定": "仍待核实，请现场查看"}
REVIEWS = ("待查看", "已查看", "标为误报")


def guidance(kind, finding):
    """Keep the observation separate from the action suggested by the event."""
    if kind == "cover" and finding == "整体昏暗":
        return "先检查镜头是否被挡，再核对照明并复拍"
    return GUIDANCE[finding]


def edge_density(picture):
    """Fraction of local edges. A lit hand can hide details without going black."""
    if picture is None:
        return 0.0
    from PIL import ImageChops

    small = picture.convert("L").resize((128, 96))
    edges = 0
    for x, y in ((1, 0), (0, 1)):
        diff = ImageChops.difference(small, ImageChops.offset(small, x, y))
        edges += sum(diff.crop((1, 1, 128, 96)).histogram()[14:])
    return edges / (2 * 127 * 95)


def validate_time(sample, now_ms):
    if not 0 <= now_ms - sample.frame.observed_at_ms < 2000:
        raise WatchError("画面过期或时钟超前，请核对开发板和电脑时间。")


class WatchError(ValueError):
    """Safe status text for the operator."""


def contrast(sample):
    return sqrt(sum(n * (i - sample.mean) ** 2 for i, n in enumerate(sample.histogram))
                / sum(sample.histogram))


@dataclass
class Gate:
    active: bool = False
    count: int = 0
    start: int = 0

    def update(self, present, at):
        if present == self.active:
            self.count = 0
            return False
        if self.count == 0:
            self.start = at
        self.count += 1
        if self.count >= 3 and at - self.start >= (450 if present else 1200):
            self.active = present
            self.count = 0
            return present
        return False


@dataclass
class Occupancy:
    stable: int = 0
    previous: int = 0
    candidate: int | None = None
    frames: int = 0
    start: int = 0

    def update(self, count, at):
        if count is None or count == self.stable:
            self.candidate = None
            return None
        if count != self.candidate:
            self.candidate, self.frames, self.start = count, 0, at
        self.frames += 1
        delay = 450 if count > self.stable else 1200
        if self.frames < 3 or at - self.start < delay:
            return None
        self.previous, self.stable = self.stable, count
        self.candidate = None
        if self.previous == 0:
            return "person"
        return "more" if count > self.previous else "less"


class Watch:
    """Create once per arming, with a fixed view and fixed exposure."""

    def __init__(self, source):
        self.source = source
        self.gates = {name: Gate() for name in ("cover", "up", "down", "fire", "smoke")}
        self.people = Occupancy()
        self.reference = None
        self.initial = []
        self.last = None
        self.status = "正在校准，请保持画面稳定"

    def _calibrate(self, sample, boxes, hazards, spread, edges):
        at = sample.frame.observed_at_ms
        fired = tuple(kind for kind in ("fire", "smoke")
                      if self.gates[kind].update(kind in hazards, at))
        if hazards:
            self.initial.clear()
            self.status = "疑似烟火，请核实，尚未设防"
            return fired
        if boxes or spread < 12 or sample.mean < 25 or sample.mean > 225:
            self.initial.clear()
            self.status = "请让人员离开，保持明暗适中且有细节"
            return ()
        self.initial.append((sample.mean, sample.bright, spread, edges))
        self.initial = self.initial[-6:]
        means = [p[0] for p in self.initial]
        self.status = "正在校准，请保持画面稳定"
        if len(means) == 6 and max(means) - min(means) <= 10:
            mean, bright, texture, self.edges = map(median, zip(*self.initial))
            self.reference = mean, bright, texture
            self.status = "已设防"
        return ()

    def feed(self, sample, boxes, now_ms, *, hazards=(), hazards_available=True):
        validate_time(sample, now_ms)
        f = sample.frame
        at = f.observed_at_ms
        if f.source_id != self.source or (self.last and (
                not 0 < at - self.last.observed_at_ms < 2000
                or self.last.task_id == f.task_id or self.last.evidence_id == f.evidence_id)):
            raise WatchError("来源、帧序号或时间不连续，请重新设防。")
        self.last = f
        spread = contrast(sample)
        edges = edge_density(sample.picture)
        if self.reference is None:
            return self._calibrate(sample, boxes, hazards, spread, edges)

        base, bright, texture = self.reference
        delta = sample.mean - base
        lost_edges = (self.edges >= .025 and edges < self.edges * .15
                      and spread < texture * .75 and sample.bright < 70)
        blocked = (sample.dark >= 95 or lost_edges
                   or (spread < min(10, texture * .3) and sample.mean < 225))
        candidates = {"cover": blocked}
        candidate = bool(getattr(sample, "person_candidate", False))
        available = getattr(sample, "people_available", True)
        # A low-confidence candidate or an unavailable detector is unknown,
        # never evidence that the room became empty.
        unknown = blocked or not available or (candidate and not boxes)
        change = self.people.update(None if unknown else len(boxes), at)
        if not blocked:
            up = self.gates["up"].active
            down = self.gates["down"].active
            dim = delta <= (-18 if down else -32)
            candidates.update(up=not dim and (delta >= (18 if up else 32)
                              or sample.bright - bright >= (5 if up else 10)), down=dim)
            if hazards_available:
                candidates.update(smoke="smoke" in hazards, fire="fire" in hazards)
            else:
                # An offline hazard model is unknown, not evidence that fire
                # or smoke has cleared. Keep an active gate active and stop
                # counting a pending clear until the model returns.
                for key in ("fire", "smoke"):
                    self.gates[key].count = 0
        else:
            # Unknown visibility must not count as recovery of a previous event.
            for key in ("up", "down", "fire", "smoke"):
                self.gates[key].count = 0
        fired = tuple(k for k, value in candidates.items() if self.gates[k].update(value, at))
        if blocked:
            self.status = NAMES["cover"] if self.gates["cover"].active else "正在确认遮挡"
        else:
            labels = [NAMES[k] for k in ("fire", "smoke") if self.gates[k].active]
            if self.people.stable:
                labels.append(f"约 {self.people.stable} 人")
            if self.gates["down"].active and not self.gates["up"].active:
                labels.append(NAMES["down"])
            elif self.gates["up"].active:
                labels.append(NAMES["up"])
            if not hazards_available:
                labels.append("烟火检测不可用")
            self.status = " · ".join(labels) or "已设防"
        return ((change,) if change else ()) + fired


class History:
    """Store images in the same transaction as their metadata, only on this PC."""

    def __init__(self, path, *, replay=False):
        self.replay = replay
        self.db = sqlite3.connect(path, timeout=1)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, source TEXT NOT NULL,
            task TEXT NOT NULL, evidence TEXT NOT NULL, at INTEGER NOT NULL,
            jpeg BLOB NOT NULL, people INTEGER NOT NULL, detail TEXT NOT NULL,
            review TEXT DEFAULT '待查看', opinion TEXT DEFAULT '',
            new_task TEXT, new_evidence TEXT, new_at INTEGER, new_jpeg BLOB,
            UNIQUE(source, evidence, kind), UNIQUE(source, task, kind))""")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS watch_state (
                id INTEGER PRIMARY KEY, source TEXT, at INTEGER, armed INTEGER, people INTEGER);
            CREATE TABLE IF NOT EXISTS followup (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event INTEGER UNIQUE REFERENCES events(id) ON DELETE CASCADE,
                code TEXT UNIQUE, handled INTEGER, requested INTEGER, delivery TEXT, result TEXT,
                comparison TEXT, finding TEXT);
            CREATE TABLE IF NOT EXISTS watch_messages (key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS watch_private (
                event INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS watch_cards (
                message TEXT PRIMARY KEY, event INTEGER REFERENCES events(id) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS watch_photo_receipts (
                seq INTEGER PRIMARY KEY, event INTEGER REFERENCES events(id) ON DELETE CASCADE,
                mode TEXT NOT NULL, taken INTEGER NOT NULL, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS watch_photo (
                slot INTEGER PRIMARY KEY CHECK(slot=1), token TEXT UNIQUE NOT NULL,
                owner TEXT NOT NULL, event INTEGER REFERENCES events(id) ON DELETE CASCADE,
                mode TEXT NOT NULL, requested INTEGER NOT NULL, expires INTEGER NOT NULL,
                status TEXT NOT NULL, taken INTEGER, jpeg BLOB);
            CREATE TABLE IF NOT EXISTS watch_gaps (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
                last_at INTEGER NOT NULL, noticed INTEGER NOT NULL, delivery TEXT,
                UNIQUE(source, last_at));
        """)

    def _cancel_pending(self):
        self.db.execute("""UPDATE followup SET requested=NULL WHERE requested IS NOT NULL
                         AND event IN (SELECT id FROM events WHERE new_at IS NULL)""")
        self.db.execute("DELETE FROM watch_photo")

    def pulse(self, source=None, at=0, armed=False, people=0):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute("SELECT * FROM watch_state WHERE id=1").fetchone()
            if (not armed or not previous or not previous["armed"] or previous["source"] != source
                    or not 0 <= at - previous["at"] < 2000):
                self._cancel_pending()
            self.db.execute("INSERT OR REPLACE INTO watch_state VALUES (1,?,?,?,?)",
                            (source, at, bool(armed), people))

    def interrupt(self, now, *, stalled=False):
        """Record an unexpected loss, never an operator stop or end of file."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM watch_state WHERE id=1").fetchone()
            if not row or not row["armed"] or not row["source"]:
                return
            if row["source"].startswith("replay-") != self.replay:
                return
            if stalled and now-row["at"] < 3000:
                return
            if now >= row["at"]:
                self.db.execute("""INSERT OR IGNORE INTO watch_gaps(source,last_at,noticed)
                                   VALUES (?,?,?)""", (row["source"], row["at"], now))
            self._cancel_pending()
            self.db.execute("DELETE FROM watch_state WHERE id=1")

    def pending_review(self, source, now):
        return self.db.execute("""SELECT id,requested FROM events JOIN followup ON event=id
            WHERE source=? AND new_at IS NULL AND requested BETWEEN ? AND ?
            ORDER BY requested LIMIT 1""", (source, now-10000, now)).fetchone()

    def add(self, watch, sample, boxes, kinds):
        f = sample.frame
        if watch.source != f.source_id or self.replay != f.source_id.startswith("replay-"):
            raise WatchError("事件来源与当前模式不符。")
        base, bright, _ = watch.reference
        detail = (f"亮度 {base:.0f}→{sample.mean:.0f}   高亮 {bright:.0f}%→{sample.bright:.0f}%"
                  f"   暗部 {sample.dark:.0f}%")
        with self.db:
            for kind in kinds:
                count = (f"估计 {watch.people.previous}→{len(boxes)} 人" if kind in PEOPLE_EVENTS
                         else f"人形框 {len(boxes)}")
                offset = f'   模拟 {sample.measured["video_ms"]/1000:.1f}s' if self.replay else ""
                saved = self.db.execute("""INSERT INTO events
                    (kind, source, task, evidence, at, jpeg, people, detail)
                    VALUES(?,?,?,?,?,?,?,?)""", (kind, f.source_id, f.task_id,
                    f.evidence_id, f.observed_at_ms, f.jpeg, len(boxes), detail + "   " + count + offset))
                # Protect simultaneous light/hazard events even if the last person
                # just left or the detector briefly lost a previously stable track.
                if boxes or watch.people.stable or PEOPLE_EVENTS.intersection(kinds):
                    self.db.execute("INSERT INTO watch_private VALUES (?)", (saved.lastrowid,))
                code = ("R" if self.replay else "W") + uuid4().hex[:8]
                self.db.execute("INSERT INTO followup(event,code) VALUES (?,?)", (saved.lastrowid, code))

    def recent(self):
        return self.db.execute(
            """SELECT id, kind, at, review, people, code, handled, requested, new_at
               FROM events LEFT JOIN followup ON event=id ORDER BY id DESC LIMIT 100""").fetchall()

    def get(self, key):
        return self.db.execute("""SELECT *, EXISTS(SELECT 1 FROM watch_private WHERE event=id)
                                  AS private_frame FROM events LEFT JOIN followup ON event=id
                                  WHERE id=?""", (key,)).fetchone()

    def compare(self, key, frame, started, now, *, comparison=None):
        if not started < frame.observed_at_ms <= now < frame.observed_at_ms + 2000:
            raise WatchError("复拍时间不符，请检查时钟。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if comparison is not None:
                job = self.pending_review(frame.source_id, now)
                if not job or job["id"] != key or job["requested"] != started:
                    raise WatchError("复查已取消或超时。")
            else:
                # A concurrent local capture cannot satisfy a remote request.
                self.db.execute("UPDATE followup SET requested=NULL WHERE event=?", (key,))
            changed = self.db.execute("""UPDATE events SET
                new_task=?, new_evidence=?, new_at=?, new_jpeg=?, review='待查看'
                WHERE id=? AND source=? AND at<? AND task<>? AND evidence<>?
                AND new_at IS NULL""", (frame.task_id, frame.evidence_id, frame.observed_at_ms,
                frame.jpeg, key, frame.source_id, frame.observed_at_ms, frame.task_id,
                frame.evidence_id))
            if not changed.rowcount:
                raise WatchError("请使用原设备和新的画面，每条事件可复拍一次。")
            self.db.execute("UPDATE followup SET comparison=? WHERE event=?", (comparison, key))

    def review(self, key, value):
        if value not in REVIEWS:
            raise ValueError("unknown review")
        with self.db:
            self.db.execute("UPDATE events SET review=? WHERE id=?", (value, key))

    def annotate(self, key, opinion, finding=None):
        if finding is not None and finding not in GUIDANCE:
            raise ValueError("invalid finding")
        with self.db:
            self.db.execute("UPDATE events SET opinion=? WHERE id=?", (opinion, key))
            self.db.execute("UPDATE followup SET finding=? WHERE event=?", (finding, key))

    def delete(self, key):
        with self.db:
            self.db.execute("DELETE FROM events WHERE id=?", (key,))

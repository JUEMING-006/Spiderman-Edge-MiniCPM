"""One short-lived request between the armed preview and its bound chat."""
from uuid import uuid4

from .watch import PEOPLE_EVENTS

PHOTO_COMMANDS = {"查看抓拍", "获取新图"}
TTL = 30_000


def request(db, owner, row, command, created, now, state):
    # Caller holds the same write transaction as the message deduplication claim.
    if row["kind"] in PEOPLE_EVENTS or row["people"] or row["private_frame"]:
        return "人员相关事件仅限本机查看。"
    if not state or not state["armed"] or state["source"] != row["source"]:
        return "原来源未在值守，无法回图。"
    expires = created + TTL
    if command == "查看抓拍":
        expires = min(expires, row["at"] + 60_000)
    if now >= expires:
        return "请求或抓拍已过期，请重新申请新图。"
    db.execute("DELETE FROM watch_photo WHERE expires<=?", (now,))
    if db.execute("SELECT 1 FROM watch_photo").fetchone():
        return "已有回图请求待处理，请稍后再试。"
    db.execute("""INSERT INTO watch_photo(slot,token,owner,event,mode,requested,expires,status)
                  VALUES (1,?,?,?,?,?,?,'waiting')""",
               (uuid4().hex, owner, row["id"], command, now, expires))
    return f'{command} {row["code"]} 已申请，需电脑逐张授权。超时不发送。'


def waiting(db, source, now):
    return db.execute("""SELECT token,event,mode,watch_photo.requested,expires,code FROM watch_photo
        JOIN events ON events.id=watch_photo.event JOIN followup USING(event)
        WHERE source=? AND status='waiting' AND watch_photo.requested<=? AND expires>?""",
        (source, now, now)).fetchone()


def decide(db, job, now, frame=None):
    """Called only by the local preview for the exact frame displayed to the operator."""
    with db:
        if frame is None:
            db.execute("UPDATE watch_photo SET status='denied' WHERE token=? AND status='waiting'",
                       (job["token"],))
            return
        row = db.execute("SELECT * FROM events WHERE id=?", (job["event"],)).fetchone()
        if (not row or row["source"] != frame.source_id or row["kind"] in PEOPLE_EVENTS
                or row["people"] or frame.observed_at_ms > now):
            return
        if job["mode"] == "查看抓拍":
            if (frame.task_id, frame.evidence_id, frame.observed_at_ms, frame.jpeg) != (
                    row["task"], row["evidence"], row["at"], row["jpeg"]):
                return
        elif (frame.observed_at_ms <= max(job["requested"], row["at"])
              or frame.task_id == row["task"] or frame.evidence_id == row["evidence"]):
            return
        db.execute("""UPDATE watch_photo SET status='approved',taken=?,jpeg=?
            WHERE token=? AND status='waiting' AND requested<=? AND expires>?""",
            (frame.observed_at_ms, frame.jpeg, job["token"], now, now))


def discard(db, owner):
    with db:
        db.execute("DELETE FROM watch_photo WHERE owner=?", (owner,))


def deliver(chat):
    db = chat.db
    now = chat.clock()
    with db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("""SELECT watch_photo.*,code,source FROM watch_photo
            JOIN events ON events.id=watch_photo.event JOIN followup USING(event)
            WHERE owner=?""", (chat.owner,)).fetchone()
        if not job:
            return
        if job["status"] == "waiting" and now < job["expires"]:
            return
        # Claim before network I/O. A lost receipt must never repeat the upload.
        db.execute("UPDATE watch_photo SET status='sending',jpeg=NULL WHERE token=?", (job["token"],))

    def fresh():
        current = chat.clock()
        state = chat._state()
        return bool(job["status"] == "approved" and job["requested"] <= current < job["expires"]
                    and job["taken"] <= current and state and state["armed"]
                    and state["source"] == job["source"] and not chat.disconnected()
                    and db.execute("SELECT 1 FROM watch_photo WHERE token=? AND status='sending'",
                                   (job["token"],)).fetchone())

    try:
        if not fresh():
            return chat._send(f'{job["code"]} 回图未获授权、已过期或值守中断，未上传。')
        with db:
            claim = db.execute("""INSERT INTO watch_photo_receipts(event,mode,taken,status)
                VALUES (?,?,?,'unknown')""", (job["event"], job["mode"], job["taken"]))
        receipt = chat.output.send_photo(chat.chat_id, job["jpeg"], still_fresh=fresh)
        with db:
            db.execute("UPDATE watch_photo_receipts SET status=? WHERE seq=?",
                       (receipt.status, claim.lastrowid))
        return receipt.status
    finally:
        discard(db, chat.owner)

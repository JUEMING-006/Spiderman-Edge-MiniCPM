"""Private reply ledger. A platform acknowledgement is not proof of delivery."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .controller import now_ms


def begin_reply(db, event, kind, mode, evidence_id, requested_at_ms):
    """Persist an unknown outcome before sending, even if the process later exits."""
    reply_id = uuid4().hex
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS lamp_replies ("
                   "id TEXT PRIMARY KEY, case_id TEXT, command TEXT, kind TEXT, "
                   "requested_at_ms INTEGER, platform_status TEXT, phone_received_at_ms INTEGER)")
        columns = {row[1] for row in db.execute("PRAGMA table_info(lamp_replies)")}
        for name, definition in (("mode", "TEXT NOT NULL DEFAULT 'legacy'"),
                                 ("evidence_id", "TEXT"), ("message_digest", "BLOB")):
            if name not in columns:
                db.execute(f"ALTER TABLE lamp_replies ADD COLUMN {name} {definition}")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS lamp_live_message ON lamp_replies(message_digest) "
                   "WHERE mode='live' AND message_digest IS NOT NULL")
        db.execute("INSERT INTO lamp_replies (id,case_id,command,kind,requested_at_ms,platform_status,"
                   "mode,evidence_id) VALUES (?,?,?,?,?,'unknown',?,?)",
                   (reply_id, event.scope.case_id, event.command, kind, requested_at_ms, mode, evidence_id))
    return reply_id


def finish_reply(db, reply_id, receipt):
    """Only a unique, accepted live platform message can be manually confirmed."""
    status, digest = "unknown", None
    if receipt.status == "accepted" and isinstance(receipt.message_id, str) and re.fullmatch(
            r"[A-Za-z0-9_-]+", receipt.message_id):
        status = "accepted"
        digest = sha256(receipt.message_id.encode()).digest()
    elif receipt.status == "failed":
        status = "failed"
    with db:
        # Reused platform ID leaves the newer attempt unknown.
        updated = db.execute("UPDATE OR IGNORE lamp_replies SET platform_status=?, message_digest=? "
                             "WHERE id=?", (status, digest, reply_id))
        return status if updated.rowcount == 1 else "unknown"


def _open(database, mode):
    # Never create a database for a misspelled lookup or confirmation path.
    db = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=" + mode, uri=True)
    db.row_factory = sqlite3.Row
    return db


def _summary(row):
    legacy = "mode" not in row.keys() or row["mode"] == "legacy"
    mode = "legacy" if legacy else row["mode"]
    return {
        "reply_id": row["id"], "case_id": row["case_id"], "mode": mode,
        "command": row["command"], "kind": row["kind"],
        "evidence_id": None if legacy else row["evidence_id"],
        "requested_at_ms": row["requested_at_ms"], "platform": row["platform_status"],
        "phone_received_at_ms": row["phone_received_at_ms"] if mode == "live" else None,
    }


def list_replies(database: Path, case_id: str) -> list[dict]:
    """Read only the local identifiers and status of one case, including old databases."""
    with closing(_open(database, "ro")) as db:
        if not db.execute("PRAGMA table_info(lamp_replies)").fetchone():
            return []
        rows = db.execute("SELECT * FROM lamp_replies WHERE case_id=? ORDER BY requested_at_ms,rowid",
                          (case_id,))
        return [_summary(row) for row in rows]


def _check_case(db, row):
    saved = db.execute("SELECT payload FROM workflows WHERE case_id=?", (row["case_id"],)).fetchone()
    if not saved:
        raise ValueError("missing workflow for reply")
    case = json.loads(saved["payload"])
    if (case["case_id"] != row["case_id"] or case["case_id"].startswith("chat-demo-")
            or case["config"]["source"] == "simulated-pineacam"):
        raise ValueError("expected an independent live workflow")
    # Standalone photos have no workflow observation. A failed check may
    # have sent a failure notice, without any new evidence to attach.
    if row["command"] != "拍照":
        if row["kind"] != "text" or (row["evidence_id"] is None and row["command"] in ("接手", "处理完成")):
            raise ValueError("invalid reply for this command")
        if row["evidence_id"] is not None and not any(
                item["evidence_id"] == row["evidence_id"] for item in case["evidence"]):
            raise ValueError("reply evidence missing from workflow")


def confirm_received(database: Path, reply_id: str, *, received_at_ms: int) -> dict:
    """Record a human's explicit phone check. Never advance the workflow."""
    if not isinstance(reply_id, str) or not re.fullmatch("[0-9a-f]{32}", reply_id):
        raise ValueError("invalid local reply ID")
    if type(received_at_ms) is not int or not 0 <= received_at_ms <= now_ms():
        raise ValueError("invalid phone receipt time")
    with closing(_open(database, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(lamp_replies)")}
        if not {"mode", "message_digest", "evidence_id"} <= columns:
            raise ValueError("no verifiable live replies")
        row = db.execute("SELECT * FROM lamp_replies WHERE id=?", (reply_id,)).fetchone()
        if (row is None or row["mode"] != "live" or row["platform_status"] != "accepted"
                or not isinstance(row["message_digest"], bytes) or len(row["message_digest"]) != 32
                or row["command"] not in ("拍照", "检查", "接手", "处理完成", "复查")
                or row["kind"] not in ("image", "text")
                or (row["kind"] == "image" and not row["evidence_id"])):
            raise ValueError("expected an accepted live reply with a platform receipt")
        _check_case(db, row)
        if type(row["requested_at_ms"]) is not int or not 0 <= row["requested_at_ms"] <= received_at_ms:
            raise ValueError("phone receipt predates the request")
        if row["phone_received_at_ms"] is None:
            db.execute("UPDATE lamp_replies SET phone_received_at_ms=? WHERE id=?", (received_at_ms, reply_id))
        elif row["phone_received_at_ms"] != received_at_ms:
            raise ValueError("phone receipt was already recorded at another time")
        return _summary(row) | {"phone_received_at_ms": received_at_ms}

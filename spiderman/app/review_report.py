"""Count verified lamp handoffs and phone confirmations from one local snapshot."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sqlite3

from .controller import now_ms
from .workflow import SqliteWorkflowStore, Workflow
from ..decision.rules import CheckConfig


def _require(ok):
    if not ok:
        raise ValueError("inconsistent review record")


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _mode(case, replies):
    modes = {row["mode"] for row in replies}
    simulated = case["config"]["source"] == "simulated-pineacam"
    if modes == {"synthetic"} or (simulated and not modes):
        return "synthetic"
    _require(modes == {"live"} and not simulated and not case["case_id"].startswith("chat-demo-"))
    return "live"


def _replay(case, now):
    """Reapply the workflow rules in isolation, including expiry at confirmation."""
    key = case["case_id"]
    cfg = CheckConfig(**case["config"])
    _require(cfg.scene_id == "desk-lamp" and cfg.check_id == "lighting"
             and cfg.expected_finding == "absent" and cfg.action is None)
    history, evidence = case["history"], iter(case["evidence"])
    _require(history[0]["event"] == "created")
    tick = history[0]["at_ms"]
    _require(type(tick) is int and 0 <= tick <= now)
    alert = handled = None
    with SqliteWorkflowStore(":memory:") as scratch:
        flow = Workflow(scratch, clock=lambda: tick)
        result = flow.create(key, cfg)
        for event in history[1:]:
            previous, tick = tick, event["at_ms"]
            _require(type(tick) is int and previous <= tick <= now)
            kind = event["event"]
            if kind == "observation":
                item = next(evidence)
                obs = item["observation"]
                captured = obs["observed_at_ms"]
                _require(type(captured) is int and previous <= captured <= tick < captured + cfg.max_age_ms
                         and obs["source"] == cfg.source and obs["intent"] == "report_marker")
                if obs["finding"] in ("present", "absent"):
                    _require(obs["detail"] == "lamp_visible")
                result = flow.observe(key, obs, evidence_id=item["evidence_id"],
                                      scope=(cfg.scene_id, cfg.check_id, cfg.revision))
                if obs["finding"] == "present":
                    alert, handled = alert or event, None
            elif kind == "confirmed":
                result = flow.confirm(key, actor=event["actor"])
            elif kind == "handled":
                _require(result["history"][-1]["actor"] == event["actor"])
                result = flow.handled(key, actor=event["actor"])
                handled = previous, tick
            elif kind == "cancelled":
                result = flow.cancel(key, actor=event["actor"])
            else:
                raise ValueError("unknown event")
    if handled:
        # The clock may tick between setting the verification floor and logging it.
        floor = case["verification_after_ms"]
        _require(type(floor) is int and handled[0] <= floor <= handled[1])
        result["verification_after_ms"] = floor
    _require(result == case)
    if handled and alert and result["state"] == "resolved":
        return alert, history[-1]


def _delivery(rows, command, event, now, digests):
    accepted = False
    for row in rows:
        if (row["command"] != command or row["kind"] != "text" or row["platform_status"] != "accepted"
                or row["evidence_id"] != event["evidence_id"]):
            continue
        sent, received, digest = row["requested_at_ms"], row["phone_received_at_ms"], row["message_digest"]
        if (isinstance(row["id"], str) and re.fullmatch(r"[0-9a-f]{32}", row["id"])
                and isinstance(digest, bytes) and len(digest) == 32 and digests[digest] == 1
                and type(sent) is int and event["at_ms"] <= sent <= now):
            accepted = True
            if type(received) is int and sent <= received <= now:
                return True, True
    return accepted, False


def summarize_reviews(database: Path) -> dict:
    """One completed round per resolved alert. Phone proof requires both endpoint replies."""
    report = {mode: dict(cases=0, completed=0, platform_accepted=0, phone_confirmed=0)
              for mode in ("live", "synthetic")}
    report["excluded"] = 0
    replies, digests, identities = defaultdict(list), Counter(), Counter()
    cases = []
    with SqliteWorkflowStore(database, readonly=True) as store:
        db = store.db.connection
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(lamp_replies)")}
        required = {"id", "case_id", "mode", "command", "kind", "platform_status", "evidence_id",
                    "requested_at_ms", "phone_received_at_ms", "message_digest"}
        if columns:
            if "case_id" not in columns:
                raise ValueError("unrecognized reply ledger")
            for row in db.execute("SELECT * FROM lamp_replies"):
                replies[row["case_id"]].append(row if required <= columns else {"mode": "legacy"})
                if required <= columns and row["mode"] == "live":
                    digests[row["message_digest"]] += 1
        for key, revision, payload in db.execute("SELECT case_id,revision,payload FROM workflows"):
            try:
                case = json.loads(payload, object_pairs_hook=_unique)
                _require(case["case_id"] == key and type(case["revision"]) is int and case["revision"] == revision)
                ids = [(kind, value) for item in case["evidence"] for kind, value in
                       (("frame", item["evidence_id"]), ("task", item["observation"]["task_id"]))]
                _require(all(isinstance(value, str) and value.strip() for _, value in ids))
                identities.update(ids)
                cases.append((case, ids))
            except (KeyError, TypeError, ValueError):
                report["excluded"] += 1
    now = now_ms()
    for case, ids in cases:
        try:
            _require(all(identities[identity] == 1 for identity in ids))
            rows = replies[case["case_id"]]
            mode = _mode(case, rows)
            pair = _replay(case, now)
        except (KeyError, TypeError, ValueError, IndexError, StopIteration, AttributeError):
            report["excluded"] += 1
            continue
        counts = report[mode]
        counts["cases"] += 1
        if pair:
            counts["completed"] += 1
            if mode == "live":
                first = _delivery(rows, "检查", pair[0], now, digests)
                last = _delivery(rows, "复查", pair[1], now, digests)
                counts["platform_accepted"] += first[0] and last[0]
                counts["phone_confirmed"] += first[1] and last[1]
    return report

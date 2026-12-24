"""Offline replay of normalized Feishu commands against existing local cases.

Use synthetic events only. A live receiver would need to authenticate callbacks
and derive actor, chat and event metadata independently of the command text.
"""
from collections.abc import Callable, Mapping, Set
from dataclasses import asdict
from hashlib import sha256
import json
from uuid import uuid4

from ..app.workflow import Workflow
from ..device_adapter.pineacam import Frame
from ..protocol import validate
from .feishu_scope import COMMANDS, Event, Scope, _identifier


class FeishuReplay:
    """Deduplicate effectful commands in the same SQLite store as the workflow.

    photo(scene_id, task_id) returns a frame. inspect(case_id, task_id) returns
    a v0.1 observation and its evidence ID. Neither callback is a transport.
    A reservation survives failure or a crash and does not prove completion.
    Check the case and use a new event for an intentional retry.
    """

    def __init__(self, workflow: Workflow, *, grants: Mapping[Scope, Set[str]],
                 photo: Callable[[str, str], Frame],
                 inspect: Callable[[str, str], tuple[dict, str]],
                 max_event_age_ms: int):
        if type(max_event_age_ms) is not int or max_event_age_ms <= 0:
            raise ValueError("expected a positive event lifetime")
        self._grants = {}
        for scope, commands in grants.items():
            if not isinstance(scope, Scope) or not isinstance(commands, Set) or not commands <= COMMANDS:
                raise ValueError("invalid Feishu grant")
            self._grants[scope] = frozenset(commands)
        self._flow = workflow
        self._photo = photo
        self._inspect = inspect
        self._max_age = max_event_age_ms
        self._queries: dict[bytes, bytes] = {}

    def _reserve(self, event: Event) -> bool:
        """Commit the unique claim before callbacks, without storing their payloads."""
        key = sha256(event.event_id.encode()).digest()
        fingerprint = sha256(json.dumps(asdict(event), sort_keys=True).encode()).digest()
        db = self._flow.store.db.connection
        previous = self._queries.get(key)
        lookup = "SELECT fingerprint FROM feishu_claims WHERE event_key=?"
        if previous is None and event.command == "状态":
            # A status-only client can use a read-only DB, including older files.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feishu_claims'").fetchone():
                row = db.execute(lookup, (key,)).fetchone()
                previous = row[0] if row else None
            if previous is None:
                self._queries[key] = fingerprint
                return True
        elif previous is None:
            if db.in_transaction:
                raise RuntimeError("event reservation requires an independent commit")
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS feishu_claims "
                           "(event_key BLOB PRIMARY KEY NOT NULL, fingerprint BLOB NOT NULL)")
                inserted = db.execute("INSERT INTO feishu_claims (event_key, fingerprint) VALUES (?, ?) "
                                      "ON CONFLICT(event_key) DO NOTHING", (key, fingerprint))
                if inserted.rowcount:
                    return True
                previous, = db.execute(lookup, (key,)).fetchone()
        if previous != fingerprint:
            raise ValueError("conflicting Feishu event identity")
        return False

    def dispatch(self, event: Event, *, on_photo: Callable[[Frame], None] | None = None) -> dict | None:
        """Return a summary, or None for a duplicate. Never replay an old photo."""
        scope, command, created = event.scope, event.command, event.created_at_ms
        if (not _identifier(event.event_id) or not isinstance(scope, Scope)
                or not _identifier(command) or type(created) is not int or created < 0):
            raise ValueError("invalid Feishu event")
        if command not in self._grants.get(scope, ()) or (command == "拍照" and scope.chat_type != "p2p"):
            raise PermissionError("command not permitted in this scope")
        if not created <= self._flow.clock() < created + self._max_age:
            raise ValueError("future or expired Feishu event")

        case = self._flow.get(scope.case_id)
        if case["config"]["scene_id"] != scope.scene_id:
            raise PermissionError("case outside authorized scene")
        if not self._reserve(event):
            return None
        if command not in ("状态", "拍照") and created < case["history"][-1]["at_ms"]:
            raise ValueError("command predates the current case state")
        if command == "拍照":
            return self._take_photo(case["config"], on_photo)
        if command in ("检查", "复查"):
            case = self._check(case, command)
        elif command == "接手":
            case = self._flow.confirm(scope.case_id, actor=scope.actor)
        elif command == "处理完成":
            if case["state"] != "handling" or case["history"][-1].get("actor") != scope.actor:
                raise PermissionError("only the assigned operator may mark handling complete")
            case = self._flow.handled(scope.case_id, actor=scope.actor)

        return self._summary(case)

    def _take_photo(self, config, on_photo):
        task_id, started = uuid4().hex, self._flow.clock()
        frame = self._photo(config["scene_id"], task_id)
        now = self._flow.clock()
        if (not isinstance(frame, Frame) or frame.task_id != task_id or frame.source_id != config["source"]
                or not _identifier(frame.evidence_id) or not frame.jpeg
                or type(frame.observed_at_ms) is not int
                or not started <= frame.observed_at_ms <= now
                or now >= frame.observed_at_ms + config["max_age_ms"]):
            raise InvalidPhoto("missing, stale or mismatched photo")
        if on_photo is not None:
            on_photo(frame)
        return {"evidence_id": frame.evidence_id, "observed_at_ms": frame.observed_at_ms}

    def _check(self, case, command):
        config, state = case["config"], case["state"]
        if command == "复查":
            ready = state == "awaiting_verification"
        elif state == "awaiting_confirmation":
            # An expired finding needs a new capture before it can be acknowledged.
            last = case["evidence"][-1]["observation"]["observed_at_ms"]
            ready = self._flow.clock() >= last + config["max_age_ms"]
        else:
            ready = state in ("awaiting_observation", "needs_review")
        if not ready:
            raise ValueError("case is not ready for this inspection")
        task_id, started = uuid4().hex, self._flow.clock()
        observation, evidence_id = self._inspect(case["case_id"], task_id)
        validate(observation, "observation")
        if (observation["task_id"] != task_id or observation["source"] != config["source"]
                or not started <= observation["observed_at_ms"] <= self._flow.clock()):
            raise ValueError("inspection requires a new observation for this task")
        scope = (config["scene_id"], config["check_id"], config["revision"])
        return self._flow.observe(case["case_id"], observation, evidence_id=evidence_id, scope=scope)

    def _summary(self, case):
        # 状态 reads only the stored observation. No image, raw detail or user ID in summaries.
        latest = case["evidence"][-1]["observation"] if case["evidence"] else None
        observed = latest["observed_at_ms"] if latest else None
        max_age = case["config"]["max_age_ms"]
        fresh = observed is not None and observed <= self._flow.clock() < observed + max_age
        return {"case_id": case["case_id"], "state": case["state"],
                "observed_at_ms": observed, "evidence_fresh": fresh}


class InvalidPhoto(ValueError):
    """A photo request completed without usable evidence."""

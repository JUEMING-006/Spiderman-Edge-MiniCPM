"""SQLite state for the trusted-LAN device control demo."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import time


PAIR_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
PAIR_TTL_MS = 5 * 60 * 1000
PAIR_ATTEMPT_WINDOW_MS = 5 * 60 * 1000
PAIR_ATTEMPTS = 10
OFFLINE_AFTER_MS = 15_000
COMMAND_TTL_MS = 60_000
COMMAND_RESULT_GRACE_MS = 30_000


class LanStoreError(ValueError):
    """Base error for rejected LAN control operations."""


class PairingError(LanStoreError):
    """The pairing code is invalid, expired, or already used."""


class PairingRateLimited(PairingError):
    """Too many failed pairing attempts came from one address."""


class DeviceNotFound(LanStoreError):
    """The requested device does not exist or was revoked."""


class DeviceOffline(LanStoreError):
    """The device has not sent a recent heartbeat."""


class CommandUnavailable(LanStoreError):
    """The command is unknown, expired, or not deliverable."""


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _hash(value: str, domain: str) -> str:
    return hashlib.sha256((domain + "\0" + value).encode("utf-8")).hexdigest()


def normalize_pairing_code(value: str) -> str:
    if not isinstance(value, str):
        raise PairingError("invalid pairing code")
    compact = value.strip().upper().replace("-", "").replace(" ", "")
    if len(compact) != 8 or any(char not in PAIR_ALPHABET for char in compact):
        raise PairingError("invalid pairing code")
    return compact[:4] + "-" + compact[4:]


def _new_pairing_code() -> str:
    compact = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(8))
    return compact[:4] + "-" + compact[4:]


class LanStore:
    def __init__(self, path: Path | str, *, clock=_now_ms):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _session(self):
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._session() as connection:
            connection.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS pairing_codes (
                    code_hash TEXT PRIMARY KEY,
                    created_at_ms INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    used_at_ms INTEGER,
                    created_ip TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pairing_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    remote_ip TEXT NOT NULL,
                    attempted_at_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS pairing_attempts_ip_time
                    ON pairing_attempts(remote_ip, attempted_at_ms);
                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at_ms INTEGER NOT NULL,
                    last_seen_at_ms INTEGER NOT NULL,
                    last_ip TEXT NOT NULL,
                    agent_version TEXT NOT NULL,
                    capabilities_json TEXT NOT NULL,
                    last_status TEXT NOT NULL,
                    last_checked_at_ms INTEGER,
                    last_report_json TEXT
                );
                CREATE TABLE IF NOT EXISTS previous_reports (
                    device_id TEXT PRIMARY KEY REFERENCES devices(device_id) ON DELETE CASCADE,
                    report_json TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS remember_previous_report
                BEFORE UPDATE OF last_report_json ON devices
                WHEN OLD.last_report_json IS NOT NULL AND NEW.last_checked_at_ms > OLD.last_checked_at_ms
                BEGIN
                    INSERT OR REPLACE INTO previous_reports VALUES(OLD.device_id, OLD.last_report_json);
                END;
                CREATE TABLE IF NOT EXISTS commands (
                    command_id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL REFERENCES devices(device_id)
                        ON DELETE CASCADE,
                    action TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    delivered_at_ms INTEGER,
                    completed_at_ms INTEGER,
                    result_json TEXT
                );
                CREATE INDEX IF NOT EXISTS commands_device_pending
                    ON commands(device_id, completed_at_ms, expires_at_ms);
            """)

    def _prune_pairing(self, connection: sqlite3.Connection, now: int) -> None:
        connection.execute(
            "DELETE FROM pairing_codes WHERE expires_at_ms < ?",
            (now - PAIR_ATTEMPT_WINDOW_MS,),
        )
        connection.execute(
            "DELETE FROM pairing_attempts WHERE attempted_at_ms < ?",
            (now - PAIR_ATTEMPT_WINDOW_MS,),
        )

    def create_pairing(
        self, *, ttl_ms: int = PAIR_TTL_MS, remote_ip: str = "local",
    ) -> dict:
        if type(ttl_ms) is not int or not 1_000 <= ttl_ms <= 30 * 60 * 1000:
            raise ValueError("invalid pairing lifetime")
        now = self.clock()
        expires = now + ttl_ms
        with self._session() as connection:
            self._prune_pairing(connection, now)
            for _ in range(5):
                code = _new_pairing_code()
                try:
                    connection.execute(
                        "INSERT INTO pairing_codes"
                        " (code_hash, created_at_ms, expires_at_ms, created_ip)"
                        " VALUES (?, ?, ?, ?)",
                        (_hash(normalize_pairing_code(code), "pair"),
                         now, expires, str(remote_ip)[:64]),
                    )
                    return {"code": code, "expires_at_ms": expires}
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("pairing code generation failed")

    def cancel_pairing(self, code: str) -> None:
        """Make one displayed pairing code unusable before its normal TTL."""
        normalized = normalize_pairing_code(code)
        now = self.clock()
        with self._session() as connection:
            connection.execute(
                "UPDATE pairing_codes SET used_at_ms = ?"
                " WHERE code_hash = ? AND used_at_ms IS NULL",
                (now, _hash(normalized, "pair")),
            )

    def _record_pairing_failure(
        self, connection: sqlite3.Connection, remote_ip: str, now: int,
    ) -> None:
        connection.execute(
            "INSERT INTO pairing_attempts(remote_ip, attempted_at_ms) VALUES (?, ?)",
            (str(remote_ip)[:64], now),
        )

    def enroll(
        self, code: str, *, label: str, agent_version: str,
        capabilities: list[str], remote_ip: str,
    ) -> dict:
        now = self.clock()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._prune_pairing(connection, now)
            failures = connection.execute(
                "SELECT COUNT(*) FROM pairing_attempts WHERE remote_ip = ?",
                (str(remote_ip)[:64],),
            ).fetchone()[0]
            if failures >= PAIR_ATTEMPTS:
                connection.rollback()
                raise PairingRateLimited("too many pairing attempts")
            try:
                normalized = normalize_pairing_code(code)
            except PairingError:
                self._record_pairing_failure(connection, remote_ip, now)
                connection.commit()
                raise
            code_hash = _hash(normalized, "pair")
            claimed = connection.execute(
                "UPDATE pairing_codes SET used_at_ms = ?"
                " WHERE code_hash = ? AND used_at_ms IS NULL AND expires_at_ms > ?",
                (now, code_hash, now),
            )
            if claimed.rowcount != 1:
                self._record_pairing_failure(connection, remote_ip, now)
                connection.commit()
                raise PairingError("pairing code unavailable")
            device_id = "pc-" + secrets.token_hex(4)
            device_token = secrets.token_urlsafe(32)
            connection.execute(
                "INSERT INTO devices"
                " (device_id, label, token_hash, created_at_ms, last_seen_at_ms,"
                "  last_ip, agent_version, capabilities_json, last_status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    device_id,
                    label,
                    _hash(device_token, "device"),
                    now,
                    now,
                    str(remote_ip)[:64],
                    agent_version,
                    json.dumps(capabilities, ensure_ascii=False, separators=(",", ":")),
                    "paired",
                ),
            )
            connection.execute(
                "DELETE FROM pairing_attempts WHERE remote_ip = ?",
                (str(remote_ip)[:64],),
            )
            connection.commit()
            return {
                "device_id": device_id,
                "device_token": device_token,
                "server_time_ms": now,
            }
        except sqlite3.Error:
            connection.rollback()
            raise
        finally:
            connection.close()

    def authenticate(self, token: str) -> dict | None:
        if not isinstance(token, str) or not 16 <= len(token) <= 256:
            return None
        with self._session() as connection:
            row = connection.execute(
                "SELECT * FROM devices WHERE token_hash = ?",
                (_hash(token, "device"),),
            ).fetchone()
        if row is None:
            return None
        return {
            "device_id": row["device_id"],
            "label": row["label"],
            "capabilities": json.loads(row["capabilities_json"]),
            "agent_version": row["agent_version"],
        }

    def heartbeat(
        self, device_id: str, *, agent_version: str, status: str,
        remote_ip: str,
    ) -> None:
        now = self.clock()
        with self._session() as connection:
            changed = connection.execute(
                "UPDATE devices SET last_seen_at_ms = ?, last_ip = ?,"
                " agent_version = ?, last_status = ? WHERE device_id = ?",
                (now, str(remote_ip)[:64], agent_version, status, device_id),
            )
            if changed.rowcount != 1:
                raise DeviceNotFound("device not found")

    def _device_online(self, row: sqlite3.Row, now: int) -> bool:
        return now - row["last_seen_at_ms"] <= OFFLINE_AFTER_MS

    def create_command(
        self, device_id: str, action: str, *, ttl_ms: int = COMMAND_TTL_MS,
    ) -> dict:
        if action != "security.check":
            raise CommandUnavailable("action not allowed")
        if type(ttl_ms) is not int or not 1_000 <= ttl_ms <= 5 * 60 * 1000:
            raise ValueError("invalid command lifetime")
        now = self.clock()
        with self._session() as connection:
            row = connection.execute(
                "SELECT * FROM devices WHERE device_id = ?", (device_id,),
            ).fetchone()
            if row is None:
                raise DeviceNotFound("device not found")
            if not self._device_online(row, now):
                raise DeviceOffline("device is offline")
            command_id = "cmd-" + secrets.token_hex(8)
            expires = now + ttl_ms
            connection.execute(
                "INSERT INTO commands"
                " (command_id, device_id, action, created_at_ms, expires_at_ms)"
                " VALUES (?, ?, ?, ?, ?)",
                (command_id, device_id, action, now, expires),
            )
            return {
                "command_id": command_id,
                "action": action,
                "expires_at_ms": expires,
            }

    def cancel_command(self, device_id: str, command_id: str) -> bool:
        """Remove an undelivered command or expire one already delivered."""
        if not isinstance(device_id, str) or not isinstance(command_id, str):
            return False
        now = self.clock()
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT delivered_at_ms, completed_at_ms"
                " FROM commands WHERE command_id = ? AND device_id = ?",
                (command_id, device_id),
            ).fetchone()
            if row is None or row["completed_at_ms"] is not None:
                return False
            if row["delivered_at_ms"] is None:
                connection.execute(
                    "DELETE FROM commands"
                    " WHERE command_id = ? AND device_id = ?",
                    (command_id, device_id),
                )
            else:
                connection.execute(
                    "UPDATE commands SET expires_at_ms = MIN("
                    "expires_at_ms, ?)"
                    " WHERE command_id = ? AND device_id = ?",
                    (now - COMMAND_RESULT_GRACE_MS - 1,
                     command_id, device_id),
                )
        return True

    def pending_commands(self, device_id: str) -> list[dict]:
        now = self.clock()
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT command_id, action, expires_at_ms FROM commands"
                " WHERE device_id = ? AND delivered_at_ms IS NULL"
                " AND completed_at_ms IS NULL"
                " AND expires_at_ms > ? ORDER BY created_at_ms, command_id"
                " LIMIT 10",
                (device_id, now),
            ).fetchall()
            claimed = []
            for row in rows:
                changed = connection.execute(
                    "UPDATE commands SET delivered_at_ms = ?"
                    " WHERE command_id = ? AND device_id = ?"
                    " AND delivered_at_ms IS NULL AND completed_at_ms IS NULL"
                    " AND expires_at_ms > ?",
                    (now, row["command_id"], device_id, now),
                )
                if changed.rowcount == 1:
                    claimed.append(row)
        return [
            {
                "command_id": row["command_id"],
                "action": row["action"],
                "expires_at_ms": row["expires_at_ms"],
            }
            for row in claimed
        ]

    def complete_command(self, device_id: str, command_id: str, report: dict) -> dict:
        now = self.clock()
        encoded = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM commands WHERE command_id = ? AND device_id = ?",
                (command_id, device_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise CommandUnavailable("command not found")
            if row["completed_at_ms"] is not None:
                connection.rollback()
                return {"accepted": True, "duplicate": True}
            if (row["delivered_at_ms"] is None
                    or now > row["expires_at_ms"] + COMMAND_RESULT_GRACE_MS):
                connection.rollback()
                raise CommandUnavailable("command unavailable")
            connection.execute(
                "UPDATE commands SET completed_at_ms = ?, result_json = ?"
                " WHERE command_id = ?",
                (now, encoded, command_id),
            )
            connection.execute(
                "UPDATE devices SET last_checked_at_ms = ?, last_report_json = ?"
                " WHERE device_id = ? AND (last_checked_at_ms IS NULL OR last_checked_at_ms < ?)",
                (report["checked_at_ms"], encoded, device_id, report["checked_at_ms"]),
            )
            connection.commit()
        return {"accepted": True, "duplicate": False}

    def command_completed(self, device_id: str, command_id: str) -> bool | None:
        """Return completion state without exposing a stored report."""
        with self._session() as connection:
            row = connection.execute(
                "SELECT completed_at_ms FROM commands"
                " WHERE command_id = ? AND device_id = ?",
                (command_id, device_id),
            ).fetchone()
        return None if row is None else row["completed_at_ms"] is not None

    def store_report(self, device_id: str, report: dict) -> None:
        encoded = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
        with self._session() as connection:
            changed = connection.execute(
                "UPDATE devices SET last_checked_at_ms = ?, last_report_json = ?"
                " WHERE device_id = ? AND (last_checked_at_ms IS NULL OR last_checked_at_ms < ?)",
                (report["checked_at_ms"], encoded, device_id, report["checked_at_ms"]),
            )
            if changed.rowcount != 1 and connection.execute(
                    "SELECT 1 FROM devices WHERE device_id=?", (device_id,)).fetchone() is None:
                raise DeviceNotFound("device not found")

    def list_devices(self) -> list[dict]:
        now = self.clock()
        with self._session() as connection:
            rows = connection.execute(
                "SELECT d.*, p.report_json AS previous FROM devices d "
                "LEFT JOIN previous_reports p ON d.device_id=p.device_id ORDER BY d.created_at_ms, d.device_id"
            ).fetchall()
        devices = []
        for row in rows:
            report = (json.loads(row["last_report_json"])
                      if row["last_report_json"] else None)
            devices.append({
                "device_id": row["device_id"],
                "label": row["label"],
                "online": self._device_online(row, now),
                "last_seen_at_ms": row["last_seen_at_ms"],
                "last_ip": row["last_ip"],
                "agent_version": row["agent_version"],
                "capabilities": json.loads(row["capabilities_json"]),
                "last_status": row["last_status"],
                "last_checked_at_ms": row["last_checked_at_ms"],
                "last_report": report,
                "previous_report": json.loads(row["previous"]) if row["previous"] else None,
            })
        return devices

    def revoke_device(self, device_id: str) -> None:
        with self._session() as connection:
            changed = connection.execute(
                "DELETE FROM devices WHERE device_id = ?", (device_id,))
            if changed.rowcount != 1:
                raise DeviceNotFound("device not found")

"""SQLite WAL revision store, optimistic locking, and atomic JSON snapshot IO."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StaleRuleVersionError(RuntimeError):
    """Raised when optimistic version check fails during BEGIN IMMEDIATE write."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"STALE_VERSION: expected version {expected_version}, active version is {actual_version}"
        )


class RuleNotFoundError(LookupError):
    """Raised when a requested rule revision version does not exist in WAL store."""


class DatabaseIntegrityError(RuntimeError):
    """Raised when database state violates schema or invariant constraints."""


@dataclass(frozen=True)
class RuleRevisionRow:
    """Persisted hazmat embargo and hydrotest policy revision."""

    version: int
    config_hash: str
    payload_json: str
    change_note: str
    actor: str
    created_at: str
    is_active: bool


@dataclass(frozen=True)
class ConfigBroadcastRecord:
    """Audit row recording config_hash propagation to downstream modules."""

    broadcast_id: int
    version: int
    config_hash: str
    event_type: str
    target_modules: tuple[str, ...]
    broadcast_at: str


def utc_now_iso() -> str:
    """Return UTC ISO-8601 timestamp with Z suffix."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_canonical_hash(payload: Any) -> str:
    """Compute deterministic SHA-256 digest over canonical JSON representation."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_write_json(target_path: Path | str, payload: Any) -> Path:
    """Atomically write JSON payload via tempfile in target directory and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class GasWalStore:
    """Thread-safe SQLite WAL persistence with BEGIN IMMEDIATE optimistic locking."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hazmat_rule_revisions (
                    version INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    change_note TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS config_hash_broadcasts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    target_modules_json TEXT NOT NULL,
                    broadcast_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS supply_audit_journal (
                    entry_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    rule_version INTEGER NOT NULL,
                    status_code TEXT NOT NULL,
                    total_evaluated INTEGER NOT NULL,
                    deliverable_count INTEGER NOT NULL,
                    blocked_count INTEGER NOT NULL,
                    ood_rejected INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_supply_journal_recorded ON supply_audit_journal(recorded_at DESC)"
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Query current SQLite journal_mode pragma."""
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

    def get_active_revision(self) -> RuleRevisionRow | None:
        """Return currently active rule revision, or None if uninitialized."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT version, config_hash, payload_json, change_note, actor, created_at, is_active "
                "FROM hazmat_rule_revisions WHERE is_active = 1 ORDER BY version DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return self._row_to_revision(row)
        finally:
            conn.close()

    def get_revision(self, version: int) -> RuleRevisionRow | None:
        """Fetch a specific rule revision by version number."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT version, config_hash, payload_json, change_note, actor, created_at, is_active "
                "FROM hazmat_rule_revisions WHERE version = ?",
                (version,),
            ).fetchone()
            return self._row_to_revision(row) if row is not None else None
        finally:
            conn.close()

    def seed_initial_revision(
        self,
        payload: dict[str, Any],
        change_note: str = "initial-seed",
        actor: str = "system",
    ) -> RuleRevisionRow:
        """Seed version 1 if no revisions exist yet; otherwise return active revision."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT version, config_hash, payload_json, change_note, actor, created_at, is_active "
                "FROM hazmat_rule_revisions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return self._row_to_revision(existing)
            now_iso = utc_now_iso()
            config_hash = compute_canonical_hash(payload)
            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO hazmat_rule_revisions
                (version, config_hash, payload_json, change_note, actor, created_at, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (1, config_hash, payload_json, change_note, actor, now_iso),
            )
            conn.execute("COMMIT")
            return RuleRevisionRow(
                version=1,
                config_hash=config_hash,
                payload_json=payload_json,
                change_note=change_note,
                actor=actor,
                created_at=now_iso,
                is_active=True,
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def publish_revision_optimistic(
        self,
        expected_version: int,
        payload: dict[str, Any],
        change_note: str,
        actor: str,
        target_modules: tuple[str, ...],
        event_type: str = "PUBLISH",
    ) -> tuple[RuleRevisionRow, ConfigBroadcastRecord]:
        """Publish a new rule revision under BEGIN IMMEDIATE optimistic version lock."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT version FROM hazmat_rule_revisions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            actual_version = int(active["version"]) if active is not None else 0
            if actual_version != expected_version:
                raise StaleRuleVersionError(expected_version=expected_version, actual_version=actual_version)

            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_ver FROM hazmat_rule_revisions").fetchone()
            next_version = int(max_row["max_ver"]) + 1
            now_iso = utc_now_iso()
            config_hash = compute_canonical_hash(payload)
            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)

            cursor = conn.execute(
                "UPDATE hazmat_rule_revisions SET is_active = 0 WHERE version = ? AND is_active = 1",
                (expected_version,),
            )
            if expected_version > 0 and cursor.rowcount != 1:
                raise StaleRuleVersionError(expected_version=expected_version, actual_version=actual_version)

            conn.execute(
                """
                INSERT INTO hazmat_rule_revisions
                (version, config_hash, payload_json, change_note, actor, created_at, is_active)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (next_version, config_hash, payload_json, change_note, actor, now_iso),
            )
            cur = conn.execute(
                """
                INSERT INTO config_hash_broadcasts
                (version, config_hash, event_type, target_modules_json, broadcast_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (next_version, config_hash, event_type, json.dumps(list(target_modules)), now_iso),
            )
            broadcast_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            rev = RuleRevisionRow(
                version=next_version,
                config_hash=config_hash,
                payload_json=payload_json,
                change_note=change_note,
                actor=actor,
                created_at=now_iso,
                is_active=True,
            )
            bcast = ConfigBroadcastRecord(
                broadcast_id=broadcast_id,
                version=next_version,
                config_hash=config_hash,
                event_type=event_type,
                target_modules=target_modules,
                broadcast_at=now_iso,
            )
            return rev, bcast
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def rollback_revision_optimistic(
        self,
        expected_version: int,
        target_version: int,
        actor: str,
        target_modules: tuple[str, ...],
    ) -> tuple[RuleRevisionRow, ConfigBroadcastRecord]:
        """Roll back active rule revision to target_version using optimistic lock."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT version FROM hazmat_rule_revisions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            actual_version = int(active["version"]) if active is not None else 0
            if actual_version != expected_version:
                raise StaleRuleVersionError(expected_version=expected_version, actual_version=actual_version)

            target = conn.execute(
                "SELECT version, config_hash, payload_json, change_note, actor, created_at, is_active "
                "FROM hazmat_rule_revisions WHERE version = ?",
                (target_version,),
            ).fetchone()
            if target is None:
                raise RuleNotFoundError(f"Target version {target_version} does not exist")

            now_iso = utc_now_iso()
            conn.execute("UPDATE hazmat_rule_revisions SET is_active = 0 WHERE is_active = 1")
            conn.execute("UPDATE hazmat_rule_revisions SET is_active = 1 WHERE version = ?", (target_version,))
            cur = conn.execute(
                """
                INSERT INTO config_hash_broadcasts
                (version, config_hash, event_type, target_modules_json, broadcast_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target_version, target["config_hash"], "ROLLBACK", json.dumps(list(target_modules)), now_iso),
            )
            broadcast_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            rev = RuleRevisionRow(
                version=int(target["version"]),
                config_hash=str(target["config_hash"]),
                payload_json=str(target["payload_json"]),
                change_note=str(target["change_note"]),
                actor=actor,
                created_at=str(target["created_at"]),
                is_active=True,
            )
            bcast = ConfigBroadcastRecord(
                broadcast_id=broadcast_id,
                version=int(target["version"]),
                config_hash=str(target["config_hash"]),
                event_type="ROLLBACK",
                target_modules=target_modules,
                broadcast_at=now_iso,
            )
            return rev, bcast
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_broadcasts(self, limit: int = 20) -> list[ConfigBroadcastRecord]:
        """List recent config_hash propagation events."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, version, config_hash, event_type, target_modules_json, broadcast_at "
                "FROM config_hash_broadcasts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                ConfigBroadcastRecord(
                    broadcast_id=int(r["id"]),
                    version=int(r["version"]),
                    config_hash=str(r["config_hash"]),
                    event_type=str(r["event_type"]),
                    target_modules=tuple(json.loads(r["target_modules_json"])),
                    broadcast_at=str(r["broadcast_at"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def append_journal_entry(self, entry: dict[str, Any]) -> None:
        """Persist a supply journal entry inside a BEGIN IMMEDIATE transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR REPLACE INTO supply_audit_journal
                (entry_id, query_id, config_hash, rule_version, status_code,
                 total_evaluated, deliverable_count, blocked_count, ood_rejected,
                 payload_json, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["entry_id"],
                    entry["query_id"],
                    entry["config_hash"],
                    int(entry["rule_version"]),
                    entry["status_code"],
                    int(entry["total_evaluated"]),
                    int(entry["deliverable_count"]),
                    int(entry["blocked_count"]),
                    1 if entry["ood_rejected"] else 0,
                    json.dumps(entry, ensure_ascii=False, sort_keys=True),
                    entry["recorded_at"],
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def fetch_recent_journal(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch recent supply journal entries ordered newest-first."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT payload_json FROM supply_audit_journal ORDER BY recorded_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _row_to_revision(row: sqlite3.Row) -> RuleRevisionRow:
        return RuleRevisionRow(
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            payload_json=str(row["payload_json"]),
            change_note=str(row["change_note"]),
            actor=str(row["actor"]),
            created_at=str(row["created_at"]),
            is_active=bool(row["is_active"]),
        )

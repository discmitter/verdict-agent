"""SQLite stores (stdlib sqlite3, lock-protected): verdicts (one JSON column each) and Idempotency-Keys."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from app.schemas import Decision, VerdictResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verdicts (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verdicts_created ON verdicts(created_at);
"""


class VerdictStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def save(self, verdict: VerdictResult) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO verdicts (id, created_at, decision, data) VALUES (?, ?, ?, ?)",
                (
                    verdict.id,
                    verdict.created_at.isoformat(),
                    verdict.decision.value,
                    verdict.model_dump_json(),
                ),
            )

    def get(self, verdict_id: str) -> VerdictResult | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM verdicts WHERE id = ?", (verdict_id,)).fetchone()
        return VerdictResult.model_validate_json(row[0]) if row else None

    def list(self, *, escalated_only: bool = False, limit: int = 50) -> list[VerdictResult]:
        query = "SELECT data FROM verdicts"
        params: tuple[object, ...] = ()
        if escalated_only:
            query += " WHERE decision = ?"
            params = (Decision.ESCALATED.value,)
        query += " ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (*params, max(1, min(limit, 500)))).fetchall()
        return [VerdictResult.model_validate_json(r[0]) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_IDEMPOTENCY_SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    body_hash TEXT NOT NULL,
    verdict_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_idempotency_created ON idempotency_keys(created_at);
"""


@dataclass(frozen=True)
class IdempotencyRecord:
    body_hash: str
    verdict_id: str
    created_at: float  # Unix time: survives a restart, unlike a monotonic clock


class IdempotencyRecordStore:
    """Idempotency-Key -> verdict id, in the verdicts database so a replay survives a restart.

    The primary key is the uniqueness guard: the first writer of a live key wins. Rows older than the TTL
    are ignored on read and purged on write, so a key can be reused once it has expired.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._conn:
            self._conn.executescript(_IDEMPOTENCY_SCHEMA)

    def get(self, key: str, not_before: float) -> IdempotencyRecord | None:
        """The record for `key` created at or after `not_before` (older rows have expired)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT body_hash, verdict_id, created_at FROM idempotency_keys "
                "WHERE key = ? AND created_at >= ?",
                (key, not_before),
            ).fetchone()
        return IdempotencyRecord(*row) if row else None

    def add(self, key: str, record: IdempotencyRecord, not_before: float) -> bool:
        """Store a record unless a live one exists for `key`. Purges expired rows. Returns True if stored."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM idempotency_keys WHERE created_at < ?", (not_before,))
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO idempotency_keys (key, body_hash, verdict_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (key, record.body_hash, record.verdict_id, record.created_at),
            )
        return cursor.rowcount == 1

    def delete(self, key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM idempotency_keys WHERE key = ?", (key,))

    def __len__(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()

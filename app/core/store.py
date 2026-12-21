"""SQLite stores (stdlib sqlite3, lock-protected): verdicts (one JSON column each) and Idempotency-Keys.

Feedback lives in its own table (one row per verdict, latest wins), so rewriting a verdict (resolve) never
loses feedback recorded meanwhile, and agreement stats are one GROUP BY.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from app.schemas import Decision, FeedbackStats, RecordedFeedback, VerdictResult, VerdictSummary

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verdicts (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    decision TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verdicts_created ON verdicts(created_at);
"""
_FEEDBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS verdict_feedback (
    verdict_id TEXT PRIMARY KEY,
    outcome TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    data TEXT NOT NULL
);
"""
_SELECT = "SELECT v.data, f.data FROM verdicts v LEFT JOIN verdict_feedback f ON f.verdict_id = v.id"
# One light row per verdict for the Stats tab: the JSON is read in SQL, never hydrated into models.
_SUMMARY = (
    "SELECT decision, json_extract(data, '$.latency_ms'), json_extract(data, '$.usage.cost_usd'), "
    "json_extract(data, '$.usage.provider'), json_extract(data, '$.usage.model'), "
    "json_extract(data, '$.usage.fallback_reason') IS NOT NULL "
    "FROM verdicts ORDER BY created_at DESC LIMIT ?"
)
MAX_SUMMARY_WINDOW = 5_000


def _hydrate(row: tuple[str, str | None]) -> VerdictResult:
    verdict = VerdictResult.model_validate_json(row[0])
    if row[1]:
        verdict.feedback = RecordedFeedback.model_validate_json(row[1])
    return verdict


class VerdictStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA + _FEEDBACK_SCHEMA)

    def save(self, verdict: VerdictResult) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO verdicts (id, created_at, decision, data) VALUES (?, ?, ?, ?)",
                (
                    verdict.id,
                    verdict.created_at.isoformat(),
                    verdict.decision.value,
                    verdict.model_dump_json(exclude={"feedback"}),  # feedback has its own table
                ),
            )

    def get(self, verdict_id: str) -> VerdictResult | None:
        with self._lock:
            row = self._conn.execute(f"{_SELECT} WHERE v.id = ?", (verdict_id,)).fetchone()
        return _hydrate(row) if row else None

    def list(self, *, escalated_only: bool = False, limit: int = 50) -> list[VerdictResult]:
        query = _SELECT
        params: tuple[object, ...] = ()
        if escalated_only:
            query += " WHERE v.decision = ?"
            params = (Decision.ESCALATED.value,)
        query += " ORDER BY v.created_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (*params, max(1, min(limit, 500)))).fetchall()
        return [_hydrate(r) for r in rows]

    def save_feedback(self, verdict_id: str, feedback: RecordedFeedback) -> None:
        """Upsert: the latest feedback on a verdict replaces the previous one."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO verdict_feedback (verdict_id, outcome, recorded_at, data) "
                "VALUES (?, ?, ?, ?)",
                (verdict_id, feedback.outcome, feedback.recorded_at.isoformat(), feedback.model_dump_json()),
            )

    def feedback_stats(self) -> FeedbackStats:
        query = (
            "SELECT v.decision, json_extract(v.data, '$.risk_level'), f.outcome, COUNT(*) FROM verdicts v "
            "LEFT JOIN verdict_feedback f ON f.verdict_id = v.id GROUP BY 1, 2, 3"
        )
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return FeedbackStats.from_counts(rows)

    def summary(self, window: int = 1_000) -> VerdictSummary:
        """Decisions, latency percentiles, cost and models over the `window` most recent verdicts."""
        window = max(1, min(window, MAX_SUMMARY_WINDOW))
        with self._lock:
            rows = self._conn.execute(_SUMMARY, (window,)).fetchall()
        return VerdictSummary.from_rows(rows, window=window)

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

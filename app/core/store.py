"""SQLite stores (stdlib sqlite3, lock-protected): verdicts (one JSON column each) and Idempotency-Keys.

Feedback lives in its own table (one row per verdict, latest wins), so rewriting a verdict (resolve) never
loses feedback recorded meanwhile, and agreement stats are one GROUP BY.
"""

from __future__ import annotations

import builtins
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from app.schemas import (
    Decision,
    FeedbackStats,
    RecordedFeedback,
    VerdictFilter,
    VerdictResult,
    VerdictSummary,
)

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
    "SELECT v.decision, json_extract(v.data, '$.latency_ms'), json_extract(v.data, '$.usage.cost_usd'), "
    "json_extract(v.data, '$.usage.provider'), json_extract(v.data, '$.usage.model'), "
    "json_extract(v.data, '$.usage.fallback_reason') IS NOT NULL FROM verdicts v"
)
_FEEDBACK_COUNTS = (
    "SELECT v.decision, json_extract(v.data, '$.risk_level'), json_extract(v.data, '$.basis'), f.outcome, "
    "COUNT(*) FROM verdicts v "
    "LEFT JOIN verdict_feedback f ON f.verdict_id = v.id"
)
MAX_SUMMARY_WINDOW = 5_000
MAX_AGENTS = 100


def _where(filters: VerdictFilter | None, *extra: tuple[str, object]) -> tuple[str, list[object]]:
    """A WHERE clause over `verdicts v` for a filter (plus extra (clause, param) pairs). Values are bound
    parameters, never formatted into the SQL."""
    clauses = [c for c, _ in extra]
    params: list[object] = [p for _, p in extra]
    f = filters or VerdictFilter()
    if f.agent is not None:
        clauses.append("json_extract(v.data, '$.source.agent') = ?")
        params.append(f.agent)
    if f.scope is not None:
        clauses.append("EXISTS (SELECT 1 FROM json_each(v.data, '$.scopes') WHERE json_each.value = ?)")
        params.append(f.scope)
    if f.mode is not None:
        clauses.append("json_extract(v.data, '$.mode') = ?")
        params.append(f.mode.value)
    if f.provider is not None:
        clauses.append("json_extract(v.data, '$.usage.provider') = ?")
        params.append(f.provider)
    if f.basis is not None:
        clauses.append("json_extract(v.data, '$.basis') = ?")
        params.append(f.basis)
    # julianday parses the stored ISO timestamps with their offset, so the comparison is by instant.
    if f.since is not None:
        clauses.append("julianday(v.created_at) >= julianday(?)")
        params.append(f.since.isoformat())
    if f.until is not None:
        clauses.append("julianday(v.created_at) < julianday(?)")
        params.append(f.until.isoformat())
    return (f" WHERE {' AND '.join(clauses)}" if clauses else ""), params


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

    def list(
        self, *, escalated_only: bool = False, limit: int = 50, filters: VerdictFilter | None = None
    ) -> list[VerdictResult]:
        extra = [("v.decision = ?", Decision.ESCALATED.value)] if escalated_only else []
        where, params = _where(filters, *extra)
        query = f"{_SELECT}{where} ORDER BY v.created_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (*params, max(1, min(limit, 500)))).fetchall()
        return [_hydrate(r) for r in rows]

    def agents(self, limit: int = MAX_AGENTS) -> builtins.list[str]:
        """Distinct `source.agent` values, most recently seen first (the Stats tab's agent filter)."""
        query = (
            "SELECT json_extract(data, '$.source.agent') FROM verdicts "
            "WHERE json_extract(data, '$.source.agent') IS NOT NULL "
            "GROUP BY 1 ORDER BY MAX(created_at) DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(query, (max(1, min(limit, MAX_AGENTS)),)).fetchall()
        return [str(r[0]) for r in rows]

    def save_feedback(self, verdict_id: str, feedback: RecordedFeedback) -> None:
        """Upsert: the latest feedback on a verdict replaces the previous one."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO verdict_feedback (verdict_id, outcome, recorded_at, data) "
                "VALUES (?, ?, ?, ?)",
                (verdict_id, feedback.outcome, feedback.recorded_at.isoformat(), feedback.model_dump_json()),
            )

    def feedback_stats(self, filters: VerdictFilter | None = None) -> FeedbackStats:
        where, params = _where(filters)
        with self._lock:
            rows = self._conn.execute(f"{_FEEDBACK_COUNTS}{where} GROUP BY 1, 2, 3, 4", params).fetchall()
        return FeedbackStats.from_counts(rows)

    def summary(self, window: int = 1_000, filters: VerdictFilter | None = None) -> VerdictSummary:
        """Decisions, latency percentiles, cost and models over the `window` most recent matching verdicts."""
        window = max(1, min(window, MAX_SUMMARY_WINDOW))
        where, params = _where(filters)
        with self._lock:
            rows = self._conn.execute(
                f"{_SUMMARY}{where} ORDER BY v.created_at DESC LIMIT ?", (*params, window)
            ).fetchall()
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

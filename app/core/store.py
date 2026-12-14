"""SQLite verdict store (stdlib sqlite3, one JSON column per verdict, lock-protected)."""

from __future__ import annotations

import sqlite3
import threading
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

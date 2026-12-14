"""Daily USD budget guard. When exceeded, the engine downgrades to the offline heuristic provider."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


class BudgetGuard:
    """Thread-safe spend tracker for the current UTC day, optionally persisted to a small JSON file."""

    def __init__(self, daily_limit_usd: float, path: Path | None = None) -> None:
        self._limit = daily_limit_usd
        self._path = path
        self._lock = threading.Lock()
        self._day = _today()
        self._spent = 0.0
        self._load()

    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("day") == self._day:
            self._spent = float(data.get("spent_usd", 0.0))

    def _persist(self) -> None:
        if not self._path:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps({"day": self._day, "spent_usd": self._spent}), encoding="utf-8")
        except OSError:
            pass  # persistence is best effort; the in-process counter still protects this process

    def _roll_day(self) -> None:
        today = _today()
        if today != self._day:
            self._day, self._spent = today, 0.0

    def add(self, cost_usd: float) -> None:
        if cost_usd <= 0:
            return
        with self._lock:
            self._roll_day()
            self._spent += cost_usd
            self._persist()

    def spent_today(self) -> float:
        with self._lock:
            self._roll_day()
            return self._spent

    def exceeded(self) -> bool:
        return self.spent_today() >= self._limit

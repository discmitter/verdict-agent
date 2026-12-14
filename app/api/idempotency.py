"""In-memory Idempotency-Key store for POST /verdicts (single instance).

- first request with a key runs the agent; its result is stored for `ttl_s`
- a replay with the same key and the same body returns the stored result (never re-runs)
- a concurrent duplicate awaits the in-flight future instead of running twice
- the same key with a different body is a client error (IdempotencyConflictError)
- a failed run releases the key so the client can retry
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.schemas import VerdictResult


class IdempotencyConflictError(Exception):
    """The key was already used with a different request body."""


class IdempotentRunAbortedError(Exception):
    """The original request holding this key was cancelled before it finished; retry."""


@dataclass
class _Entry:
    body_hash: str
    future: asyncio.Future[VerdictResult]
    created_at: float


class IdempotencyStore:
    def __init__(
        self, ttl_s: float, clock: Callable[[], float] = time.monotonic, max_entries: int = 5_000
    ) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._lock = asyncio.Lock()

    async def run(
        self, key: str, body_hash: str, compute: Callable[[], Awaitable[VerdictResult]]
    ) -> tuple[VerdictResult, bool]:
        """Return (result, replayed)."""
        async with self._lock:
            self._evict_expired()
            entry = self._entries.get(key)
            if entry is not None:
                if entry.body_hash != body_hash:
                    raise IdempotencyConflictError(key)
                future = entry.future
            else:
                future = asyncio.get_running_loop().create_future()
                self._entries[key] = _Entry(body_hash, future, self._clock())
        if entry is not None:
            return await asyncio.shield(future), True
        return await self._compute(key, future, compute), False

    async def _compute(
        self,
        key: str,
        future: asyncio.Future[VerdictResult],
        compute: Callable[[], Awaitable[VerdictResult]],
    ) -> VerdictResult:
        try:
            result = await compute()
        except BaseException as exc:
            async with self._lock:
                self._entries.pop(key, None)
            waiter_exc = exc if isinstance(exc, Exception) else IdempotentRunAbortedError(key)
            future.set_exception(waiter_exc)
            future.exception()  # mark retrieved: avoids "exception never retrieved" noise
            raise
        future.set_result(result)
        return result

    def _evict_expired(self) -> None:
        now = self._clock()
        expired = [
            k for k, e in self._entries.items() if e.future.done() and now - e.created_at >= self._ttl_s
        ]
        for key in expired:
            del self._entries[key]
        # Hard cap: each entry holds a full VerdictResult for up to ttl_s (24 h), and keys are client-chosen.
        # Drop the oldest finished entries (dicts keep insertion order); in-flight runs are never dropped.
        overflow = len(self._entries) - self._max_entries
        if overflow > 0:
            oldest_done = [k for k, e in self._entries.items() if e.future.done()][:overflow]
            for key in oldest_done:
                del self._entries[key]

    def __len__(self) -> int:
        return len(self._entries)

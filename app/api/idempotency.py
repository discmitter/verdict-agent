"""Durable Idempotency-Key handling for POST /verdicts (one instance).

- first request with a key runs the agent; the key, the body hash and the verdict id are then written to the
  verdicts SQLite database (`IdempotencyRecordStore`) and kept for `ttl_s`
- a replay with the same key and the same body returns the stored verdict (never re-runs), also after a
  restart, as long as the data directory survives it
- a concurrent duplicate awaits the in-flight run instead of running twice (asyncio lock + future map;
  the table's primary key is the second guard)
- the same key with a different body is a client error (IdempotencyConflictError)
- a failed run releases the key so the client can retry

Several replicas do not share the in-flight map: two of them can run the same key once each. See ADR-A15.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.store import IdempotencyRecord, IdempotencyRecordStore
from app.schemas import VerdictResult

logger = logging.getLogger("verdict.api")

LoadVerdict = Callable[[str], Awaitable[VerdictResult | None]]


class IdempotencyConflictError(Exception):
    """The key was already used with a different request body."""


class IdempotentRunAbortedError(Exception):
    """The original request holding this key was cancelled before it finished; retry."""


@dataclass
class _InFlight:
    body_hash: str
    future: asyncio.Future[VerdictResult]


class IdempotencyStore:
    def __init__(
        self, records: IdempotencyRecordStore, ttl_s: float, clock: Callable[[], float] = time.time
    ) -> None:
        self._records = records
        self._ttl_s = ttl_s
        self._clock = clock
        # Runs in progress, plus finished ones whose record could not be written (served from memory).
        self._inflight: dict[str, _InFlight] = {}
        self._lock = asyncio.Lock()

    async def run(
        self,
        key: str,
        body_hash: str,
        compute: Callable[[], Awaitable[VerdictResult]],
        load: LoadVerdict,
    ) -> tuple[VerdictResult, bool]:
        """Return (result, replayed). `load` fetches a stored verdict by id for a replay."""
        async with self._lock:
            pending = self._inflight.get(key)
            if pending is None:
                stored = await self._stored(key, body_hash, load)
                if stored is not None:
                    return stored, True
                future = asyncio.get_running_loop().create_future()
                self._inflight[key] = _InFlight(body_hash, future)
            elif pending.body_hash != body_hash:
                raise IdempotencyConflictError(key)
        if pending is not None:
            return await asyncio.shield(pending.future), True
        return await self._compute(key, body_hash, future, compute), False

    async def _stored(self, key: str, body_hash: str, load: LoadVerdict) -> VerdictResult | None:
        record = await asyncio.to_thread(self._records.get, key, self._not_before())
        if record is None:
            return None
        if record.body_hash != body_hash:
            raise IdempotencyConflictError(key)
        verdict = await load(record.verdict_id)
        if verdict is None:  # the verdict row is gone (data dir edited by hand): run again
            logger.warning("idempotency record points to a missing verdict; running again")
            await asyncio.to_thread(self._records.delete, key)
        return verdict

    async def _compute(
        self,
        key: str,
        body_hash: str,
        future: asyncio.Future[VerdictResult],
        compute: Callable[[], Awaitable[VerdictResult]],
    ) -> VerdictResult:
        try:
            result = await compute()
        except BaseException as exc:
            async with self._lock:
                self._inflight.pop(key, None)
            waiter_exc = exc if isinstance(exc, Exception) else IdempotentRunAbortedError(key)
            future.set_exception(waiter_exc)
            future.exception()  # mark retrieved: avoids "exception never retrieved" noise
            raise
        future.set_result(result)  # waiters first: a failed write below must not leave them hanging
        await self._persist(key, body_hash, result)
        return result

    async def _persist(self, key: str, body_hash: str, result: VerdictResult) -> None:
        record = IdempotencyRecord(body_hash, result.id, self._clock())
        try:
            await asyncio.to_thread(self._records.add, key, record, self._not_before())
        except Exception as exc:  # disk full, locked file ...: keep serving replays from memory
            logger.warning(
                "idempotency record not persisted (%s); replays served from memory", type(exc).__name__
            )
            return
        async with self._lock:
            self._inflight.pop(key, None)  # the durable record answers from now on

    def _not_before(self) -> float:
        return self._clock() - self._ttl_s

    def __len__(self) -> int:
        """Entries held in memory (in-flight runs and unpersisted results), not the durable records."""
        return len(self._inflight)

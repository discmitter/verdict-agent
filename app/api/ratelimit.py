"""Sliding-window rate limiter (single instance, in-memory). Shared by the API and the public UI."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable


class SlidingWindowLimiter:
    """Allows at most `limit` hits per `window_s` per key. Thread-safe (UI handlers run in worker threads)."""

    def __init__(self, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._window_s = window_s
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int) -> float:
        """Record a hit. Returns 0 when allowed, otherwise the seconds until the next slot frees up."""
        now = self._clock()
        with self._lock:
            window = self._hits.setdefault(key, deque())
            while window and now - window[0] >= self._window_s:
                window.popleft()
            if len(window) >= limit:
                return max(self._window_s - (now - window[0]), 0.001)
            window.append(now)
            self._prune(now)
            return 0.0

    def _prune(self, now: float) -> None:
        """Drop idle keys so the map cannot grow without bound."""
        if len(self._hits) < 10_000:
            return
        for key in [k for k, w in self._hits.items() if not w or now - w[-1] >= self._window_s]:
            del self._hits[key]


def retry_after_header(seconds: float) -> str:
    return str(max(1, math.ceil(seconds)))

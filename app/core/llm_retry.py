"""Bounded retries with backoff for transient LLM provider errors (ADR-A23).

A rate limit (429), an overloaded or unavailable model (503, 529) or a timed-out call is usually gone a few
seconds later. Before ADR-A23 the SDKs retried once after ~1.5 s and the offline fallback took over, so a
short demand spike turned a real verdict into an escalation. Here the app owns those retries (the SDKs'
own are switched off, so nothing retries twice):

- only transient errors are retried; a bad request, a wrong key or a missing model fails at once;
- the wait honours the provider's hint ("retry in 17s", `Retry-After`), capped, else exponential backoff
  with jitter;
- a retry starts only if it can finish before the stage deadline (`LLM_DEADLINE_S`); otherwise the error
  goes straight to the fallback chain, instead of sleeping into a timeout.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.logging import get_logger
from app.schemas import LimitHit

log = get_logger(__name__)

TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504, 529})
# Type-name fragments of transient errors across SDKs: httpx ReadTimeout, anthropic RateLimitError /
# OverloadedError / APIConnectionError, LangChain's GoogleRateLimitError / GoogleConnectionError.
TRANSIENT_TYPES = (
    "Timeout",
    "RateLimit",
    "Overloaded",
    "Connection",
    "ServiceUnavailable",
    "ResourceExhausted",
)
TRANSIENT_MARKERS = ("RESOURCE_EXHAUSTED", "UNAVAILABLE", "overloaded_error", "high demand", "rate limit")
RATE_LIMIT_MARKERS = ("resource_exhausted", "rate limit", "quota", "too many requests")

BACKOFF_BASE_S = 2.0  # first retry after 1-2 s, then 2-4 s, 4-8 s ... (full jitter on the upper half)
MIN_CALL_S = 1.0  # time a retried call needs at least; a retry that cannot get it is not started

_STATUS_IN_TEXT = re.compile(r"\((\d{3})\)|\b(?:code|status)[\"']?\s*[:=]\s*(\d{3})\b")
_HINTS = (
    re.compile(r"retry in\s+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE),  # Gemini: "Please retry in 17.8s."
    re.compile(r"retryDelay[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)s"),  # Gemini RetryInfo detail
    re.compile(r"retry after\s+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE),  # our own reason labels
)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """The exception and what it wraps: LangChain re-raises SDK errors `from` the original."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def status_code(exc: BaseException) -> int | None:
    for e in _chain(exc):
        for value in (
            getattr(e, "status_code", None),
            getattr(e, "code", None),
            getattr(getattr(e, "response", None), "status_code", None),
        ):
            if isinstance(value, int) and 100 <= value < 600:
                return value
        match = _STATUS_IN_TEXT.search(str(e))
        if match:
            return int(match.group(1) or match.group(2))
    return None


def is_transient(exc: BaseException) -> bool:
    """Worth retrying: rate limits, overload, unavailability, timeouts. Never a 4xx client error."""
    code = status_code(exc)
    if code is not None:
        return code in TRANSIENT_STATUS
    for e in _chain(exc):
        if isinstance(e, TimeoutError) or any(t in type(e).__name__ for t in TRANSIENT_TYPES):
            return True
        text = str(e)
        if any(m.lower() in text.lower() for m in TRANSIENT_MARKERS):
            return True
    return False


def _header_hint(e: BaseException) -> float | None:
    headers: Any = getattr(getattr(e, "response", None), "headers", None)
    if not headers:
        return None
    try:
        if (ms := headers.get("retry-after-ms")) is not None:
            return float(ms) / 1000
        if (s := headers.get("retry-after")) is not None:
            return float(s)
    except (TypeError, ValueError):  # an HTTP date or garbage: fall back to backoff
        return None
    return None


def retry_hint_in_text(text: str) -> float | None:
    """A retry hint written in an error message ("Please retry in 17.8s."), in seconds."""
    for pattern in _HINTS:
        if match := pattern.search(text):
            return float(match.group(1))
    return None


def retry_after_s(exc: BaseException) -> float | None:
    """The provider's own hint for when to retry, in seconds, if it gave one."""
    for e in _chain(exc):
        if (hint := _header_hint(e)) is not None:
            return max(0.0, hint)
        if (hint := retry_hint_in_text(str(e))) is not None:
            return hint
    return None


def is_rate_limit(exc: BaseException) -> bool:
    """A 429 / RESOURCE_EXHAUSTED: the caller's quota, not an outage (503 and 529 are not limits)."""
    code = status_code(exc)
    if code is not None:
        return code == 429
    for e in _chain(exc):
        if any(t in type(e).__name__ for t in ("RateLimit", "ResourceExhausted")):
            return True
        if any(m in str(e).lower() for m in RATE_LIMIT_MARKERS):
            return True
    return False


def rate_limit_hit(
    exc: BaseException, provider: str, model: str, now: datetime | None = None
) -> LimitHit | None:
    """The limit behind a failed call as data (ADR-A27), or None when the failure was not a rate limit."""
    if not is_rate_limit(exc):
        return None
    hint = retry_after_s(exc)
    when = (now or datetime.now(UTC)) + timedelta(seconds=hint) if hint is not None else None
    return LimitHit(
        provider=provider,
        model=model,
        kind="rate_limit",
        resets_at=when,
        retry_after_s=round(hint) if hint is not None else None,
        message=f"{provider}/{model}: rate limited ({failure_label(exc)})",
    )


def failure_label(exc: BaseException) -> str:
    """Short, content-free label for logs and `fallback_reason`; carries the retry hint when known."""
    name = "deadline exceeded" if isinstance(exc, TimeoutError) else type(exc).__name__
    hint = retry_after_s(exc)
    return f"{name} (retry after {hint:.0f}s)" if hint is not None else name


def backoff_s(attempt: int, exc: BaseException, max_wait_s: float, jitter: Callable[[], float]) -> float:
    """Wait before retry number `attempt + 1`: the provider's hint, else exponential backoff with jitter."""
    hint = retry_after_s(exc)
    if hint is not None:
        return min(hint, max_wait_s)
    upper = min(BACKOFF_BASE_S * 2**attempt, max_wait_s)
    return upper * (0.5 + 0.5 * jitter())


async def with_retries[T](
    call: Callable[[], Awaitable[T]],
    *,
    retries: int,
    max_wait_s: float,
    deadline_at: float | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    jitter: Callable[[], float] = random.random,
) -> T:
    """Run `call`; on a transient error, wait and run it again, at most `retries` more times.

    `deadline_at` (a `clock()` value) is the stage deadline: a retry that cannot start, wait and still get
    `MIN_CALL_S` before it is skipped and the error is raised, so the fallback answers in time.
    """
    attempt = 0
    while True:
        try:
            return await call()
        except Exception as exc:
            if attempt >= retries or not is_transient(exc):
                raise
            wait = backoff_s(attempt, exc, max_wait_s, jitter)
            if deadline_at is not None and clock() + wait + MIN_CALL_S >= deadline_at:
                log.warning("llm_retry_skipped", reason="stage deadline", error=failure_label(exc))
                raise
            attempt += 1
            log.warning("llm_retry", attempt=attempt, wait_s=round(wait, 1), error=failure_label(exc))
            await sleep(wait)

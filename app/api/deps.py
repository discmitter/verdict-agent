"""FastAPI dependencies: settings, engine, API-key auth and rate limiting. All overridable in tests."""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status

from app.api.idempotency import IdempotencyStore
from app.api.ratelimit import SlidingWindowLimiter, retry_after_header
from app.core.store import IdempotencyRecordStore
from app.engine import VerdictEngine

logger = logging.getLogger("verdict.api")
_idempotency_init_lock = threading.Lock()

# Seconds a client should wait before retrying while the engine warms up (KB seeding takes ~20-60 s).
STARTING_RETRY_AFTER_S = 10


def get_settings_dep() -> Any:
    from app.core.config import get_settings  # lazy: settings module is owned by the engine package

    return get_settings()


def get_engine_dep() -> VerdictEngine:
    from app.engine import get_engine

    try:
        return get_engine()
    except Exception as exc:
        logger.exception("engine unavailable")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Engine unavailable, retry later") from exc


def engine_is_starting(request: Request) -> bool:
    """True while the startup warm-up still builds the engine (embedder, vector store, KB seed)."""
    return getattr(request.app.state, "engine_status", "ready") == "starting"


def require_engine_ready(request: Request) -> None:
    """Fail fast while the engine warms up: 503 + Retry-After instead of blocking on the engine build.

    Without this, a request during warm-up waits on the engine singleton for as long as seeding takes.
    Only the `starting` state is rejected; after a failed warm-up (`error`) requests retry the build lazily.
    """
    if engine_is_starting(request):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Engine is starting (indexing the knowledge base); retry in {STARTING_RETRY_AFTER_S} s",
            headers={"Retry-After": str(STARTING_RETRY_AFTER_S)},
        )


SettingsDep = Annotated[Any, Depends(get_settings_dep)]
EngineDep = Annotated[VerdictEngine, Depends(get_engine_dep)]


def client_ip(host: str | None, forwarded_for: str | None, trusted_hops: int = 0) -> str:
    """Client address for rate limiting.

    X-Forwarded-For is client-controlled: only the last `trusted_hops` entries come from our own proxies.
    With N trusted proxies the client is the N-th entry from the right; anything left of it is attacker input.
    With 0 trusted hops (or a header shorter than expected) the socket peer is used.
    """
    if trusted_hops > 0 and forwarded_for:
        hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
        if len(hops) >= trusted_hops:
            return hops[-trusted_hops]
    return host or "unknown"


def is_valid_api_key(candidate: str | None, keys: list[str]) -> bool:
    if not candidate:
        return False
    supplied = candidate.encode()
    # Compare against every key (no early exit) so timing does not reveal which key matched.
    matches = [hmac.compare_digest(supplied, k.encode()) for k in keys if k]
    return any(matches)


def _limiter(request: Request) -> SlidingWindowLimiter:
    state = request.app.state
    if getattr(state, "api_limiter", None) is None:
        state.api_limiter = SlidingWindowLimiter()
    return state.api_limiter


def get_idempotency_store(request: Request, settings: SettingsDep) -> IdempotencyStore:
    """One store per app. Sync dependencies run in worker threads, so the lazy build takes a lock."""
    state = request.app.state
    with _idempotency_init_lock:
        if getattr(state, "idempotency_store", None) is None:
            records = IdempotencyRecordStore(settings.verdicts_db)  # same SQLite file as the verdicts
            state.idempotency_store = IdempotencyStore(records, ttl_s=float(settings.idempotency_ttl_s))
        return state.idempotency_store


async def require_api_key(
    request: Request,
    settings: SettingsDep,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> str:
    """Rate-limit (per key, or per IP when unauthenticated), then authenticate. Returns the principal."""
    keys: list[str] = list(settings.verdict_api_keys or [])
    authenticated = is_valid_api_key(x_api_key, keys)
    if authenticated and x_api_key:
        principal = "key:" + hashlib.sha256(x_api_key.encode()).hexdigest()[:16]
    else:
        principal = "ip:" + client_ip(
            request.client.host if request.client else None,
            request.headers.get("x-forwarded-for"),
            int(getattr(settings, "trusted_proxy_hops", 0)),
        )
    wait_s = _limiter(request).hit(principal, int(settings.rate_limit_per_minute))
    if wait_s:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Rate limit exceeded",
            headers={"Retry-After": retry_after_header(wait_s)},
        )
    if not authenticated:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Missing or invalid X-API-Key",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    return principal


Principal = Annotated[str, Depends(require_api_key)]

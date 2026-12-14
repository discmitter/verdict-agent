"""HTTP API (/api/v1): auth, idempotency, rate limiting."""

from app.api.routes import router

__all__ = ["router"]

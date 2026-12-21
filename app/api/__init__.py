"""HTTP API (/api/v1): auth, idempotency, rate limiting."""

from fastapi import APIRouter

from app.api import config, routes

router = APIRouter()
router.include_router(routes.router)
router.include_router(config.router)  # its own router: served while the engine warms up

__all__ = ["router"]

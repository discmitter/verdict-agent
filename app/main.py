"""ASGI entrypoint: FastAPI (/api/v1, /docs, /healthz, /readyz) + Gradio UI mounted at "/". Port 7860."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api import router as api_router
from app.api.deps import STARTING_RETRY_AFTER_S, engine_is_starting, get_engine_dep, get_settings_dep
from app.core.config import get_settings
from app.core.telemetry import disable_library_telemetry, telemetry_status
from app.core.versions import current_version, get_update_checker, update_check_enabled, update_status

logger = logging.getLogger("verdict.main")

__version__ = current_version()  # the version lives only in the package metadata (pyproject.toml)


async def _warm_engine(app: FastAPI) -> None:
    """Build the engine (embedder, vector store, seed KB) off the event loop; failures do not block."""
    try:
        from app.engine import get_engine

        await asyncio.to_thread(get_engine)
        app.state.engine_status = "ready"
        logger.info("engine warm-up complete")
    except Exception:
        app.state.engine_status = "error"
        logger.exception("engine warm-up failed; requests will retry lazily")


def _lifespan(warm_engine: bool):  # type: ignore[no-untyped-def]
    """`warm_engine` is the real server: build the engine and start the daily update check (ADR-A34)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        update_task: asyncio.Task[None] | None = None
        if warm_engine:
            app.state.engine_status = "starting"
            app.state.warmup_task = asyncio.create_task(_warm_engine(app))
            if update_check_enabled(get_settings()):
                update_task = asyncio.create_task(get_update_checker().run())
        yield
        if update_task:
            update_task.cancel()

    return lifespan


async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled error on %s %s: %s", request.method, request.url.path, type(exc).__name__)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


async def _engine_state(request: Request) -> tuple[str, int | None]:
    """The engine's state for both probes: (`ok`, document count), (`starting`, None) or (`degraded`, None).

    `starting` answers at once and never waits on the warm-up. Otherwise the engine is asked for its
    documents, which also retries a failed warm-up lazily; a success marks the engine ready.
    """
    if engine_is_starting(request):
        return "starting", None
    engine_factory = request.app.dependency_overrides.get(get_engine_dep, get_engine_dep)
    try:
        engine = await run_in_threadpool(engine_factory)
        documents = len(await run_in_threadpool(engine.list_documents))
    except Exception as exc:
        logger.warning("health: engine unavailable (%s)", type(exc).__name__)
        return "degraded", None
    request.app.state.engine_status = "ready"
    return "ok", documents


def _health_route(app: FastAPI) -> None:
    @app.get("/healthz", tags=["ops"])
    async def healthz(request: Request, settings: Any = Depends(get_settings_dep)) -> JSONResponse:  # noqa: B008
        """Liveness: 200 while the process is up, also while the engine starts. 503 only when it failed."""
        body: dict[str, Any] = {
            "status": "ok",
            "version": __version__,
            "provider": str(settings.llm_provider),
            "documents": None,
            "telemetry": telemetry_status(
                settings
            ),  # "blocked" lists exporters TELEMETRY_ALLOWED=false stops
        }
        update = update_status(settings)  # null while UPDATE_CHECK is off or has no answer yet
        body["latest_version"] = update.latest_version
        body["update_available"] = update.update_available
        body["status"], body["documents"] = await _engine_state(request)
        return JSONResponse(body, status_code=503 if body["status"] == "degraded" else 200)

    @app.get("/readyz", tags=["ops"])
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: 200 only once the engine is built and answers; 503 while it starts or failed."""
        state, _ = await _engine_state(request)
        if state == "ok":
            return JSONResponse({"status": state})
        headers = {"Retry-After": str(STARTING_RETRY_AFTER_S)} if state == "starting" else None
        return JSONResponse({"status": state}, status_code=503, headers=headers)


def create_app(*, with_ui: bool = True, warm_engine: bool = True) -> FastAPI:
    app = FastAPI(
        title="verdict-agent",
        version=__version__,
        description=(
            "Model-agnostic engineering verdict service: resolves low-risk PR decisions and incident triage "
            "from a Markdown knowledge base, escalating risky calls to a human. Auth: `X-API-Key` header. "
            "Documentation: https://discmitter.github.io/verdict-agent/"
        ),
        docs_url="/docs",
        redoc_url=None,
        lifespan=_lifespan(warm_engine),
    )
    app.add_exception_handler(Exception, _unhandled_error)
    _health_route(app)
    app.include_router(api_router)
    if with_ui:  # must come last: the UI is mounted at "/" and would shadow later routes
        disable_library_telemetry()  # before gradio (and huggingface_hub) is imported
        import gradio as gr

        from app.ui import UI_CSS, UI_THEME, build_ui

        app = gr.mount_gradio_app(app, build_ui(), path="/", theme=UI_THEME, css=UI_CSS, footer_links=[])
    return app


app = create_app()

"""`GET /api/v1/config`: limits and deadlines a client needs to validate itself (ADR-A28).

Behind the API key like the rest of /api/v1, but not behind the warm-up check: the answer comes from the
settings, so a client can validate itself while the engine is still seeding.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import SettingsDep, require_api_key
from app.core.server_config import recommended_client_timeout_s, worst_case_verdict_s
from app.core.telemetry import telemetry_status
from app.core.versions import update_status
from app.rag.embeddings import KNOWN_MODELS, HashingEmbedder
from app.schemas import MAX_CONTEXT_CHARS, CliEngineInfo, ServerConfig

router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)])


def _version() -> str:
    try:
        return version("verdict-agent")
    except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
        return "0+unknown"


def _min_score(settings: Any) -> float | None:
    if settings.embedding_min_score is not None:
        return float(settings.embedding_min_score)
    if settings.embedding_backend == "hashing":
        return HashingEmbedder.min_score
    known = KNOWN_MODELS.get(settings.embedding_model)
    return known.min_score if known else None


def build_server_config(settings: Any) -> ServerConfig:
    from app.graph.nodes import MAX_CITATIONS, MAX_CITATIONS_UPFRONT  # lazy: the graph stack is heavy

    provider = settings.llm_provider
    cli = provider == "cli"
    api = provider in ("anthropic", "google")
    fallbacks: list[str] = []
    if provider == "anthropic" and settings.anthropic_fallback_model:
        fallbacks.append(settings.anthropic_fallback_model)
    if api and settings.fallback_provider not in ("heuristic", provider):
        fallbacks.append(str(settings.fallback_provider))
    engines = [
        CliEngineInfo(
            name=name,
            model=(
                settings.cli_engine_settings.get(name).model if name in settings.cli_engine_settings else None
            ),
            timeout_s=settings.cli_timeout_s,
        )
        for name in settings.cli_engines
    ]
    active = telemetry_status(settings)["active"]
    update = update_status(settings)
    return ServerConfig(
        version=_version(),
        provider=provider,
        model=(settings.anthropic_model if provider == "anthropic" else settings.google_model)
        if api
        else None,
        fallback_models=fallbacks,
        fallback_provider=settings.fallback_provider,
        cli_engines=engines if cli else [],
        cli_deadline_s=settings.cli_deadline_s if cli else None,
        llm_deadline_s=settings.llm_deadline_s,
        llm_max_retries=settings.llm_max_retries,
        max_tool_iterations=settings.max_tool_iterations,
        max_context_chars=MAX_CONTEXT_CHARS,
        prompt_context_chars=settings.prompt_context_chars,
        retrieval_mode=settings.retrieval_mode,
        retrieval_k=settings.retrieval_k,
        snippet_chars=settings.snippet_chars,
        section_chars=settings.section_chars,
        max_citations=MAX_CITATIONS_UPFRONT if cli else MAX_CITATIONS,
        max_citations_per_source=settings.max_citations_per_source,
        embedding_backend=settings.embedding_backend,
        embedding_model=settings.embedding_model if settings.embedding_backend == "fastembed" else "hashing",
        embedding_min_score=_min_score(settings),
        min_confidence=settings.min_confidence,
        default_response_language=settings.default_response_language,
        adr_writeback=settings.adr_writeback,
        telemetry_backend=", ".join(active) or "none",
        worst_case_verdict_s=worst_case_verdict_s(settings),
        recommended_client_timeout_s=recommended_client_timeout_s(settings),
        latest_version=update.latest_version,
        update_available=update.update_available,
    )


@router.get("/config", response_model=ServerConfig, tags=["ops"])
async def server_config(settings: SettingsDep) -> ServerConfig:
    """Provider, CLI engines, deadlines and limits, and the client timeout this server needs. No secrets.

    Check it once at start-up: your HTTP timeout should be at least `recommended_client_timeout_s`, and
    `allowed_engines` should name engines from `cli_engines` (a request naming none of them gets a 422).
    """
    return build_server_config(settings)

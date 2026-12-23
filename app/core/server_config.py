"""What a client needs to validate itself against a server (`GET /api/v1/config`, ADR-A28).

Shared by the API (which serves it and rejects requests that cannot be served) and the local CLI and MCP
server (which check the same rules before running the engine in process).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from app.core.versions import compatibility_warning, current_version
from app.schemas import ServerConfig

CONFIG_PATH = "/api/v1/config"
CONFIG_TIMEOUT_S = 10.0  # the config is read from settings: no reason to wait long for it

# Retrieval, embedding, tool runs and bookkeeping around the LLM stages of one verdict.
SERVER_OVERHEAD_S = 10.0
# Network and queueing between a client and the server, on top of the server's worst case.
CLIENT_MARGIN_S = 20.0


def worst_case_verdict_s(settings: Any) -> float:
    """Longest a verdict can take on the server, from its stage deadlines.

    API providers: `investigate` and `decide`, each capped by LLM_DEADLINE_S (retries and fallback models
    included). CLI engines: no `investigate`; `decide` is capped by CLI_DEADLINE_S across every engine it
    tries. The offline heuristic answers in milliseconds.
    """
    provider = settings.llm_provider
    if provider == "cli":
        stages = float(settings.cli_deadline_s)
    elif provider == "heuristic":
        stages = 0.0
    else:
        stages = 2 * float(settings.llm_deadline_s)
    return stages + SERVER_OVERHEAD_S


def recommended_client_timeout_s(settings: Any) -> float:
    """The shortest client timeout that cannot cut off a verdict the server is still allowed to finish."""
    return float(math.ceil((worst_case_verdict_s(settings) + CLIENT_MARGIN_S) / 10) * 10)


def allowed_engines_error(settings: Any, allowed: Sequence[str]) -> str | None:
    """A request whose `allowed_engines` names no configured CLI engine can never be served.

    That is a configuration error, not a decision, so it is rejected (HTTP 422) instead of producing an
    ESCALATED verdict. API providers ignore `allowed_engines`, so nothing is checked for them. An engine
    that is configured but not installed is a runtime state and still escalates.
    """
    if settings.llm_provider != "cli" or not allowed:
        return None
    return engines_mismatch(settings.llm_provider, list(settings.cli_engines), allowed)


def engines_mismatch(provider: str, configured: Sequence[str], allowed: Sequence[str]) -> str | None:
    """`allowed_engines_error` from a server's published config (`GET /config`) instead of settings."""
    if provider != "cli" or not allowed or set(allowed) & set(configured):
        return None
    return (
        f"none of the allowed engines ({', '.join(allowed)}) is configured "
        f"(CLI_ENGINES: {', '.join(configured) or 'none'})"
    )


def check_client(
    config: ServerConfig, allowed: Sequence[str], timeout_s: float
) -> tuple[str | None, str | None]:
    """(warning, error) for a remote client about to send a request: a too short timeout only warns, an
    `allowed_engines` the server cannot serve is an error (the server would answer 422)."""
    configured = [e.name for e in config.cli_engines]
    return (
        client_timeout_warning(timeout_s, config.recommended_client_timeout_s),
        engines_mismatch(config.provider, configured, allowed),
    )


def client_timeout_warning(timeout_s: float, recommended_s: float) -> str | None:
    """A client-side warning when its timeout can cut off a verdict the server may still finish."""
    if timeout_s >= recommended_s:
        return None
    return (
        f"the client timeout ({timeout_s:g} s) is below the server's recommended {recommended_s:g} s: a slow "
        "verdict may be cut off (raise --timeout or VERDICT_CLIENT_TIMEOUT_S)"
    )


def version_warning(config: ServerConfig, client_version: str | None = None) -> str | None:
    """A client-side warning when this client and the server are releases that may not match (ADR-A34)."""
    return compatibility_warning(client_version or current_version(), config.version)

"""Structured JSON logging (structlog), optional Langfuse tracing callbacks and the telemetry switch.

Logs go to stderr: stdout belongs to program output (the CLI prints `--json` results there, piped to jq),
and container platforms collect both streams anyway.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

import structlog

from app.core.config import Settings

_configured = False


def configure_logging(level: str = "INFO") -> None:
    global _configured
    if _configured:
        return
    log_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(stream=sys.stderr, level=log_level, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )
    _configured = True


def get_logger(name: str = "verdict") -> Any:
    return structlog.get_logger(name)


# LangChain traces to LangSmith on its own when one of these is "true": an inherited env var is enough.
LANGSMITH_TRACING_ENV = (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_V2",
)


def configured_exporters(settings: Settings) -> list[str]:
    """Trace exporters the environment asks for, whether or not TELEMETRY_ALLOWED lets them run."""
    found: list[str] = []
    if settings.langfuse_public_key and settings.langfuse_secret_key:
        found.append("langfuse")
    if any(os.environ.get(name, "").strip().lower() == "true" for name in LANGSMITH_TRACING_ENV):
        found.append("langsmith")
    return found


def telemetry_status(settings: Settings) -> dict[str, Any]:
    """`active`: exporters that may send traces; `blocked`: configured, but suppressed by the switch."""
    configured = configured_exporters(settings)
    allowed = settings.telemetry_allowed
    return {
        "allowed": allowed,
        "active": configured if allowed else [],
        "blocked": [] if allowed else configured,
    }


# Usage statistics that libraries send on their own (not trace content): Gradio's analytics when the UI is
# built, Hugging Face Hub's telemetry on model downloads. They read these env vars at call or import time.
LIBRARY_TELEMETRY_OFF = {"GRADIO_ANALYTICS_ENABLED": "False", "HF_HUB_DISABLE_TELEMETRY": "1"}


def disable_library_telemetry(settings: Settings) -> None:
    """With TELEMETRY_ALLOWED=false, switch off library usage statistics. Call before gradio is imported."""
    if settings.telemetry_allowed:
        return
    os.environ.update(LIBRARY_TELEMETRY_OFF)
    hub: Any = sys.modules.get("huggingface_hub.constants")
    if hub is not None:  # already imported: it read the env var at import time
        hub.HF_HUB_DISABLE_TELEMETRY = True


def _disable_langsmith() -> None:
    try:
        import langsmith  # installed with langchain-core
    except ImportError:  # nothing installed that could trace
        return
    # Process-wide and checked before the env vars. Deliberately not wrapped: if this langsmith cannot be
    # switched off, building the engine fails (fail closed) rather than tracing against the operator's will.
    langsmith.configure(enabled=False)


def enforce_telemetry_policy(settings: Settings) -> dict[str, Any]:
    """Apply TELEMETRY_ALLOWED before any model is built; warn when it suppresses configured exporters."""
    status = telemetry_status(settings)
    if not settings.telemetry_allowed:
        _disable_langsmith()
        disable_library_telemetry(settings)
        if status["blocked"]:
            get_logger().warning(
                "telemetry_blocked",
                exporters=status["blocked"],
                reason="TELEMETRY_ALLOWED=false: tracing keys or env vars are set, but no traces are sent",
            )
    return status


def langfuse_callbacks(settings: Settings) -> list[Any]:
    """Return a Langfuse LangChain callback handler when keys are configured; never required."""
    if not settings.telemetry_allowed:  # checked first: present keys must not matter
        return []
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        return []
    try:
        from langfuse import Langfuse
        from langfuse.langchain import CallbackHandler

        public_key = settings.langfuse_public_key.get_secret_value()
        Langfuse(
            public_key=public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
            host=settings.langfuse_host,
            timeout=10,
        )
        return [CallbackHandler(public_key=public_key)]
    except Exception as exc:  # observability must never break the request path
        get_logger().warning("langfuse_disabled", error=type(exc).__name__)
        return []

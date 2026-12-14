"""Structured JSON logging (structlog) and optional Langfuse tracing callbacks.

Logs go to stderr: stdout belongs to program output (the CLI prints `--json` results there, piped to jq),
and container platforms collect both streams anyway.
"""

from __future__ import annotations

import logging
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


def langfuse_callbacks(settings: Settings) -> list[Any]:
    """Return a Langfuse LangChain callback handler when keys are configured; never required."""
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

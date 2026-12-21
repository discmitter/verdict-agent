"""Telemetry policy and tracing backends (ADR-A6, ADR-A22).

`TELEMETRY_ALLOWED=false` is the hard switch: no exporter, whatever the backend or the keys. Otherwise
`TRACING_BACKEND` picks the channel: `auto` (Langfuse when both keys are set), `none`, `langfuse` or `otlp`.
The `otlp` backend emits the app's own OpenTelemetry spans (a `verdict` root, one span per graph node, one
per model call), built only from redacted state. Nothing hooks the whole LangGraph run: its input is the
raw request, before `redact_input`, so LangSmith env tracing is switched off in every mode.
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from opentelemetry.trace import NoOpTracer, Span, Status, StatusCode, Tracer

from app.core.config import Settings
from app.core.logging import get_logger

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter

    from app.schemas import TraceStep, Usage, VerdictResult

# LangChain traces to LangSmith on its own when one of these is "true": an inherited env var is enough.
LANGSMITH_TRACING_ENV = (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_V2",
)

# Usage statistics that libraries send on their own (not trace content): Gradio's analytics when the UI is
# built, Hugging Face Hub's telemetry on model downloads. They read these env vars at call or import time.
LIBRARY_TELEMETRY_OFF = {"GRADIO_ANALYTICS_ENABLED": "False", "HF_HUB_DISABLE_TELEMETRY": "1"}

# Standard OTel variables that point the SDK at a collector (headers stay with the SDK, never logged).
OTLP_ENV = ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
OTLP_DEFAULT_ENDPOINT = "http://localhost:4318/v1/traces"  # the OTel SDK's own default for OTLP/HTTP
OTLP_EXPORT_TIMEOUT_S = 10  # per export call; the batch processor runs it off the request path
SERVICE_NAME = "verdict-agent"

# OpenInference attribute names (what Phoenix renders as LLM and chain spans), plus the OTel GenAI ones
# that MLflow, Langfuse and Tempo understand. Written out to avoid a dependency for a few constants.
SPAN_KIND = "openinference.span.kind"
INPUT_VALUE = "input.value"
OUTPUT_VALUE = "output.value"
INPUT_MIME = "input.mime_type"
OUTPUT_MIME = "output.mime_type"
LLM_MODEL = "llm.model_name"
LLM_PROVIDER = "llm.provider"
LLM_PROMPT_TOKENS = "llm.token_count.prompt"
LLM_COMPLETION_TOKENS = "llm.token_count.completion"
LLM_TOTAL_TOKENS = "llm.token_count.total"
LLM_INPUT_MESSAGES = "llm.input_messages"
LLM_OUTPUT_MESSAGES = "llm.output_messages"
GENAI_SYSTEM = "gen_ai.system"
GENAI_MODEL = "gen_ai.request.model"
GENAI_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GENAI_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
# Attributes that carry text from the request or the model; TRACE_CONTENT=none never sets them.
CONTENT_PREFIXES = (INPUT_VALUE, OUTPUT_VALUE, LLM_INPUT_MESSAGES, LLM_OUTPUT_MESSAGES, "verdict.detail")


# ---------------------------------------------------------------- policy


def _langsmith_env_on() -> bool:
    return any(os.environ.get(name, "").strip().lower() == "true" for name in LANGSMITH_TRACING_ENV)


def otlp_endpoint() -> str:
    """The traces endpoint the OTel SDK will use, resolved the way the SDK resolves it."""
    if traces := os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip():
        return traces
    if base := os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return base.rstrip("/") + "/v1/traces"
    return OTLP_DEFAULT_ENDPOINT


def _endpoint_host(url: str) -> str:
    """Host and port only: an endpoint URL may carry credentials or tokens in its path or query."""
    return urlsplit(url).netloc.rsplit("@", 1)[-1]


def configured_exporters(settings: Settings) -> list[str]:
    """Trace exporters the environment asks for, whether or not the policy lets them run."""
    found: list[str] = []
    if settings.langfuse_public_key and settings.langfuse_secret_key:
        found.append("langfuse")
    if _langsmith_env_on():
        found.append("langsmith")
    otlp_env = any(os.environ.get(name, "").strip() for name in OTLP_ENV)
    if settings.tracing_backend == "otlp" or otlp_env:
        found.append("otlp")
    return found


def active_exporters(settings: Settings) -> list[str]:
    """Exporters that may send traces. LangSmith env tracing never does: it would see the raw request."""
    if not settings.telemetry_allowed:
        return []
    configured = configured_exporters(settings)
    backend = settings.tracing_backend
    if backend == "auto":
        return [e for e in configured if e == "langfuse"]
    if backend == "none":
        return []
    return [backend] if backend in configured else []


def telemetry_status(settings: Settings) -> dict[str, Any]:
    """`active`: exporters that may send traces; `blocked`: configured, but stopped by the policy."""
    active = active_exporters(settings)
    status: dict[str, Any] = {
        "allowed": settings.telemetry_allowed,
        "backend": settings.tracing_backend,
        "active": active,
        "blocked": [e for e in configured_exporters(settings) if e not in active],
    }
    if "otlp" in active:
        status["endpoint"] = _endpoint_host(otlp_endpoint())  # host only, never headers or credentials
        status["content"] = settings.trace_content
    return status


def _library_stats_off(settings: Settings) -> bool:
    return not settings.telemetry_allowed or settings.tracing_backend != "auto"


def disable_library_telemetry(settings: Settings) -> None:
    """Switch off library usage statistics when telemetry is off or a backend is explicit (only that
    channel). Call before gradio is imported."""
    if not _library_stats_off(settings):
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
    # switched off, building the engine fails (fail closed) rather than tracing the unredacted graph input.
    langsmith.configure(enabled=False)


def enforce_telemetry_policy(settings: Settings) -> dict[str, Any]:
    """Apply the policy before any model is built; warn when it stops configured exporters."""
    status = telemetry_status(settings)
    _disable_langsmith()  # every mode: a graph-level tracer records the raw request (ADR-A22)
    disable_library_telemetry(settings)
    configure_tracing(settings)
    if status["blocked"]:
        if not settings.telemetry_allowed:
            reason = "TELEMETRY_ALLOWED=false: tracing keys or env vars are set, but no traces are sent"
        else:
            only = ", ".join(status["active"]) or "no exporter"
            reason = f"TRACING_BACKEND={settings.tracing_backend}: only {only} may send traces"
        get_logger().warning("telemetry_blocked", exporters=status["blocked"], reason=reason)
    if settings.tracing_backend == "langfuse" and settings.telemetry_allowed and not status["active"]:
        get_logger().warning("telemetry_backend_unconfigured", backend="langfuse", missing="LANGFUSE_*_KEY")
    return status


def langfuse_callbacks(settings: Settings) -> list[Any]:
    """Return a Langfuse LangChain callback handler when the policy allows it; never required."""
    if "langfuse" not in active_exporters(settings):  # checked first: present keys must not matter
        return []
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):  # active implies both keys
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


# ---------------------------------------------------------------- OTLP spans


class _Tracing:
    """The process's tracer: a lock-protected singleton, a no-op until the otlp backend configures it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.provider: TracerProvider | None = None
        self.tracer: Tracer = NoOpTracer()
        self.content = False


_tracing = _Tracing()


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("verdict-agent")
    except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
        return "0.0.0"


def make_otlp_exporter() -> SpanExporter:
    """OTLP/HTTP exporter; endpoint and headers come from the standard OTEL_EXPORTER_OTLP_* env vars."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(timeout=OTLP_EXPORT_TIMEOUT_S)


def configure_tracing(settings: Settings) -> None:
    """(Re)build the tracer for these settings. A private provider, not the OTel global, so rebuilding works
    and nothing else in the process starts exporting through it."""
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    with _tracing.lock:
        if _tracing.provider is not None:
            _tracing.provider.shutdown()  # flushes what the previous configuration queued
            _tracing.provider = None
        _tracing.tracer = NoOpTracer()
        if "otlp" not in active_exporters(settings):
            return
        resource = Resource.create(
            {
                "service.name": SERVICE_NAME,
                "service.version": _version(),
                "openinference.project.name": SERVICE_NAME,  # Phoenix project
            }
        )
        provider = TracerProvider(resource=resource, shutdown_on_exit=False)  # one atexit hook, below
        # Export runs on the processor's thread with its own timeout; a full queue drops spans instead of
        # blocking, so a slow or dead collector never fails or slows a verdict.
        provider.add_span_processor(
            BatchSpanProcessor(make_otlp_exporter(), export_timeout_millis=OTLP_EXPORT_TIMEOUT_S * 1000)
        )
        _tracing.provider = provider
        _tracing.tracer = provider.get_tracer(SERVICE_NAME)
        _tracing.content = settings.trace_content == "redacted"


def _shutdown_tracing() -> None:
    """At exit (a CLI run, a container stop): export what is queued, bounded by the export timeout."""
    with _tracing.lock:
        if _tracing.provider is not None:
            _tracing.provider.shutdown()
            _tracing.provider = None


atexit.register(_shutdown_tracing)


def flush_tracing(timeout_ms: int = 5_000) -> None:
    """Export queued spans now (tests, and the CLI before it exits)."""
    with _tracing.lock:
        if _tracing.provider is not None:
            _tracing.provider.force_flush(timeout_ms)


def _set(span: Span, attributes: dict[str, Any]) -> None:
    """Set attributes, dropping text ones under TRACE_CONTENT=none and None values. Never raises."""
    try:
        for key, value in attributes.items():
            if value is None or (not _tracing.content and key.startswith(CONTENT_PREFIXES)):
                continue
            span.set_attribute(key, value)
    except Exception:  # observability must never break the request path
        return


@contextmanager
def _span(name: str, kind: str, attributes: dict[str, Any]) -> Iterator[Span]:
    # No recorded exception: its message can carry request text. Callers set an error status themselves.
    with _tracing.tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as span:
        _set(span, {SPAN_KIND: kind, **attributes})
        yield span


@contextmanager
def verdict_span(verdict_id: str, mode: str) -> Iterator[Span]:
    """Root span of one verdict; graph nodes and model calls nest under it."""
    with _span("verdict", "CHAIN", {"verdict.id": verdict_id, "verdict.mode": mode}) as span:
        yield span


def finish_verdict(span: Span, verdict: VerdictResult, question: str | None) -> None:
    """Metrics of the finished verdict; `question` is the redacted question from the graph state."""
    usage = verdict.usage
    _set(
        span,
        {
            "verdict.decision": verdict.decision.value,
            "verdict.risk_level": verdict.risk_level.value,
            "verdict.confidence": verdict.confidence,
            "verdict.latency_ms": verdict.latency_ms,
            "verdict.cost_usd": usage.cost_usd,
            "verdict.citations": [c.source for c in verdict.citations],
            "verdict.escalation_reason": verdict.escalation_reason,
            LLM_PROVIDER: usage.provider,
            LLM_MODEL: usage.model,
            LLM_PROMPT_TOKENS: usage.input_tokens,
            LLM_COMPLETION_TOKENS: usage.output_tokens,
            LLM_TOTAL_TOKENS: usage.input_tokens + usage.output_tokens,
            INPUT_VALUE: question,
            OUTPUT_VALUE: verdict.reasoning,
        },
    )


@contextmanager
def node_span(name: str) -> Iterator[Span]:
    with _span(f"node.{name}", "CHAIN", {"verdict.node": name}) as span:
        yield span


def finish_node(span: Span, step: TraceStep) -> None:
    _set(span, {"verdict.node.status": step.status, "verdict.detail": step.detail})
    if step.status == "error":
        span.set_status(Status(StatusCode.ERROR, step.status))


@contextmanager
def llm_span(call: str, provider: str, model: str, system: str, prompt: str) -> Iterator[Span]:
    """One model call. `system` and `prompt` are the rendered prompts, built from redacted state."""
    attributes: dict[str, Any] = {
        LLM_PROVIDER: provider,
        LLM_MODEL: model,
        GENAI_SYSTEM: provider,
        GENAI_MODEL: model,
        INPUT_VALUE: prompt,
        INPUT_MIME: "text/plain",
        f"{LLM_INPUT_MESSAGES}.0.message.role": "system",
        f"{LLM_INPUT_MESSAGES}.0.message.content": system,
        f"{LLM_INPUT_MESSAGES}.1.message.role": "user",
        f"{LLM_INPUT_MESSAGES}.1.message.content": prompt,
    }
    with _span(f"llm.{call}", "LLM", attributes) as span:
        try:
            yield span
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def finish_llm(span: Span, usage: Usage, output: str) -> None:
    _set(
        span,
        {
            LLM_PROVIDER: usage.provider,  # the model that answered: a fallback may have taken over
            LLM_MODEL: usage.model,
            LLM_PROMPT_TOKENS: usage.input_tokens,
            LLM_COMPLETION_TOKENS: usage.output_tokens,
            LLM_TOTAL_TOKENS: usage.input_tokens + usage.output_tokens,
            GENAI_INPUT_TOKENS: usage.input_tokens,
            GENAI_OUTPUT_TOKENS: usage.output_tokens,
            "verdict.cost_usd": usage.cost_usd,
            "verdict.fallback_reason": usage.fallback_reason,
            OUTPUT_VALUE: output,
            OUTPUT_MIME: "application/json",
            f"{LLM_OUTPUT_MESSAGES}.0.message.role": "assistant",
            f"{LLM_OUTPUT_MESSAGES}.0.message.content": output,
        },
    )

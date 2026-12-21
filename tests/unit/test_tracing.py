"""TRACING_BACKEND=otlp (ADR-A22): app-emitted spans, redacted content only, never in the request's way."""

from __future__ import annotations

import os
import secrets
import sys
import types
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core import telemetry
from app.core.config import Settings
from app.core.telemetry import (
    CONTENT_PREFIXES,
    LANGSMITH_TRACING_ENV,
    LIBRARY_TELEMETRY_OFF,
    OTLP_ENV,
    configure_tracing,
    flush_tracing,
    langfuse_callbacks,
    telemetry_status,
)
from app.graph.service import build_engine
from app.schemas import Decision, WorkItemContext

SettingsFactory = Callable[..., Settings]

SECRET_EMAIL = "jane.doe@example.com"
SECRET_KEY = "AKIA" + "".join(secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") for _ in range(16))
REQUEST = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question=f"Should we add `tenacity` to retry the billing client? Ask {SECRET_EMAIL} if unsure.",
    context=f"billing.py: client = Billing(key='{SECRET_KEY}')  # 503s from the provider",
    options=["Add tenacity with exponential backoff", "Hand-roll a while-loop retry"],
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory) -> Iterator[None]:
    for name in (*LANGSMITH_TRACING_ENV, *OTLP_ENV):
        monkeypatch.delenv(name, raising=False)
    yield
    configure_tracing(settings_factory())  # back to the no-op tracer for the other tests


@pytest.fixture
def exporters(monkeypatch: pytest.MonkeyPatch) -> list[InMemorySpanExporter]:
    """Every OTLP exporter the app creates, replaced by an in-memory one (nothing leaves the test)."""
    created: list[InMemorySpanExporter] = []

    def make() -> InMemorySpanExporter:
        created.append(InMemorySpanExporter())
        return created[-1]

    monkeypatch.setattr(telemetry, "make_otlp_exporter", make)
    return created


async def _spans(settings: Settings, exporters: list[InMemorySpanExporter]) -> Sequence[ReadableSpan]:
    engine = build_engine(settings)
    verdict = await engine.evaluate(REQUEST)
    assert verdict.decision in (Decision.APPROVED, Decision.ESCALATED, Decision.REJECTED)
    flush_tracing()
    assert len(exporters) == 1
    return exporters[0].get_finished_spans()


def _text(spans: Sequence[ReadableSpan]) -> str:
    return " ".join(f"{k}={v}" for s in spans for k, v in (s.attributes or {}).items())


async def test_a_verdict_is_one_trace_of_nodes_and_model_calls(
    settings_factory: SettingsFactory, exporters: list[InMemorySpanExporter]
) -> None:
    spans = await _spans(settings_factory(tracing_backend="otlp"), exporters)
    by_name = {s.name: s for s in spans}
    root = by_name["verdict"]
    assert root.parent is None
    assert {s.context.trace_id for s in spans} == {root.context.trace_id}  # one trace
    nodes = [s for s in spans if s.name.startswith("node.")]
    assert {"node.redact_input", "node.decide"} <= {s.name for s in nodes}
    assert all(s.parent is not None and s.parent.span_id == root.context.span_id for s in nodes)
    llm = by_name["llm.decide"]
    assert llm.parent is not None and llm.parent.span_id == by_name["node.decide"].context.span_id
    attrs = dict(root.attributes or {})
    assert attrs["openinference.span.kind"] == "CHAIN" and attrs["verdict.decision"] in Decision.__members__
    metrics = {"verdict.confidence", "verdict.latency_ms", "llm.model_name", "llm.token_count.total"}
    assert metrics <= set(attrs)
    assert dict(llm.attributes or {})["openinference.span.kind"] == "LLM"


async def test_no_span_carries_unredacted_text(
    settings_factory: SettingsFactory, exporters: list[InMemorySpanExporter]
) -> None:
    text = _text(await _spans(settings_factory(tracing_backend="otlp"), exporters))
    assert SECRET_EMAIL not in text and SECRET_KEY not in text
    assert "tenacity" in text  # the content is there, redacted: the check above is not vacuous


async def test_trace_content_none_keeps_metrics_and_drops_all_text(
    settings_factory: SettingsFactory, exporters: list[InMemorySpanExporter]
) -> None:
    spans = await _spans(settings_factory(tracing_backend="otlp", trace_content="none"), exporters)
    keys = {k for s in spans for k in (s.attributes or {})}
    assert not [k for k in keys if k.startswith(CONTENT_PREFIXES)]
    assert "tenacity" not in _text(spans)
    assert {"verdict.decision", "llm.token_count.total"} <= keys


async def test_the_switch_off_creates_no_exporter(
    settings_factory: SettingsFactory, exporters: list[InMemorySpanExporter]
) -> None:
    engine = build_engine(settings_factory(tracing_backend="otlp", telemetry_allowed=False))
    await engine.evaluate(REQUEST)
    assert exporters == []


@pytest.mark.parametrize("backend", ["auto", "none", "langfuse"])
async def test_only_the_otlp_backend_exports_spans(
    settings_factory: SettingsFactory,
    exporters: list[InMemorySpanExporter],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:9/v1/traces")
    settings = settings_factory(tracing_backend=backend)
    await build_engine(settings).evaluate(REQUEST)
    assert exporters == []
    assert telemetry_status(settings)["blocked"] == ["otlp"]  # set, but not the chosen channel


def test_an_explicit_backend_blocks_the_other_channels(
    settings_factory: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []
    root = types.ModuleType("langfuse")
    root.Langfuse = lambda **kw: created.append("client")  # type: ignore[attr-defined]
    integration = types.ModuleType("langfuse.langchain")
    integration.CallbackHandler = lambda **kw: created.append("handler") or "handler"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langfuse", root)
    monkeypatch.setitem(sys.modules, "langfuse.langchain", integration)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    keys = {"langfuse_public_key": secrets.token_hex(8), "langfuse_secret_key": secrets.token_hex(8)}
    settings = settings_factory(tracing_backend="otlp", **keys)
    assert langfuse_callbacks(settings) == [] and created == []
    status = telemetry_status(settings)
    assert status["active"] == ["otlp"] and status["blocked"] == ["langfuse", "langsmith"]
    # auto (the default) keeps the behaviour before ADR-A22: Langfuse follows its keys
    assert langfuse_callbacks(settings_factory(**keys)) == ["handler"]


def test_an_explicit_backend_also_stops_library_usage_statistics(
    settings_factory: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gradio.analytics

    for name in LIBRARY_TELEMETRY_OFF:
        monkeypatch.delenv(name, raising=False)
    telemetry.disable_library_telemetry(settings_factory())
    assert gradio.analytics.analytics_enabled() is True  # auto leaves them alone
    telemetry.disable_library_telemetry(settings_factory(tracing_backend="none"))
    assert gradio.analytics.analytics_enabled() is False
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


class _BrokenExporter(SpanExporter):
    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        raise ConnectionError("collector down")

    def shutdown(self) -> None:
        return None


async def test_a_failing_collector_never_fails_a_verdict(
    settings_factory: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "make_otlp_exporter", _BrokenExporter)
    engine = build_engine(settings_factory(tracing_backend="otlp"))
    verdict = await engine.evaluate(REQUEST)
    flush_tracing()  # the export error stays on the processor's thread
    assert verdict.reasoning


def test_status_reports_the_endpoint_host_only(
    settings_factory: SettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://u:p@collector.internal:4318/")
    status: dict[str, Any] = telemetry_status(settings_factory(tracing_backend="otlp"))
    assert status["endpoint"] == "collector.internal:4318" and status["content"] == "redacted"
    assert telemetry.otlp_endpoint() == "https://u:p@collector.internal:4318/v1/traces"

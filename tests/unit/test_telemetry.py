"""TELEMETRY_ALLOWED: a hard switch that tracing keys or env vars from the environment cannot bypass."""

from __future__ import annotations

import os
import secrets
import sys
import types
from collections.abc import Callable, Iterator

import langsmith
import pytest
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.telemetry import (
    LANGSMITH_TRACING_ENV,
    LIBRARY_TELEMETRY_OFF,
    OTLP_ENV,
    disable_library_telemetry,
    enforce_telemetry_policy,
    langfuse_callbacks,
)
from app.graph.service import build_engine
from app.schemas import WorkItemContext

SettingsFactory = Callable[..., Settings]


@pytest.fixture
def langfuse_keys() -> dict[str, str]:
    return {"langfuse_public_key": secrets.token_hex(8), "langfuse_secret_key": secrets.token_hex(8)}


@pytest.fixture
def fake_langfuse(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand-in `langfuse` package that records every client/handler it is asked to create."""
    created: list[str] = []
    root = types.ModuleType("langfuse")
    root.Langfuse = lambda **kw: created.append("client")  # type: ignore[attr-defined]
    integration = types.ModuleType("langfuse.langchain")
    integration.CallbackHandler = lambda **kw: created.append("handler") or "handler"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langfuse", root)
    monkeypatch.setitem(sys.modules, "langfuse.langchain", integration)
    return created


@pytest.fixture
def langsmith_reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (*LANGSMITH_TRACING_ENV, *OTLP_ENV):
        monkeypatch.delenv(name, raising=False)
    # Every build_engine switches LangSmith off process-wide; start each test from env-driven tracing.
    langsmith.configure(enabled=None)
    yield
    langsmith.configure(enabled=None)
    langsmith.utils.get_env_var.cache_clear()


def test_langfuse_callbacks_follow_the_keys_when_telemetry_is_allowed(
    settings_factory: SettingsFactory, langfuse_keys: dict[str, str], fake_langfuse: list[str]
) -> None:
    assert langfuse_callbacks(settings_factory(**langfuse_keys)) == ["handler"]
    assert fake_langfuse == ["client", "handler"]


def test_telemetry_switch_off_creates_no_callbacks_despite_keys(
    settings_factory: SettingsFactory, langfuse_keys: dict[str, str], fake_langfuse: list[str]
) -> None:
    assert langfuse_callbacks(settings_factory(telemetry_allowed=False, **langfuse_keys)) == []
    assert fake_langfuse == []  # no client is even constructed


@pytest.mark.usefixtures("langsmith_reset")
def test_switch_off_warns_about_present_keys_and_disables_langsmith_env_tracing(
    settings_factory: SettingsFactory, langfuse_keys: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    langsmith.utils.get_env_var.cache_clear()  # langsmith caches env lookups
    assert langsmith.utils.tracing_is_enabled() is True
    with capture_logs() as logs:
        status = enforce_telemetry_policy(settings_factory(telemetry_allowed=False, **langfuse_keys))
    assert status == {"allowed": False, "backend": "auto", "active": [], "blocked": ["langfuse", "langsmith"]}
    warning = next(e for e in logs if e["event"] == "telemetry_blocked")
    assert warning["log_level"] == "warning" and warning["exporters"] == ["langfuse", "langsmith"]
    assert not any(v in str(logs) for v in langfuse_keys.values())  # never log the keys themselves
    assert langsmith.utils.tracing_is_enabled() is False


@pytest.mark.usefixtures("langsmith_reset")
def test_engine_startup_logs_the_blocked_keys(
    settings_factory: SettingsFactory, langfuse_keys: dict[str, str]
) -> None:
    configure_logging()  # first call configures structlog, which would replace the capture below
    with capture_logs() as logs:
        build_engine(settings_factory(telemetry_allowed=False, seed_on_startup=False, **langfuse_keys))
    assert [e["exporters"] for e in logs if e["event"] == "telemetry_blocked"] == [["langfuse"]]


@pytest.mark.usefixtures("langsmith_reset")
def test_switch_on_changes_nothing(settings_factory: SettingsFactory) -> None:
    with capture_logs() as logs:
        status = enforce_telemetry_policy(settings_factory())
    assert status == {"allowed": True, "backend": "auto", "active": [], "blocked": []}
    assert not [e for e in logs if e["event"] == "telemetry_blocked"]


@pytest.fixture
def library_telemetry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from library defaults; monkeypatch restores the real values after the test."""
    import huggingface_hub.constants

    for name in LIBRARY_TELEMETRY_OFF:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_DISABLE_TELEMETRY", False)


@pytest.mark.usefixtures("langsmith_reset", "library_telemetry_env")
def test_switch_off_also_stops_library_usage_statistics(settings_factory: SettingsFactory) -> None:
    import gradio.analytics
    import huggingface_hub.constants

    assert gradio.analytics.analytics_enabled() is True
    enforce_telemetry_policy(settings_factory(telemetry_allowed=False))
    assert gradio.analytics.analytics_enabled() is False
    assert huggingface_hub.constants.HF_HUB_DISABLE_TELEMETRY is True  # imported before the switch ran


@pytest.mark.usefixtures("library_telemetry_env")
def test_switch_on_leaves_library_settings_alone(settings_factory: SettingsFactory) -> None:
    import huggingface_hub.constants

    disable_library_telemetry(settings_factory())
    assert not any(name in os.environ for name in LIBRARY_TELEMETRY_OFF)
    assert huggingface_hub.constants.HF_HUB_DISABLE_TELEMETRY is False


@pytest.fixture
def langsmith_tracers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """LangSmith tracing switched on from the environment, with the tracer replaced by a recorder."""
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.tracers import langchain as tracers

    created: list[str] = []

    class RecordingTracer(BaseCallbackHandler):  # sends nothing: only notes that tracing would have started
        def __init__(self, **kwargs: object) -> None:
            created.append("tracer")

    monkeypatch.setattr(tracers, "LangChainTracer", RecordingTracer)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", secrets.token_hex(8))
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")  # unroutable, should anything slip past
    langsmith.utils.get_env_var.cache_clear()
    return created


VERDICT = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="Should we add the `tenacity` library to retry the billing client with exponential backoff?",
)


SECRET_EMAIL = "jane.doe@example.com"
WITH_PII = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question=f"Should we add `tenacity` to retry the billing client? Ask {SECRET_EMAIL} if unsure.",
)


async def test_a_graph_level_tracer_sees_the_raw_request(settings_factory: SettingsFactory) -> None:
    """Why nothing may hook the whole graph (ADR-A22): its input is the request before redact_input."""
    from langchain_core.callbacks import BaseCallbackHandler

    inputs: list[str] = []

    class RecordingHandler(BaseCallbackHandler):
        def on_chain_start(self, serialized: object, chain_inputs: object, **kwargs: object) -> None:
            inputs.append(str(chain_inputs))

    engine = build_engine(settings_factory())
    graph = engine._graph_for(engine._model)
    await graph.ainvoke({"ctx": WITH_PII, "trace": []}, config={"callbacks": [RecordingHandler()]})
    assert any(SECRET_EMAIL in i for i in inputs)  # a LangSmith or OpenInference tracer would ship this


@pytest.mark.usefixtures("langsmith_reset")
@pytest.mark.parametrize(
    "overrides",
    [{}, {"telemetry_allowed": False}, {"tracing_backend": "none"}, {"tracing_backend": "langfuse"}],
    ids=["auto", "switch-off", "none", "langfuse"],
)
async def test_langsmith_env_tracing_is_off_in_every_mode(
    settings_factory: SettingsFactory, langsmith_tracers: list[str], overrides: dict[str, object]
) -> None:
    engine = build_engine(settings_factory(**overrides))
    await engine.evaluate(WITH_PII)
    assert langsmith_tracers == []


@pytest.mark.usefixtures("langsmith_reset")
async def test_control_without_the_policy_the_same_verdict_traces_to_langsmith(
    settings_factory: SettingsFactory, langsmith_tracers: list[str]
) -> None:
    engine = build_engine(settings_factory())
    langsmith.configure(enabled=None)  # undo the policy: back to env-driven tracing
    await engine.evaluate(WITH_PII)
    assert langsmith_tracers  # proves the test above watches a real path

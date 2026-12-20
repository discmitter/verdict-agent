"""TELEMETRY_ALLOWED: a hard switch that tracing keys or env vars from the environment cannot bypass."""

from __future__ import annotations

import secrets
import sys
import types
from collections.abc import Callable, Iterator

import langsmith
import pytest
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.logging import (
    LANGSMITH_TRACING_ENV,
    configure_logging,
    enforce_telemetry_policy,
    langfuse_callbacks,
)
from app.graph.service import build_engine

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
    for name in LANGSMITH_TRACING_ENV:
        monkeypatch.delenv(name, raising=False)
    yield
    langsmith.configure(enabled=None)  # back to env-driven, as before the test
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
    assert status == {"allowed": False, "active": [], "blocked": ["langfuse", "langsmith"]}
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
    assert status == {"allowed": True, "active": [], "blocked": []}
    assert not [e for e in logs if e["event"] == "telemetry_blocked"]

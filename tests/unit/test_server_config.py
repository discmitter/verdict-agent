"""`GET /api/v1/config` and the client checks built on it (ADR-A28). Offline."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from structlog.testing import capture_logs
from typer.testing import CliRunner

from app.api.config import build_server_config
from app.api.deps import get_engine_dep, get_settings_dep
from app.cli import main as cli
from app.core.config import Settings
from app.core.server_config import (
    allowed_engines_error,
    check_client,
    recommended_client_timeout_s,
    worst_case_verdict_s,
)
from app.main import create_app
from app.mcp.server import LocalBackend, RemoteBackend
from app.schemas import ServerConfig, WorkItemContext
from tests.unit.fakes import FakeEngine

KEY = secrets.token_hex(16)
AUTH = {"X-API-Key": KEY}
BODY = {"title": "approve tenacity", "question": "Use tenacity?", "options": ["tenacity", "loop"]}
SettingsFactory = Callable[..., Settings]


def _cli_settings(settings_factory: SettingsFactory, **overrides: Any) -> Settings:
    return settings_factory(
        llm_provider="cli",
        cli_engines=["claude", "copilot"],
        cli_engine_settings={"claude": {"model": "opus"}},
        verdict_api_keys=[KEY],
        **overrides,
    )


def _app(engine: FakeEngine, settings: Settings) -> FastAPI:
    app = create_app(with_ui=False, warm_engine=False)
    app.dependency_overrides[get_engine_dep] = lambda: engine
    app.dependency_overrides[get_settings_dep] = lambda: settings
    return app


# ---------------------------------------------------------------- worst case and recommended timeout


@pytest.mark.parametrize(
    ("overrides", "worst", "recommended"),
    [
        ({"llm_provider": "cli"}, 370.0, 390.0),  # CLI_DEADLINE_S 360 + overhead; under the 400 s default
        ({"llm_provider": "google"}, 70.0, 90.0),  # investigate + decide, 30 s each
        ({"llm_provider": "heuristic"}, 10.0, 30.0),
        ({"llm_provider": "cli", "cli_deadline_s": 600}, 610.0, 630.0),
    ],
)
def test_worst_case_and_recommended_client_timeout(
    settings_factory: SettingsFactory, overrides: dict[str, Any], worst: float, recommended: float
) -> None:
    settings = settings_factory(**overrides)
    assert worst_case_verdict_s(settings) == worst
    assert recommended_client_timeout_s(settings) == recommended


def test_allowed_engines_error_only_for_cli_and_no_overlap(settings_factory: SettingsFactory) -> None:
    cli_settings = _cli_settings(settings_factory)
    assert allowed_engines_error(cli_settings, []) is None
    assert allowed_engines_error(cli_settings, ["copilot", "codex"]) is None  # one of them is enough
    assert allowed_engines_error(cli_settings, ["codex"]) == (
        "none of the allowed engines (codex) is configured (CLI_ENGINES: claude, copilot)"
    )
    assert allowed_engines_error(settings_factory(llm_provider="google"), ["codex"]) is None  # ignored


# ---------------------------------------------------------------- GET /api/v1/config


def test_config_lists_engines_deadlines_and_limits(settings_factory: SettingsFactory) -> None:
    settings = _cli_settings(settings_factory, default_response_language="pl", adr_writeback=False)
    with TestClient(_app(FakeEngine(), settings)) as c:
        r = c.get("/api/v1/config", headers=AUTH)
    assert r.status_code == 200
    body = ServerConfig.model_validate(r.json())
    assert body.provider == "cli" and body.model is None
    assert [(e.name, e.model, e.timeout_s) for e in body.cli_engines] == [
        ("claude", "opus", 180.0),
        ("copilot", None, 180.0),
    ]
    assert body.cli_deadline_s == 360.0 and body.recommended_client_timeout_s == 390.0
    assert body.prompt_context_chars == settings.prompt_context_chars and body.max_context_chars == 60_000
    assert body.max_citations == 8  # CLI engines get their evidence upfront
    assert body.default_response_language == "pl" and body.adr_writeback is False
    assert body.embedding_min_score is not None


def test_config_never_carries_secrets(settings_factory: SettingsFactory) -> None:
    secret = secrets.token_hex(12)
    settings = settings_factory(
        llm_provider="anthropic",
        anthropic_api_key=f"sk-ant-{secret}",
        langfuse_public_key=f"pk-{secret}",
        langfuse_secret_key=f"sk-{secret}",
        verdict_api_keys=[KEY],
    )
    with TestClient(_app(FakeEngine(), settings)) as c:
        r = c.get("/api/v1/config", headers=AUTH)
    assert r.status_code == 200 and secret not in r.text and KEY not in r.text
    assert r.json()["model"] == settings.anthropic_model
    assert r.json()["fallback_models"] == [settings.anthropic_fallback_model]


def test_config_needs_the_key_but_not_a_warm_engine(settings_factory: SettingsFactory) -> None:
    app = _app(FakeEngine(), _cli_settings(settings_factory))
    with TestClient(app) as c:
        assert c.get("/api/v1/config").status_code == 401
        app.state.engine_status = "starting"
        assert c.get("/api/v1/config", headers=AUTH).status_code == 200
        assert c.post("/api/v1/verdicts", json=BODY, headers=AUTH).status_code == 503


# ---------------------------------------------------------------- POST /verdicts: 422 for impossible engines


def test_allowed_engines_naming_no_configured_engine_is_a_422(settings_factory: SettingsFactory) -> None:
    engine = FakeEngine()
    with TestClient(_app(engine, _cli_settings(settings_factory))) as c:
        r = c.post("/api/v1/verdicts", json={**BODY, "allowed_engines": ["codex"]}, headers=AUTH)
        assert r.status_code == 422
        assert r.json()["detail"] == (
            "none of the allowed engines (codex) is configured (CLI_ENGINES: claude, copilot)"
        )
        assert engine.evaluate_calls == 0  # no verdict, no escalation recorded
        ok = c.post("/api/v1/verdicts", json={**BODY, "allowed_engines": ["copilot"]}, headers=AUTH)
        assert ok.status_code == 200 and engine.evaluate_calls == 1


def test_api_providers_still_ignore_allowed_engines(settings_factory: SettingsFactory) -> None:
    engine = FakeEngine()
    settings = settings_factory(llm_provider="google", verdict_api_keys=[KEY])
    with TestClient(_app(engine, settings)) as c:
        r = c.post("/api/v1/verdicts", json={**BODY, "allowed_engines": ["codex"]}, headers=AUTH)
    assert r.status_code == 200


# ---------------------------------------------------------------- clients


def _config(**overrides: Any) -> ServerConfig:
    return ServerConfig.model_validate(
        {
            **build_server_config(Settings(llm_provider="cli", cli_engines=["claude"])).model_dump(),
            **overrides,
        }
    )


def test_check_client_warns_on_a_short_timeout_and_rejects_impossible_engines() -> None:
    config = _config()
    warning, error = check_client(config, ["codex"], timeout_s=120)
    assert warning is not None and "120 s" in warning and "390 s" in warning
    assert error == "none of the allowed engines (codex) is configured (CLI_ENGINES: claude)"
    assert check_client(config, ["claude"], timeout_s=400) == (None, None)


def _work_item(tmp_path: Path, **fields: Any) -> Path:
    path = tmp_path / "item.json"
    path.write_text(json.dumps({"title": "approve it", "question": "q?", **fields}), encoding="utf-8")
    return path


def test_remote_cli_checks_the_server_before_sending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[str] = []

    def fake_get(url: str, **kwargs: Any) -> httpx.Response:
        assert url.endswith("/api/v1/config")
        return httpx.Response(200, json=_config().model_dump(mode="json"), request=httpx.Request("GET", url))

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        posted.append(url)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(cli.httpx, "get", fake_get)
    monkeypatch.setattr(cli.httpx, "post", fake_post)
    runner = CliRunner()
    base = ["--url", "http://verdict.example", "--timeout", "120"]

    impossible = runner.invoke(
        cli.app, ["evaluate", str(_work_item(tmp_path, allowed_engines=["codex"])), *base]
    )
    assert impossible.exit_code == 3 and posted == []  # failed before any verdict request
    assert "none of the allowed engines (codex)" in impossible.stderr

    short = runner.invoke(cli.app, ["evaluate", str(_work_item(tmp_path)), *base])
    assert "warning: the client timeout (120 s) is below the server's recommended 390 s" in short.stderr
    assert len(posted) == 1  # a short timeout only warns: the request is still sent


def test_local_cli_rejects_impossible_engines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
) -> None:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "get_engine", lambda seed=None: fake)
    monkeypatch.setattr(cli, "get_settings", lambda: _cli_settings(settings_factory))
    result = CliRunner().invoke(cli.app, ["evaluate", str(_work_item(tmp_path, allowed_engines=["codex"]))])
    assert result.exit_code == 3 and fake.evaluate_calls == 0


async def test_remote_mcp_rejects_impossible_engines_and_warns_once() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.endswith("/config"):
            return httpx.Response(200, json=_config().model_dump(mode="json"))
        return httpx.Response(500)

    backend = RemoteBackend(
        "https://verdict.example", KEY, transport=httpx.MockTransport(handler), timeout_s=60
    )
    with capture_logs() as logs, pytest.raises(ToolError, match="none of the allowed engines"):
        await backend.evaluate(WorkItemContext(title="t", question="q", allowed_engines=["codex"]))
    with pytest.raises(ToolError, match="HTTP 500"):  # allowed: sent, and the server's answer is reported
        await backend.evaluate(WorkItemContext(title="t", question="q", allowed_engines=["claude"]))
    assert requests == ["/api/v1/config", "/api/v1/verdicts"]  # the config is read once per session
    assert [e["event"] for e in logs].count("client_timeout_below_recommended") == 1


async def test_local_mcp_rejects_impossible_engines(settings_factory: SettingsFactory) -> None:
    fake = FakeEngine()
    backend = LocalBackend(lambda: fake, settings_factory=lambda: _cli_settings(settings_factory))
    with pytest.raises(ToolError, match="none of the allowed engines"):
        await backend.evaluate(WorkItemContext(title="t", question="q", allowed_engines=["codex"]))
    assert fake.evaluate_calls == 0

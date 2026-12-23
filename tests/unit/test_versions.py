"""Release comparison, the daily update check and the client/server version warning (ADR-A34). Offline."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs
from typer.testing import CliRunner

from app.api.config import build_server_config
from app.api.deps import get_engine_dep, get_settings_dep
from app.cli import main as cli
from app.core import server_config as server_config_module
from app.core import versions
from app.core.config import Settings
from app.core.server_config import version_warning
from app.core.versions import (
    LATEST_RELEASE_API,
    Release,
    UpdateChecker,
    UpdateStatus,
    compatibility_warning,
    is_newer,
    update_check_enabled,
    update_status,
)
from app.main import create_app
from app.mcp.server import RemoteBackend
from app.schemas import ServerConfig, WorkItemContext
from app.ui.render import render_hero, update_banner
from tests.unit.fakes import FakeEngine

KEY = secrets.token_hex(16)


class Recorder:
    """Stands in for the module's structlog logger: the global log level cannot drop or reorder events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def __getattr__(self, level: str) -> Any:
        return lambda event, **kw: self.events.append((level, event))

    def above_debug(self) -> list[str]:
        return [event for level, event in self.events if level != "debug"]


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(versions, "log", recorder)
    return recorder


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _release(tag: str = "v0.3.0") -> dict[str, Any]:
    return {"tag_name": tag, "html_url": f"https://github.com/discmitter/verdict-agent/releases/tag/{tag}"}


def _checker(
    handler: Any, current: str = "0.2.0", clock: Clock | None = None
) -> tuple[UpdateChecker, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result: httpx.Response = handler(request)
        return result

    checker = UpdateChecker(current, transport=httpx.MockTransport(record), clock=clock or Clock())
    return checker, seen


# ---------------------------------------------------------------- comparison


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("0.2.0", Release(0, 2, 0, final=True)),
        ("v1.4", Release(1, 4, 0, final=True)),
        ("0.3.0rc1", Release(0, 3, 0, final=False)),
        ("0.3.0.dev2", Release(0, 3, 0, final=False)),
        ("0+unknown", None),
        ("0.2.0+local", None),
        ("", None),
        (None, None),
    ],
)
def test_release_parse(text: str | None, parsed: Release | None) -> None:
    assert Release.parse(text) == parsed


@pytest.mark.parametrize(
    ("latest", "current", "newer"),
    [
        ("v0.3.0", "0.2.0", True),
        ("0.2.0", "0.2.0", False),
        ("0.2.0", "0.3.0", False),  # a source build ahead of the last release
        ("0.2.0", "0.2.0rc1", True),  # the final release follows its candidate
        ("0.10.0", "0.9.0", True),  # numeric, not lexical
        ("0.2.0", "0+unknown", None),
        (None, "0.2.0", None),
    ],
)
def test_is_newer(latest: str | None, current: str, newer: bool | None) -> None:
    assert is_newer(latest, current) is newer


@pytest.mark.parametrize(
    ("client", "server", "warns"),
    [
        ("0.2.0", "0.2.7", False),  # patch releases match
        ("0.2.0", "0.3.0", True),  # before 1.0 a minor release may change the contract
        ("1.2.0", "1.5.0", False),
        ("1.0.0", "2.0.0", True),
        ("0+unknown", "0.2.0", False),  # nothing to compare
    ],
)
def test_compatibility_warning(client: str, server: str, warns: bool) -> None:
    warning = compatibility_warning(client, server)
    assert (warning is not None) is warns
    if warning:
        assert client in warning and server in warning


@pytest.mark.parametrize(
    ("update_check", "telemetry_allowed", "enabled"),
    [("auto", True, True), ("auto", False, False), ("off", True, False)],
)
def test_update_check_follows_the_telemetry_switch(
    update_check: str, telemetry_allowed: bool, enabled: bool
) -> None:
    settings = Settings(update_check=update_check, telemetry_allowed=telemetry_allowed)
    assert update_check_enabled(settings) is enabled


# ---------------------------------------------------------------- the check


async def test_refresh_finds_a_newer_release_and_sends_only_the_version(events: Recorder) -> None:
    checker, seen = _checker(lambda r: httpx.Response(200, json=_release("v0.3.0")))
    status = await checker.refresh()
    assert status == UpdateStatus("0.3.0", True, _release("v0.3.0")["html_url"])
    assert checker.status() == status
    (request,) = seen
    assert str(request.url) == LATEST_RELEASE_API and request.method == "GET"
    assert request.headers["user-agent"] == "verdict-agent/0.2.0"
    assert "authorization" not in request.headers and request.content == b""
    assert events.above_debug() == ["update_available"]


async def test_refresh_on_the_latest_release_logs_nothing(events: Recorder) -> None:
    checker, _ = _checker(lambda r: httpx.Response(200, json=_release("v0.2.0")))
    status = await checker.refresh()
    assert status.update_available is False and status.latest_version == "0.2.0"
    assert events.above_debug() == []


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(404, json={"message": "Not Found"}),  # no release published yet
        lambda r: httpx.Response(403, json={"message": "rate limited"}),
        lambda r: httpx.Response(200, text="not json"),
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("offline")),
    ],
)
async def test_refresh_failures_are_quiet_and_keep_no_answer(handler: Any, events: Recorder) -> None:
    checker, _ = _checker(handler)
    status = await checker.refresh()
    assert status == UpdateStatus()
    assert events.above_debug() == []


async def test_refresh_asks_at_most_once_per_interval() -> None:
    clock = Clock()
    checker, seen = _checker(lambda r: httpx.Response(200, json=_release()), clock=clock)
    await checker.refresh()
    clock.now += versions.CHECK_INTERVAL_S - 1
    await checker.refresh()
    assert len(seen) == 1  # cached
    clock.now += 1
    await checker.refresh()
    assert len(seen) == 2


async def test_a_failed_check_also_waits_for_the_next_interval() -> None:
    clock = Clock()
    checker, seen = _checker(lambda r: httpx.Response(503), clock=clock)
    await checker.refresh()
    await checker.refresh()
    assert len(seen) == 1


def test_update_status_is_empty_while_the_check_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    checker = UpdateChecker("0.2.0")
    checker._status = UpdateStatus("0.3.0", True, "https://example.invalid")
    monkeypatch.setattr(versions, "_checker", checker)
    assert update_status(Settings(telemetry_allowed=False)) == UpdateStatus()
    assert update_status(Settings(update_check="off")) == UpdateStatus()
    assert update_status(Settings()).latest_version == "0.3.0"


# ---------------------------------------------------------------- where it shows


def _with_known_release(monkeypatch: pytest.MonkeyPatch, latest: str = "9.0.0") -> None:
    checker = UpdateChecker("0.2.0")
    checker._status = UpdateStatus(
        latest, True, f"https://github.com/discmitter/verdict-agent/releases/tag/v{latest}"
    )
    monkeypatch.setattr(versions, "_checker", checker)


def test_healthz_and_config_show_the_latest_release(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_known_release(monkeypatch)
    settings = Settings(verdict_api_keys=[KEY])
    app = create_app(with_ui=False, warm_engine=False)
    app.dependency_overrides[get_engine_dep] = lambda: FakeEngine()
    app.dependency_overrides[get_settings_dep] = lambda: settings
    client = TestClient(app)
    health = client.get("/healthz").json()
    assert health["latest_version"] == "9.0.0" and health["update_available"] is True
    config = client.get("/api/v1/config", headers={"X-API-Key": KEY}).json()
    assert config["latest_version"] == "9.0.0" and config["update_available"] is True


def test_config_shows_nothing_with_telemetry_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_known_release(monkeypatch)
    config = build_server_config(Settings(telemetry_allowed=False))
    assert config.latest_version is None and config.update_available is None


def test_ui_banner_only_for_a_newer_release() -> None:
    newer = UpdateStatus("0.3.0", True, "https://github.com/discmitter/verdict-agent/releases/tag/v0.3.0")
    assert "verdict-agent 0.3.0 is available" in update_banner(newer)
    assert "releases/tag/v0.3.0" in render_hero("model", update=newer)
    assert update_banner(UpdateStatus("0.2.0", False, None)) == ""
    assert update_banner(UpdateStatus()) == "" and update_banner(None) == ""
    assert "va-update" not in render_hero("model")


# ---------------------------------------------------------------- clients


def _server_config(**overrides: Any) -> ServerConfig:
    base = build_server_config(Settings(llm_provider="heuristic")).model_dump()
    return ServerConfig.model_validate({**base, **overrides})


def test_version_warning_compares_this_client_with_the_server() -> None:
    assert version_warning(_server_config(version="0.2.3"), client_version="0.2.0") is None
    warning = version_warning(_server_config(version="0.3.0"), client_version="0.2.0")
    assert warning is not None and "0.3.0" in warning


def test_version_command_prints_client_server_and_latest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "current_version", lambda: "0.2.0")
    monkeypatch.setattr(server_config_module, "current_version", lambda: "0.2.0")
    config = _server_config(version="0.3.0", latest_version="0.3.1", update_available=True)
    monkeypatch.setattr(cli, "_server_config", lambda url, key: config)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["version"]).stdout.strip() == "client  0.2.0"
    result = runner.invoke(cli.app, ["version", "--url", "http://verdict.example"])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "client  0.2.0",
        "server  0.3.0",
        "latest  0.3.1 (update available)",
    ]
    assert "warning: this client is verdict-agent 0.2.0 and the server is 0.3.0" in result.stderr


def test_version_command_fails_when_the_server_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_server_config", lambda url, key: None)
    result = CliRunner().invoke(cli.app, ["version", "--url", "http://verdict.example"])
    assert result.exit_code == 3 and "could not read" in result.stderr


def test_remote_evaluate_warns_on_a_version_mismatch_and_still_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_config_module, "current_version", lambda: "0.2.0")
    config = _server_config(version="0.3.0")
    monkeypatch.setattr(cli, "_server_config", lambda url, key: config)
    posted: list[str] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        posted.append(url)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(cli.httpx, "post", fake_post)
    item = tmp_path / "item.json"
    item.write_text(json.dumps({"title": "t", "question": "q?"}), encoding="utf-8")
    result = CliRunner().invoke(cli.app, ["evaluate", str(item), "--url", "http://verdict.example"])
    assert "warning: this client is verdict-agent 0.2.0 and the server is 0.3.0" in result.stderr
    assert len(posted) == 1  # a warning, never a failure


async def test_remote_mcp_logs_a_version_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_config_module, "current_version", lambda: "0.2.0")
    config = _server_config(version="1.0.0").model_dump(mode="json")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/config"):
            return httpx.Response(200, json=config)
        return httpx.Response(500)

    backend = RemoteBackend(
        "https://verdict.example", KEY, transport=httpx.MockTransport(handler), timeout_s=60
    )
    with capture_logs() as logs, pytest.raises(Exception, match="HTTP 500"):
        await backend.evaluate(WorkItemContext(title="t", question="q"))
    assert [e["event"] for e in logs].count("client_server_version_mismatch") == 1

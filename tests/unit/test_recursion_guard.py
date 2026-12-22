"""Recursion guard (ADR-A32): a CLI engine run by verdict-agent cannot ask verdict-agent again. Offline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from typer.testing import CliRunner

from app.cli import main as cli
from app.core.cli_engines import ENGINES, ClaudeCodeEngine, CopilotCliEngine
from app.core.config import CliEngineSettings
from app.core.llm import VerdictDraft
from app.core.recursion import ENGINE_CALL_ENV, inside_engine
from app.mcp.server import LocalBackend, build_server
from tests.unit.fakes import FakeEngine

runner = CliRunner()
SCHEMA = VerdictDraft.model_json_schema()


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "get_engine", lambda seed=None: fake)
    return fake


@pytest.fixture
def nested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENGINE_CALL_ENV, "1")


def test_inside_engine_reads_the_marker() -> None:
    assert inside_engine({ENGINE_CALL_ENV: "1"})
    assert not inside_engine({})
    assert not inside_engine({ENGINE_CALL_ENV: " "})


@pytest.mark.parametrize("name", sorted(ENGINES))
def test_every_engine_process_carries_the_marker(name: str) -> None:
    assert ENGINES[name]().env({"PATH": "/bin"})[ENGINE_CALL_ENV] == "1"


def test_claude_turns_off_hooks_even_with_custom_args() -> None:
    for engine in (ClaudeCodeEngine(), ClaudeCodeEngine(CliEngineSettings(args=["--print"]))):
        argv = engine.argv("claude", SCHEMA)
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings == {"disableAllHooks": True}


def test_copilot_turns_off_verdict_agents_mcp_server_even_with_custom_args() -> None:
    for engine in (CopilotCliEngine(), CopilotCliEngine(CliEngineSettings(args=["--prompt", "x"]))):
        argv = engine.argv("copilot", SCHEMA)
        disabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable-mcp-server"]
        assert disabled == ["verdict", "verdict-agent"]


def _item(tmp_path: Path) -> Path:
    path = tmp_path / "item.json"
    path.write_text(json.dumps({"title": "approve it", "question": "q?"}), encoding="utf-8")
    return path


@pytest.mark.usefixtures("nested")
@pytest.mark.parametrize("remote", [False, True])
def test_cli_evaluate_refuses_inside_an_engine(engine: FakeEngine, tmp_path: Path, remote: bool) -> None:
    args = ["evaluate", str(_item(tmp_path))] + (["--url", "http://127.0.0.1:9"] if remote else [])
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 3
    assert ENGINE_CALL_ENV in result.stderr and engine.evaluate_calls == 0


@pytest.mark.usefixtures("nested")
def test_cli_feedback_refuses_inside_an_engine(engine: FakeEngine) -> None:
    result = runner.invoke(cli.app, ["feedback", "v-1", "agree"])
    assert result.exit_code == 3 and ENGINE_CALL_ENV in result.stderr


def _text(result: Any) -> str:
    return " ".join(getattr(block, "text", "") for block in result.content)


@pytest.mark.usefixtures("nested")
async def test_mcp_refuses_verdicts_and_feedback_but_still_searches() -> None:
    fake = FakeEngine()
    async with Client(build_server(LocalBackend(lambda: fake))) as client:
        verdict = await client.call_tool("request_verdict", {"title": "approve it", "question": "q?"})
        feedback = await client.call_tool("record_feedback", {"verdict_id": "v-1", "outcome": "agree"})
        search = await client.call_tool("search_knowledge", {"query": "cart"})
    assert verdict.is_error and ENGINE_CALL_ENV in _text(verdict)
    assert feedback.is_error and ENGINE_CALL_ENV in _text(feedback)
    assert fake.evaluate_calls == 0
    assert not search.is_error

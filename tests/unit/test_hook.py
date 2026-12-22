"""`verdict hook` (ADR-A33): the pre-tool-use gate for Claude Code and Copilot CLI. Offline, FakeEngine."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from app.cli import hook
from app.cli import main as cli
from app.core.recursion import ENGINE_CALL_ENV
from app.schemas import MAX_CONTEXT_CHARS, VerdictResult
from tests.unit.fakes import FakeEngine

runner = CliRunner()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv, test-only
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with `main` and a feature branch one commit ahead."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    _git(tmp_path, "commit", "-q", "-am", "approve it")
    return tmp_path


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "get_engine", lambda seed=None: fake)
    for name in ("COPILOT_HOOK_DIR", "COPILOT_PROJECT_DIR", "VERDICT_URL", ENGINE_CALL_ENV):
        monkeypatch.delenv(name, raising=False)
    return fake


def claude_event(command: str, cwd: Path) -> str:
    return json.dumps(
        {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Bash",
         "tool_input": {"command": command}, "cwd": str(cwd)}
    )  # fmt: skip


def copilot_event(command: str, cwd: Path) -> str:
    return json.dumps(
        {"sessionId": "s", "timestamp": 1, "cwd": str(cwd), "toolName": "bash",
         "toolArgs": json.dumps({"command": command})}
    )  # fmt: skip


def run_hook(event: str, *args: str, env: dict[str, str] | None = None) -> Any:
    result = runner.invoke(cli.app, ["hook", *args], input=event, env=env)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout) if result.stdout.strip() else None


# --- parsing --------------------------------------------------------------------------------------


def test_parse_event_reads_both_clients(tmp_path: Path) -> None:
    for raw in (claude_event("gh pr create", tmp_path), copilot_event("gh pr create", tmp_path)):
        event = hook.parse_event(raw)
        assert event is not None
        assert event.command == "gh pr create"
        assert event.cwd == tmp_path
    assert hook.parse_event("not json") is None
    assert hook.parse_event(json.dumps({"tool_input": {"file_path": "x"}})) is None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("gh pr create --fill", hook.Gate("pr")),
        (
            'gh pr create -B develop --title "Retry webhook"',
            hook.Gate("pr", base="develop", title="Retry webhook"),
        ),
        ("git push -u origin feature && gh pr create --base=main", hook.Gate("pr", base="main")),
        ("GH_PROMPT_DISABLED=1 /usr/bin/gh pr create", hook.Gate("pr")),
        ("gh.exe pr create", hook.Gate("pr")),
        ("gh pr view 12", None),
        ('echo "gh pr create"', None),
        ("git push", None),
    ],
)
def test_find_gate(command: str, expected: hook.Gate | None) -> None:
    assert hook.find_gate(command) == expected


def test_find_gate_push_only_on_request() -> None:
    assert hook.find_gate("git push origin feature", on_push=True) == hook.Gate("push")
    assert hook.find_gate('gh pr create --title "unbalanced') == hook.Gate("pr")


def test_protocol_follows_the_event_shape(tmp_path: Path) -> None:
    claude, copilot = (
        hook.parse_event(claude_event("x", tmp_path)),
        hook.parse_event(copilot_event("x", tmp_path)),
    )
    assert claude is not None and claude.protocol == "claude"
    assert copilot is not None and copilot.protocol == "copilot"


def test_agent_name() -> None:
    assert hook.agent_name({}) == "claude-code-hook"
    assert hook.agent_name({"COPILOT_HOOK_DIR": "/r", "CLAUDE_PROJECT_DIR": "/r"}) == "copilot-cli-hook"


def test_repo_name_drops_credentials() -> None:
    assert hook.repo_name("https://user:secret@github.com/org/repo.git") == "org/repo"
    assert hook.repo_name("git@github.com:org/repo.git") == "org/repo"


def test_build_context_truncates_the_diff() -> None:
    snapshot = hook.GitSnapshot(base="main", branch="b", subjects=["one"], diff="+x\n" * MAX_CONTEXT_CHARS)
    ctx = hook.build_context(hook.Gate("pr"), snapshot, "claude-code-hook", [], None)
    assert len(ctx.context) <= MAX_CONTEXT_CHARS
    assert ctx.context.endswith(hook.TRUNCATED)
    assert ctx.title == "one"
    assert ctx.source.agent == "claude-code-hook"


# --- output formats -------------------------------------------------------------------------------


def test_output_formats() -> None:
    claude = hook.hook_output("claude", "deny", "why")
    assert claude == {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                               "permissionDecisionReason": "why"}
    }  # fmt: skip
    assert hook.hook_output("copilot", "ask", "why") == {
        "permissionDecision": "ask",
        "permissionDecisionReason": "why",
    }
    assert hook.hook_output("copilot", None, "why", message="note") is None
    assert hook.hook_output("claude", None, "why", message="note") == {"systemMessage": "note"}


# --- the command ----------------------------------------------------------------------------------


@pytest.mark.parametrize("client", ["claude", "copilot"])
@pytest.mark.parametrize(
    ("title", "decision"), [("reject it", "deny"), ("risky", "ask"), ("approve it", None)]
)
def test_hook_answers_in_the_callers_format(
    engine: FakeEngine, repo: Path, client: str, title: str, decision: str | None
) -> None:
    command = f'gh pr create --base main --title "{title}"'
    if client == "claude":
        out = run_hook(claude_event(command, repo), "--local")
        got = (out or {}).get("hookSpecificOutput", {}).get("permissionDecision")
    else:
        out = run_hook(copilot_event(command, repo), "--local", env={"COPILOT_HOOK_DIR": str(repo)})
        got = (out or {}).get("permissionDecision")
    assert got == decision
    assert engine.evaluate_calls == 1
    if decision == "deny":
        reason = (
            out["hookSpecificOutput"]["permissionDecisionReason"]
            if client == "claude"
            else out["permissionDecisionReason"]
        )
        assert "REJECTED" in reason


def test_copilot_running_a_claude_code_hook_gets_claude_codes_format(engine: FakeEngine, repo: Path) -> None:
    """Copilot sends Claude Code's fields for `PreToolUse` and honours `hookSpecificOutput` (1.0.129)."""
    event = claude_event('gh pr create --base main --title "reject it"', repo)
    out = run_hook(event, "--local", env={"COPILOT_HOOK_DIR": str(repo)})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert engine.last_ctx is not None
    assert engine.last_ctx.source.agent == "copilot-cli-hook"


def test_hook_ignores_other_commands(engine: FakeEngine, repo: Path) -> None:
    assert run_hook(claude_event("pytest -q", repo), "--local") is None
    assert run_hook(claude_event("git push", repo), "--local") is None
    assert engine.evaluate_calls == 0


def test_hook_is_a_no_op_inside_an_engine(engine: FakeEngine, repo: Path) -> None:
    out = run_hook(claude_event("gh pr create --base main", repo), "--local", env={ENGINE_CALL_ENV: "1"})
    assert out is None
    assert engine.evaluate_calls == 0


def test_hook_fails_open_by_default_and_closed_on_request(engine: FakeEngine, repo: Path) -> None:
    event = claude_event("gh pr create --base main", repo)
    open_ = run_hook(event)  # no VERDICT_URL and no --local
    assert "hookSpecificOutput" not in open_
    assert "VERDICT_URL" in open_["systemMessage"]
    closed = run_hook(event, "--fail-closed")
    assert closed["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert engine.evaluate_calls == 0


def test_hook_fails_open_when_the_server_is_unreachable(engine: FakeEngine, repo: Path) -> None:
    out = run_hook(
        claude_event("gh pr create --base main", repo), "--url", "http://127.0.0.1:9", "--timeout", "5"
    )
    assert "hookSpecificOutput" not in out
    assert "no verdict" in out["systemMessage"]


def test_hook_skips_an_empty_diff(engine: FakeEngine, repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    assert run_hook(claude_event("gh pr create --base main", repo), "--local") is None
    assert engine.evaluate_calls == 0


def test_hook_outside_a_repository_fails_open(engine: FakeEngine, tmp_path: Path) -> None:
    out = run_hook(claude_event("gh pr create", tmp_path), "--local")
    assert "no git repository" in out["systemMessage"]


def test_hook_engine_error_fails_open(
    monkeypatch: pytest.MonkeyPatch, engine: FakeEngine, repo: Path
) -> None:
    def boom(*_: Any) -> VerdictResult:
        raise RuntimeError("engine down")

    monkeypatch.setattr(cli, "_hook_verdict", boom)
    out = run_hook(claude_event("gh pr create --base main", repo), "--local")
    assert "engine down" in out["systemMessage"]


def test_hook_remote_exit_is_caught(monkeypatch: pytest.MonkeyPatch, engine: FakeEngine, repo: Path) -> None:
    def refused(*_: Any) -> VerdictResult:
        raise typer.Exit(3)

    monkeypatch.setattr(cli, "_evaluate_remote", refused)
    out = run_hook(claude_event("gh pr create --base main", repo), "--url", "http://x", "--fail-closed")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

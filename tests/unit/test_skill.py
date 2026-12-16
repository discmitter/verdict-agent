"""The Agent Skill in skills/verdict-agent must stay in sync with the MCP tools, the CLI and the contract."""

from __future__ import annotations

import re
from pathlib import Path

import typer

from app.cli import main as cli
from app.mcp.server import LocalBackend, build_server
from app.schemas import WorkItemContext
from tests.unit.fakes import FakeEngine

SKILL = Path(__file__).resolve().parents[2] / "skills" / "verdict-agent" / "SKILL.md"


def _frontmatter(text: str) -> dict[str, str]:
    block = text.split("---")[1]
    return dict(line.split(": ", 1) for line in block.strip().splitlines())


def test_frontmatter_follows_the_agent_skills_spec() -> None:
    meta = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert meta["name"] == SKILL.parent.name
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", meta["name"])
    assert 0 < len(meta["description"]) <= 1024
    assert len(meta.get("compatibility", "")) <= 500


async def test_tools_the_skill_relies_on_exist() -> None:
    tools = {t.name for t in await build_server(LocalBackend(FakeEngine)).list_tools()}
    text = SKILL.read_text(encoding="utf-8")
    relied_on = {"request_verdict", "list_scopes"}
    assert all(f"`{name}`" in text for name in relied_on)
    assert relied_on <= tools


def test_cli_usage_and_example_match_the_code() -> None:
    text = SKILL.read_text(encoding="utf-8")
    # Read the options from the Click command, not from --help: rich styles the help text (ANSI codes in CI).
    evaluate = typer.main.get_command(cli.app).commands["evaluate"]  # type: ignore[attr-defined]
    options = {opt for param in evaluate.params for opt in param.opts}
    assert {"--json", "--url", "--scope"} <= options
    example = re.search(r"```json\n(.*?)```", text, re.DOTALL)
    assert example is not None
    WorkItemContext.model_validate_json(example.group(1))

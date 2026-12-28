"""The Claude Code / Copilot CLI plugins (ADR-A33) must match the package, apm.yml and the real CLI."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import typer
import yaml

from app.cli import main as cli

ROOT = Path(__file__).resolve().parents[2]


def _json(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _marketplace() -> dict[str, Any]:
    return _json(ROOT / ".claude-plugin" / "marketplace.json")


def _plugin_dir(name: str) -> Path:
    (entry,) = [p for p in _marketplace()["plugins"] if p["name"] == name]
    return (ROOT / entry["source"]).resolve()


def test_marketplace_lists_both_plugins_with_matching_manifests() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    names = [p["name"] for p in _marketplace()["plugins"]]
    assert names == ["verdict-agent", "verdict-agent-gate"]
    for name in names:
        manifest = _json(_plugin_dir(name) / ".claude-plugin" / "plugin.json")
        assert manifest["name"] == name
        assert manifest["version"] == version


def test_main_plugin_ships_the_skill_and_the_same_mcp_server_as_apm() -> None:
    root = _plugin_dir("verdict-agent")
    manifest = _json(root / ".claude-plugin" / "plugin.json")
    assert (root / manifest["skills"] / "verdict-agent" / "SKILL.md").is_file()
    # The gate's hook must never load with the main plugin: it is opt-in.
    assert "hooks" not in manifest
    assert not (root / "hooks").exists()
    server = manifest["mcpServers"]["verdict-agent"]  # CLI engines disable a server by this name
    (apm,) = yaml.safe_load((ROOT / "apm.yml").read_text(encoding="utf-8"))["dependencies"]["mcp"]
    # The same release and command. The plugin is local unless VERDICT_URL is set (`${VAR:-}`, verified in
    # Claude Code and Copilot CLI); APM stays remote, as its other targets may not expand a default.
    assert (server["command"], server["args"][:-1]) == (apm["command"], apm["args"][:-1])
    assert server["args"][-2:] == ["--url", "${VERDICT_URL:-}"] and apm["args"][-1] == "${VERDICT_URL}"
    assert all(value == f"${{{name}:-}}" for name, value in server["env"].items())
    assert {"VERDICT_API_KEY", "VERDICT_PROJECT_DIR", "KNOWLEDGE_DIR", "LLM_PROVIDER"} <= set(server["env"])


def test_gate_runs_verdict_hook_before_shell_tools() -> None:
    hooks = _json(_plugin_dir("verdict-agent-gate") / "hooks" / "hooks.json")["hooks"]
    (entry,) = hooks["PreToolUse"]
    # Claude Code calls its shell tools Bash and PowerShell; Copilot CLI names its own bash and powershell.
    assert set(entry["matcher"].split("|")) == {"Bash", "PowerShell", "bash", "powershell"}
    (command,) = entry["hooks"]
    assert command["command"].endswith(" verdict hook")
    assert command["timeout"] >= 400  # a verdict over a CLI provider can take minutes
    assert "hook" in typer.main.get_command(cli.app).commands  # type: ignore[attr-defined]

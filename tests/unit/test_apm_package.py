"""apm.yml (the APM package manifest) must point at the real skill and start the real MCP command."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import typer
import yaml

from app.cli import main as cli

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "site" / "src" / "content" / "docs" / "guides" / "coding-agents.mdx"


def _manifest() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((ROOT / "apm.yml").read_text(encoding="utf-8"))
    return data


def _server() -> dict[str, Any]:
    (server,) = _manifest()["dependencies"]["mcp"]
    return dict(server)


def test_package_metadata_matches_the_project() -> None:
    manifest = _manifest()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert manifest["name"] == project["name"]
    assert manifest["version"] == project["version"]
    assert manifest["license"] == project["license"]["text"]
    # APM installs every skills/<name>/SKILL.md; the package exists to ship this one.
    assert (ROOT / "skills" / manifest["name"] / "SKILL.md").is_file()


def test_mcp_server_runs_the_documented_command() -> None:
    server = _server()
    # CLI engines disable an MCP server by this name, so a verdict never calls verdict-agent again.
    assert server["name"] == "verdict-agent"
    assert (server["registry"], server["transport"], server["command"]) == (False, "stdio", "uvx")
    args = server["args"]
    assert " ".join(args[:4]) in GUIDE.read_text(encoding="utf-8")
    assert args[2:4] == ["verdict", "mcp"]
    mcp = typer.main.get_command(cli.app).commands["mcp"]  # type: ignore[attr-defined]
    options = {opt for param in mcp.params for opt in param.opts}
    assert args[4] in options
    # The key reaches the server only through the variable the --api-key option reads.
    envvars = {param.envvar for param in mcp.params if param.envvar}
    assert set(server["env"]) <= envvars
    assert all(value == f"${{{key}}}" for key, value in server["env"].items())

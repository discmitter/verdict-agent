"""Local mode of `verdict mcp`: the session's project, its knowledge base and settings (ADR-A37)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.types import Implementation, ListRootsResult, Root

from app.core.config import Settings
from app.mcp.project import (
    COPILOT_CWD_ENV,
    PROJECT_DIR_ENV,
    SessionInfo,
    cli_engine_order,
    find_knowledge_dir,
    path_from_uri,
    project_data_dir,
    project_root,
    resolve_project,
    user_data_dir,
)
from app.mcp.server import ProjectBackend, build_server
from tests.unit.fakes import FakeEngine

SETTINGS_ENV = ("LLM_PROVIDER", "CLI_ENGINES", "KNOWLEDGE_DIR", "DATA_DIR", "QDRANT_PATH", "QDRANT_URL")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (*SETTINGS_ENV, PROJECT_DIR_ENV, COPILOT_CWD_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "appdata"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _project(tmp_path: Path, name: str = "shop", kb: str | None = "docs/adr") -> Path:
    root = tmp_path / name
    (root / kb if kb else root).mkdir(parents=True)
    return root


def test_the_project_comes_from_the_env_then_roots_then_copilot_then_cwd(tmp_path: Path) -> None:
    a, b, c, d = (tmp_path / n for n in "abcd")
    roots = SessionInfo(roots=[a.as_uri()])
    assert project_root(roots, {PROJECT_DIR_ENV: str(b), COPILOT_CWD_ENV: str(c)}, d) == b.resolve()
    assert project_root(roots, {COPILOT_CWD_ENV: str(c)}, d) == a.resolve()
    assert project_root(SessionInfo(), {COPILOT_CWD_ENV: str(c)}, d) == c.resolve()
    assert project_root(SessionInfo(roots=["https://example.com/x"]), {}, d) == d.resolve()


def test_file_uris_become_local_paths(tmp_path: Path) -> None:
    assert path_from_uri(tmp_path.as_uri()) == tmp_path
    assert path_from_uri((tmp_path / "with space").as_uri()) == tmp_path / "with space"
    assert path_from_uri("https://example.com/repo") is None


def test_the_knowledge_base_is_the_first_existing_candidate(tmp_path: Path) -> None:
    root = _project(tmp_path, kb="docs/adr")
    (root / "docs" / "decisions").mkdir()
    assert find_knowledge_dir(root, None) == root / "docs" / "adr"
    (root / "knowledge").mkdir()
    assert find_knowledge_dir(root, None) == root / "knowledge"
    assert find_knowledge_dir(root, "docs/decisions") == root / "docs" / "decisions"  # KNOWLEDGE_DIR wins
    assert find_knowledge_dir(root, "missing") is None
    assert find_knowledge_dir(_project(tmp_path, "empty", kb=None), None) is None


def test_each_project_gets_its_own_data_folder_outside_the_repo(tmp_path: Path) -> None:
    env = {"LOCALAPPDATA": str(tmp_path / "local"), "HOME": str(tmp_path / "home")}
    one = project_data_dir(tmp_path / "team-a" / "api", env, "win32")
    other = project_data_dir(tmp_path / "team-b" / "api", env, "win32")
    assert one != other and one.parent == tmp_path / "local" / "verdict-agent" / "projects"
    assert one.name.startswith("api-") and other.name.startswith("api-")
    upper, lower = (project_data_dir(tmp_path / n, env, "win32") for n in ("API", "api"))
    assert upper.name.lower() == lower.name.lower()  # Windows paths ignore case: one project, one hash
    assert user_data_dir({"HOME": "/h"}, "darwin") == Path("/h/Library/Application Support/verdict-agent")
    assert user_data_dir({"HOME": "/h"}, "linux") == Path("/h/.local/share/verdict-agent")
    assert user_data_dir({"HOME": "/h", "XDG_DATA_HOME": "/x"}, "linux") == Path("/x/verdict-agent")


def test_the_host_cli_answers_first() -> None:
    assert cli_engine_order("copilot-cli")[0] == "copilot"
    assert cli_engine_order("claude-code")[0] == "claude"
    assert cli_engine_order("antigravity")[0] == "antigravity"
    unknown = cli_engine_order("some-editor")
    assert unknown[0] == "claude" and sorted(unknown) == sorted(cli_engine_order("copilot-cli"))


def test_local_defaults_apply_only_where_the_environment_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    (root / ".env").write_text("QDRANT_URL=http://their-app:6333\nLLM_PROVIDER=google\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("LLM_PROVIDER", "")  # what `${LLM_PROVIDER:-}` passes when the user set nothing
    project = resolve_project(SessionInfo(client_name="copilot-cli"))
    s = project.settings
    assert project.root == root.resolve() and project.knowledge_dir == root / "docs" / "adr"
    assert s.qdrant_url is None and s.llm_provider == "cli"  # the project's .env is not ours
    assert s.cli_engines[0] == "copilot"
    assert Path(s.data_dir).is_relative_to(tmp_path / "appdata")
    assert s.qdrant_path == str(Path(s.data_dir) / "qdrant")

    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("DATA_DIR", ":memory:")
    monkeypatch.setenv("KNOWLEDGE_DIR", "docs")
    explicit = resolve_project(SessionInfo()).settings
    assert explicit.llm_provider == "anthropic" and explicit.data_dir == ":memory:"
    assert explicit.qdrant_path == ":memory:" and explicit.knowledge_dir == str(root / "docs")


class Builds:
    """Records the settings each engine was built with."""

    def __init__(self) -> None:
        self.settings: list[Settings] = []

    def __call__(self, settings: Any) -> FakeEngine:
        self.settings.append(settings)
        return FakeEngine()


def _roots_callback(root: Path) -> Any:
    async def callback(context: Any) -> ListRootsResult:
        return ListRootsResult(roots=[Root(uri=root.as_uri(), name=root.name)])

    return callback


async def test_claude_code_roots_pick_the_project_on_the_first_call(tmp_path: Path) -> None:
    root = _project(tmp_path)
    builds = Builds()
    client = Client(
        build_server(ProjectBackend(builds)),
        list_roots_callback=_roots_callback(root),
        client_info=Implementation(name="claude-code", version="1"),
    )
    async with client:
        first = await client.call_tool("request_verdict", {"title": "t", "question": "Add tenacity?"})
        await client.call_tool("list_scopes", {})
    assert not first.is_error, first.content
    assert len(builds.settings) == 1  # built once, on the first call
    built = builds.settings[0]
    assert built.knowledge_dir == str(root / "docs" / "adr") and built.cli_engines[0] == "claude"


async def test_a_client_without_roots_uses_copilots_working_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, kb="knowledge")
    monkeypatch.setenv(COPILOT_CWD_ENV, str(root))
    builds = Builds()
    client = Client(
        build_server(ProjectBackend(builds)), client_info=Implementation(name="copilot-cli", version="1")
    )
    async with client:
        result = await client.call_tool("search_knowledge", {"query": "retries"})
    assert not result.is_error, result.content
    assert builds.settings[0].knowledge_dir == str(root / "knowledge")
    assert builds.settings[0].cli_engines[0] == "copilot"


async def test_no_knowledge_base_is_a_clear_tool_error_until_one_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, kb=None)
    monkeypatch.setenv(PROJECT_DIR_ENV, str(root))
    builds = Builds()
    async with Client(build_server(ProjectBackend(builds))) as client:
        missing = await client.call_tool("request_verdict", {"title": "t", "question": "q?"})
        (root / "docs" / "adr").mkdir(parents=True)
        found = await client.call_tool("request_verdict", {"title": "t", "question": "q?"})
    message = str(missing.content)
    assert missing.is_error and "no knowledge base" in message and "docs/adr" in message
    assert not found.is_error and len(builds.settings) == 1

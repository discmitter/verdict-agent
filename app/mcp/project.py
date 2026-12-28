"""Local mode of `verdict mcp`: the engine for the project the coding agent works in (ADR-A37).

Without `--url`, `verdict mcp` answers from the project's own decision records, on the user's coding-agent
subscription, with nothing to deploy. The project is not the server's working directory in every client
(Copilot CLI starts a plugin's server in the plugin's folder), so it is found per session, on the first tool
call:

1. `VERDICT_PROJECT_DIR`, when set;
2. the client's first MCP root (Claude Code sends the project folder);
3. `COPILOT_SESSION_CWD` (Copilot CLI's working folder; it sends no roots);
4. the server's working directory.

Settings come from the process environment only, never from a `.env` file: the server runs inside someone
else's project, whose `.env` belongs to their application (a `QDRANT_URL` there would point the index at their
database). An empty variable counts as unset, so a plugin manifest can pass `${VAR:-}` through. What the
environment does not set, local mode decides:

- `KNOWLEDGE_DIR`: the first existing folder of `KNOWLEDGE_CANDIDATES` in the project;
- `DATA_DIR` (index, verdict history, feedback): a folder per project under the user's data directory, never
  inside the repository;
- `LLM_PROVIDER`: `cli`, the host's own coding-agent CLI first, on the user's subscription.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from pydantic_settings import SettingsConfigDict

from app.core.cli_engines import ENGINES
from app.core.config import Settings

PROJECT_DIR_ENV = "VERDICT_PROJECT_DIR"
COPILOT_CWD_ENV = "COPILOT_SESSION_CWD"
# Folders searched for decision records, in this order; the first one that exists is the knowledge base.
KNOWLEDGE_CANDIDATES = ("knowledge", "docs/adr", "docs/decisions", "adr", "docs")
# MCP client name fragment → the CLI engine of that host, tried first.
HOST_ENGINES = {
    "claude": "claude",
    "copilot": "copilot",
    "antigravity": "antigravity",
    "gemini": "gemini",
    "codex": "codex",
}


class LocalSettings(Settings):
    """Settings from the process environment only; an empty variable is unset."""

    model_config = SettingsConfigDict(**{**Settings.model_config, "env_file": None, "env_ignore_empty": True})


@dataclass(frozen=True)
class SessionInfo:
    """What the client told this session: its MCP roots (`file://` URIs) and its name."""

    roots: list[str] = field(default_factory=list)
    client_name: str | None = None


@dataclass(frozen=True)
class Project:
    root: Path
    knowledge_dir: Path | None  # None: no knowledge base found
    settings: Settings


def path_from_uri(uri: str) -> Path | None:
    """A local path from a `file://` URI; None for any other scheme."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    raw = url2pathname(unquote(parsed.path)) if sys.platform == "win32" else unquote(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
        raw = f"//{parsed.netloc}{raw}"  # a UNC share
    return Path(raw)


def project_root(session: SessionInfo, environ: Mapping[str, str], cwd: Path) -> Path:
    if explicit := environ.get(PROJECT_DIR_ENV, "").strip():
        return Path(explicit).expanduser().resolve()
    for uri in session.roots:
        if (path := path_from_uri(uri)) is not None:
            return path.resolve()
    if copilot := environ.get(COPILOT_CWD_ENV, "").strip():
        return Path(copilot).resolve()
    return cwd.resolve()


def find_knowledge_dir(root: Path, configured: str | None) -> Path | None:
    """`KNOWLEDGE_DIR` (relative to the project) when set, else the first existing candidate folder."""
    if configured:
        path = Path(configured).expanduser()
        path = path if path.is_absolute() else root / path
        return path if path.is_dir() else None
    for candidate in KNOWLEDGE_CANDIDATES:
        if (root / candidate).is_dir():
            return root / candidate
    return None


def user_data_dir(environ: Mapping[str, str], platform: str = sys.platform) -> Path:
    """Where verdict-agent keeps per-user data: the platform's usual application data folder."""
    home = Path(environ.get("USERPROFILE") or environ.get("HOME") or Path.home())
    if platform == "win32":
        base = Path(environ["LOCALAPPDATA"]) if environ.get("LOCALAPPDATA") else home / "AppData" / "Local"
    elif platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(environ["XDG_DATA_HOME"]) if environ.get("XDG_DATA_HOME") else home / ".local" / "share"
    return base / "verdict-agent"


def project_data_dir(root: Path, environ: Mapping[str, str], platform: str = sys.platform) -> Path:
    """One folder per project: its name for people, a hash of its path so two `api` repos never share."""
    key = str(root).lower() if platform == "win32" else str(root)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", root.name).strip("-.") or "project"
    return user_data_dir(environ, platform) / "projects" / f"{name[:40]}-{digest}"


def host_engine(client_name: str | None) -> str | None:
    name = (client_name or "").lower()
    return next((engine for fragment, engine in HOST_ENGINES.items() if fragment in name), None)


def cli_engine_order(client_name: str | None) -> list[str]:
    """Every supported CLI engine, the host's own first: the first one installed answers."""
    host = host_engine(client_name)
    return [*([host] if host else []), *(name for name in ENGINES if name != host)]


def resolve_project(session: SessionInfo, cwd: Path | None = None, platform: str = sys.platform) -> Project:
    """The project of this session and its settings; what the environment sets explicitly always wins."""
    base = LocalSettings()
    explicit = base.model_fields_set
    root = project_root(session, os.environ, cwd or Path.cwd())
    knowledge = find_knowledge_dir(root, base.knowledge_dir if "knowledge_dir" in explicit else None)
    data_dir = base.data_dir if "data_dir" in explicit else str(project_data_dir(root, os.environ, platform))
    updates: dict[str, object] = {"data_dir": data_dir}
    if knowledge is not None:
        updates["knowledge_dir"] = str(knowledge)
    if "qdrant_path" not in explicit:
        updates["qdrant_path"] = ":memory:" if data_dir == ":memory:" else str(Path(data_dir) / "qdrant")
    if "llm_provider" not in explicit:
        updates["llm_provider"] = "cli"
    if "cli_engines" not in explicit:
        updates["cli_engines"] = cli_engine_order(session.client_name)
    return Project(root=root, knowledge_dir=knowledge, settings=base.model_copy(update=updates))


def no_knowledge_message(project: Project) -> str:
    configured = os.environ.get("KNOWLEDGE_DIR", "").strip()
    if configured:
        return f"KNOWLEDGE_DIR={configured} is not a folder in {project.root}"
    folders = ", ".join(KNOWLEDGE_CANDIDATES)
    return (
        f"no knowledge base in {project.root}: put Markdown decision records (ADRs, runbooks, standards) in "
        f"one of {folders}, or set KNOWLEDGE_DIR. Set {PROJECT_DIR_ENV} if this is not the project folder."
    )

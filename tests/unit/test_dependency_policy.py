"""DEPENDENCY_POLICY_SOURCE: which document check_dependency_policy reads (ADR-A40)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError
from qdrant_client import QdrantClient

from app.core.config import DEFAULT_DEPENDENCY_POLICY, Settings
from app.graph.service import GraphVerdictEngine, build_engine
from app.graph.tools import KnowledgeToolKit, names_source
from app.rag import HashingEmbedder, KnowledgeStore
from app.schemas import WorkItemContext


def _policy(title: str, approved: str, forbidden: str) -> str:
    return (
        f"# {title}\n\n## Approved runtime libraries\n\n- `{approved}` — fine\n\n"
        f"## Forbidden libraries\n\n- `{forbidden}` — never; use `{approved}` instead.\n"
    )


def _store(files: dict[str, str]) -> KnowledgeStore:
    store = KnowledgeStore(QdrantClient(location=":memory:"), HashingEmbedder())
    store.ingest(files)
    return store


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("ADR-001", "ADR-001-tech-stack.md"),
        ("adr-001", "ADR-001-tech-stack.md"),
        ("ADR-001", "payments/ADR-001-tech-stack.md"),
        ("ADR-014", "ADR-014_dependencies.md"),
        ("0003-dependencies.md", "docs/adr/0003-dependencies.md"),
        ("0003", "docs/adr/0003-dependencies.md"),
        ("adr/0003", "docs/adr/0003-dependencies.md"),
        ("docs/adr/0003-dependencies.md", "docs/adr/0003-dependencies.md"),
        ("docs/adr/0003", "teams/payments/docs/adr/0003-dependencies.md"),
    ],
)
def test_names_source_matches(name: str, source: str) -> None:
    assert names_source(name, source)


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("ADR-001", "ADR-0010-caching.md"),  # the name must end where a word ends
        ("ADR-001", "ADR-002-security.md"),
        ("ADR-001", "ADR-001/notes.md"),  # a folder is not the file name
        ("adr/0003", "docs/decisions/0003-dependencies.md"),
        ("docs/adr/0003", "adr/0003-dependencies.md"),  # more folders than the path has
        ("0003-dependencies", "docs/adr/00031-dependencies.md"),
    ],
)
def test_names_source_rejects(name: str, source: str) -> None:
    assert not names_source(name, source)


def test_default_reads_the_seed_policy(engine: GraphVerdictEngine) -> None:
    assert engine.settings.dependency_policy_source == DEFAULT_DEPENDENCY_POLICY
    result = KnowledgeToolKit(engine.store).check_dependency_policy("tenacity")
    assert result.data["status"] == "approved"
    assert result.data["source"] == "ADR-001-tech-stack.md"
    assert [c.source for c in result.citations] == ["ADR-001-tech-stack.md"]


def test_a_custom_name_is_found() -> None:
    store = _store(
        {
            "ADR-001-unrelated.md": "# ADR-001: Something else\n\nNo libraries here.",
            "ADR-014-dependencies.md": _policy("ADR-014: Dependencies", "httpx", "requests"),
        }
    )
    kit = KnowledgeToolKit(store, dependency_policy="ADR-014")
    forbidden = kit.check_dependency_policy("requests")
    assert forbidden.data["status"] == "forbidden"
    assert forbidden.data["source"] == "ADR-014-dependencies.md"
    assert forbidden.data["alternative"] == "Use `httpx` instead."
    assert "ADR-014" in kit.langchain_tools()[1].description


def test_a_custom_path_is_found() -> None:
    store = _store({"docs/adr/0003-dependencies.md": _policy("Dependencies", "httpx", "requests")})
    result = KnowledgeToolKit(store, dependency_policy="adr/0003").check_dependency_policy("httpx")
    assert result.data == {
        "package": "httpx",
        "status": "approved",
        "reason": "`httpx` — fine",
        "source": "docs/adr/0003-dependencies.md",
        "alternative": "",
    }


def test_the_nearest_scope_wins() -> None:
    store = _store(
        {
            "ADR-014-dependencies.md": _policy("Company-wide", "tenacity", "requests"),
            "payments/ADR-014-dependencies.md": _policy("Payments", "httpx", "tenacity"),
        }
    )
    company = KnowledgeToolKit(store, dependency_policy="ADR-014").check_dependency_policy("tenacity")
    assert (company.data["status"], company.data["source"]) == ("approved", "ADR-014-dependencies.md")
    payments = KnowledgeToolKit(store, scopes=["payments"], dependency_policy="ADR-014")
    team = payments.check_dependency_policy("tenacity")
    assert (team.data["status"], team.data["source"]) == ("forbidden", "payments/ADR-014-dependencies.md")
    other = KnowledgeToolKit(store, scopes=["search"], dependency_policy="ADR-014")
    assert other.check_dependency_policy("tenacity").data["source"] == "ADR-014-dependencies.md"


def test_a_missing_policy_names_the_configured_source(engine: GraphVerdictEngine) -> None:
    result = KnowledgeToolKit(engine.store, dependency_policy="ADR-014").check_dependency_policy("tenacity")
    assert result.text == "no dependency policy (ADR-014) in the knowledge base"
    assert result.data == {"package": "tenacity", "status": "unknown"}
    assert not result.citations


def test_a_similar_number_is_not_the_policy() -> None:
    store = _store({"ADR-0010-caching.md": _policy("ADR-0010: Caching", "cachetools", "redis")})
    result = KnowledgeToolKit(store).check_dependency_policy("cachetools")
    assert result.text == "no dependency policy (ADR-001) in the knowledge base"


async def test_the_engine_uses_the_setting(tmp_path: Path, settings_factory: Callable[..., Settings]) -> None:
    policy = tmp_path / "docs" / "adr"
    policy.mkdir(parents=True)
    (policy / "0003-dependencies.md").write_text(
        _policy("Dependencies", "tenacity", "requests"), encoding="utf-8"
    )
    settings = settings_factory(knowledge_dir=str(tmp_path), dependency_policy_source="docs\\adr\\0003")
    assert settings.dependency_policy_source == "docs/adr/0003"
    v = await build_engine(settings).evaluate(
        WorkItemContext(
            title="Add tenacity for retries",
            question="Should we add the `tenacity` library to retry with exponential backoff?",
        )
    )
    checks = [t for t in v.tool_calls if t.name == "check_dependency_policy"]
    assert checks and "tenacity: approved" in checks[0].result_summary


@pytest.mark.parametrize("value", ["", "  ", "/"])
def test_an_empty_source_is_rejected(value: str, settings_factory: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError):
        settings_factory(dependency_policy_source=value)

"""Shared offline fixtures: heuristic provider, hashing embedder, in-memory Qdrant and SQLite."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from app.core.config import Settings
from app.graph.service import GraphVerdictEngine, build_engine

REPO_ROOT = Path(__file__).resolve().parents[1]


def make_offline_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "llm_provider": "heuristic",
        "fallback_provider": "heuristic",
        "heuristic_may_resolve": True,  # the heuristic stands in for a real model in these tests
        "embedding_backend": "hashing",
        "qdrant_url": None,
        "qdrant_path": ":memory:",
        "data_dir": ":memory:",
        "knowledge_dir": str(REPO_ROOT / "knowledge"),
        "seed_on_startup": True,
        "langfuse_public_key": None,
        "langfuse_secret_key": None,
        "anthropic_api_key": None,
        "google_api_key": None,
        "log_level": "WARNING",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
def offline_settings() -> Settings:
    return make_offline_settings()


@pytest.fixture
def engine(offline_settings: Settings) -> GraphVerdictEngine:
    return build_engine(offline_settings)


@pytest.fixture
def settings_factory() -> Callable[..., Settings]:
    """Build offline settings with overrides, e.g. `settings_factory(llm_provider="anthropic")`."""
    return make_offline_settings

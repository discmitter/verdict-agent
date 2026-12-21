"""Hybrid retrieval guard (ADR-A25): short questions and code identifiers against rules that name them.

Runs only with the real model (VERDICT_EVAL_EMBEDDING=fastembed, the "production embedder" CI job). The dense
model alone ranks these poorly: a bare identifier or a five-word Polish question carries little meaning for a
small multilingual embedder. The lexical side (words and identifiers, sparse BM25) must lift the right rule to
the top without grounding the off-topic questions.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from qdrant_client import QdrantClient

from app.core.config import Settings
from app.rag import KnowledgeStore, make_embedder
from tests.evals import harness

KB = Path(__file__).parent / "hybrid"

IDENTIFIER_QUESTIONS = [  # (question, rule that answers it)
    ("Czy RetryBudget może wynosić zero?", "rules/retry-budget.md"),
    ("What should MaxPoolSize be for a background worker?", "rules/connection-pool.md"),
    ("Czy możemy dodać nowy wpis do KnownIssues?", "rules/known-issues.md"),
    ("Can we extend an entry in FeatureFlagRegistry?", "rules/feature-flags.md"),
    ("Jaką wartość idempotency_ttl_hours ustawić?", "rules/idempotency.md"),
    ("Is the auto_merge label required?", "rules/merge-policy.md"),
]
SHORT_QUESTIONS = [
    ("Czy bot może zmergować PR bez prośby autora?", "rules/merge-policy.md"),
    ("Ile razy ponawiać żądania HTTP?", "rules/retry-budget.md"),
    ("Jak duża może być pula połączeń do bazy?", "rules/connection-pool.md"),
    ("Kiedy usuwać stare flagi?", "rules/feature-flags.md"),
    ("W jakiej strefie czasowej zapisywać daty?", "rules/timestamps.md"),
    ("Czy nowe ostrzeżenie lintera blokuje merge?", "rules/known-issues.md"),
]
OFF_TOPIC = [
    "Jaki framework CSS wybrać do strony marketingowej?",
    "Gdzie zorganizować wyjazd integracyjny zespołu?",
    "What colour should the company logo be?",
    "Czy kupić nowe laptopy dla zespołu?",
]

pytestmark = pytest.mark.skipif(
    harness.eval_embedding() != "fastembed", reason="calibration guard for the real embedding model only"
)


def make_store(mode: str) -> KnowledgeStore:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    embedder = make_embedder("fastembed", settings.embedding_model, settings.embedding_min_score)
    kb = KnowledgeStore(
        QdrantClient(location=":memory:"),
        embedder,
        retrieval_mode=mode,
        lexical_weight=settings.hybrid_lexical_weight,
    )
    kb.ingest({p.relative_to(KB).as_posix(): p.read_text(encoding="utf-8") for p in KB.rglob("*.md")})
    return kb


@pytest.fixture(scope="module")
def store() -> KnowledgeStore:
    return make_store("hybrid")


@pytest.mark.parametrize(("question", "expected"), IDENTIFIER_QUESTIONS + SHORT_QUESTIONS)
def test_right_rule_is_first_and_above_threshold(store: KnowledgeStore, question: str, expected: str) -> None:
    hits = store.search(question, k=3)  # default threshold = the model's min_score
    assert hits and hits[0].source == expected, [(h.source, round(h.score, 2)) for h in hits]


@pytest.mark.parametrize("question", OFF_TOPIC)
def test_off_topic_question_is_not_grounded(store: KnowledgeStore, question: str) -> None:
    hits = store.search(question, k=3)
    assert hits == [], [(h.source, round(h.score, 2)) for h in hits]

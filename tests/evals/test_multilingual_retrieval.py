"""Calibration guard for the production embedder on a non-English (Polish) knowledge base.

Runs only with the real model (VERDICT_EVAL_EMBEDDING=fastembed, the "production embedder" CI job): the
hashing embedder has no cross-lingual or paraphrase understanding, so these thresholds mean nothing for it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from qdrant_client import QdrantClient

from app.core.config import Settings
from app.rag import KnowledgeStore, make_embedder
from tests.evals import harness

KB = Path(__file__).parent / "multilingual"

ON_TOPIC = [  # (question, rule that answers it)
    ("Czy mogę użyć float do sumowania kwot faktur?", "rules/money.md"),
    ("Jak liczyć pieniądze, żeby nie tracić groszy na zaokrągleniach?", "rules/money.md"),
    ("Czy można zmienić nazwę tabeli w migracji?", "rules/migrations.md"),
    ("Czy wolno zapisać e-mail klienta w logu błędu?", "rules/logging.md"),
    ("Ile razy ponawiać żądanie do bramki płatności po przekroczeniu czasu?", "rules/retries.md"),
    ("Czy test jednostkowy może wołać prawdziwe API?", "rules/tests.md"),
    ("W jakiej strefie czasowej zapisywać datę utworzenia zamówienia?", "rules/time.md"),
    ("Can I store money amounts as floats?", "rules/money.md"),  # cross-lingual
]
OFF_TOPIC = [
    "Jaki framework CSS wybrać do strony marketingowej?",
    "Jaki kolor powinno mieć logo firmy?",
    "Gdzie zorganizować wyjazd integracyjny zespołu?",
]

pytestmark = pytest.mark.skipif(
    harness.eval_embedding() != "fastembed", reason="calibration guard for the real embedding model only"
)


@pytest.fixture(scope="module")
def store() -> KnowledgeStore:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    embedder = make_embedder("fastembed", settings.embedding_model, settings.embedding_min_score)
    kb = KnowledgeStore(QdrantClient(location=":memory:"), embedder)
    kb.ingest({p.relative_to(KB).as_posix(): p.read_text(encoding="utf-8") for p in KB.rglob("*.md")})
    return kb


@pytest.mark.parametrize(("question", "expected"), ON_TOPIC)
def test_rule_is_retrieved_above_threshold(store: KnowledgeStore, question: str, expected: str) -> None:
    hits = store.search(question, k=3)  # default threshold = the model's min_score
    assert expected in [h.source for h in hits], [(h.source, round(h.score, 2)) for h in hits]


@pytest.mark.parametrize("question", OFF_TOPIC)
def test_off_topic_question_is_not_grounded(store: KnowledgeStore, question: str) -> None:
    hits = store.search(question, k=3)
    assert hits == [], [(h.source, round(h.score, 2)) for h in hits]

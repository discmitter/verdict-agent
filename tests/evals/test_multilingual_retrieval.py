"""Calibration guard for the production embedder: Polish knowledge base, Polish questions on English rules.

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
SEED_KB = harness.KNOWLEDGE_DIR  # the English seed knowledge base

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

# Polish questions, English rules (the seed knowledge base). Scores measured on the INT8 model: 0.46-0.66.
PL_ON_EN = [
    (
        "Czy możemy dodać bibliotekę tenacity, żeby ponawiać żądania HTTP z wykładniczym opóźnieniem?",
        {"ADR-001-tech-stack.md"},
    ),
    (
        "Czy możemy użyć biblioteki requests do wywołań HTTP w kodzie asynchronicznym?",
        {"ADR-001-tech-stack.md"},
    ),
    (
        "Czy wolno usunąć kolumnę z tabeli w tej samej migracji, w której usuwamy kod?",
        {"ADR-004-database-migrations.md"},
    ),
    ("Czy można zmienić nazwę pola customer_id w odpowiedzi /api/v1/orders?", {"ADR-003-api-versioning.md"}),
    (
        "Czy dane osobowe klienta mogą trafić do logów?",
        {"CODING-STANDARDS.md", "ADR-002-security-and-pii.md"},
    ),
    (
        "Pula połączeń do bazy danych jest wyczerpana i API zwraca błędy 500. Co robić?",
        {"RUNBOOK-db-connection-pool.md"},
    ),
    (
        "Zużycie pamięci przez proces rośnie przez cały dzień aż do restartu. Jak to zdiagnozować?",
        {"RUNBOOK-memory-leak.md"},
    ),
    ("Bramka płatności zwraca błąd 502. Jaka jest procedura?", {"RUNBOOK-payment-gateway-502.md"}),
]
# A bare pair of library names carries too little meaning for this model in any language (0.34-0.36 against
# the 0.40 threshold): the question gets no grounding and the verdict escalates. strict: a model that fixes it
# turns this red, so the limitation is re-measured instead of silently outdated.
SHORT_QUESTIONS = [
    pytest.param("requests czy httpx?", id="pl"),
    pytest.param("Should we use requests instead of httpx?", id="en"),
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


@pytest.fixture(scope="module")
def seed_store() -> KnowledgeStore:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    embedder = make_embedder("fastembed", settings.embedding_model, settings.embedding_min_score)
    kb = KnowledgeStore(QdrantClient(location=":memory:"), embedder)
    kb.ingest_directory(SEED_KB)
    return kb


@pytest.mark.parametrize(("question", "expected"), PL_ON_EN)
def test_polish_question_finds_english_rule(
    seed_store: KnowledgeStore, question: str, expected: set[str]
) -> None:
    hits = seed_store.search(question, k=3)
    found = {h.source.split("/")[-1] for h in hits}
    assert found & expected, [(h.source, round(h.score, 2)) for h in hits]


@pytest.mark.parametrize("question", OFF_TOPIC)
def test_polish_off_topic_question_is_not_grounded_in_english_rules(
    seed_store: KnowledgeStore, question: str
) -> None:
    hits = seed_store.search(question, k=3)
    assert hits == [], [(h.source, round(h.score, 2)) for h in hits]


@pytest.mark.xfail(strict=True, reason="bare library names score below the threshold in any language")
@pytest.mark.parametrize("question", SHORT_QUESTIONS)
def test_bare_library_names_are_grounded(seed_store: KnowledgeStore, question: str) -> None:
    assert "ADR-001-tech-stack.md" in {h.source for h in seed_store.search(question, k=3)}

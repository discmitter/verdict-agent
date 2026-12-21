"""Hybrid retrieval (ADR-A25): identifier-aware terms, cosine + lexical scoring, and the layout migration."""

from __future__ import annotations

import pytest
from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from app.rag import HashingEmbedder, KnowledgeStore
from app.rag.lexical import (
    IDENTIFIER_WEIGHT,
    boosted,
    coverage,
    document_terms,
    fold,
    is_identifier,
    query_terms,
    sparse_document,
    split_identifier,
)

RETRY_RULE = (
    "# Outbound retries\n\nEvery client wraps calls in the shared RetryBudget policy. "
    "RetryBudget.max_attempts is 3 and never zero.\n"
)
OTHER_RULE = "# Timestamps\n\nStore every timestamp in UTC with an explicit offset.\n"


# ---------------------------------------------------------------- terms


@pytest.mark.parametrize(
    ("token", "parts"),
    [
        ("MaxPoolSize", ["Max", "Pool", "Size"]),
        ("max_pool_size", ["max", "pool", "size"]),
        ("HTTPClient", ["HTTP", "Client"]),
        ("retryBudget2", ["retry", "Budget", "2"]),
        ("plain", ["plain"]),
    ],
)
def test_identifiers_split_into_their_words(token: str, parts: list[str]) -> None:
    assert split_identifier(token) == parts


@pytest.mark.parametrize(
    ("token", "expected"),
    [("RetryBudget", True), ("max_pool_size", True), ("http2", True), ("Retry", False), ("retry", False)],
)
def test_code_names_are_told_apart_from_words(token: str, expected: bool) -> None:
    assert is_identifier(token) is expected


def test_a_query_keeps_the_whole_identifier_and_its_parts() -> None:
    terms = query_terms("Czy RetryBudget może być zero?")
    assert terms["id:retrybudget"] == IDENTIFIER_WEIGHT
    assert {"retry", "budget", "zero"} <= set(terms)
    assert not {"czy", "może", "moze", "być", "byc"} & set(terms)  # stopwords carry no topic


def test_words_match_across_diacritics_and_inflection() -> None:
    assert fold("zmergować") == "zmergowac"
    assert set(query_terms("zmergowania")) == set(query_terms("zmergować"))  # same 6-letter prefix
    assert set(query_terms("drawdowns")) == set(query_terms("drawdown"))


def test_coverage_is_the_share_of_query_weight_found() -> None:
    terms = query_terms("RetryBudget zero")
    assert coverage(terms, RETRY_RULE) == 1.0
    assert coverage(terms, OTHER_RULE) == 0.0
    assert 0 < coverage(query_terms("retry timestamps"), OTHER_RULE) < 1  # "timest" present, "retry" not


def test_sparse_document_vector_has_one_dimension_per_term() -> None:
    indices, values = sparse_document(RETRY_RULE)
    assert len(indices) == len(set(indices)) == len(document_terms(RETRY_RULE))
    assert all(v > 0 for v in values)


def test_boost_stays_on_the_cosine_scale() -> None:
    assert boosted(0.31, 1.0, 0.15) == pytest.approx(0.46)
    assert boosted(0.95, 1.0, 0.15) == 1.0
    assert boosted(0.31, 0.0, 0.15) == 0.31


# ---------------------------------------------------------------- store


def _store(mode: str = "hybrid", client: QdrantClient | None = None) -> KnowledgeStore:
    store = KnowledgeStore(
        client or QdrantClient(location=":memory:"),
        HashingEmbedder(),
        retrieval_mode=mode,
        lexical_weight=0.15,
    )
    store.ingest({"rules/retry.md": RETRY_RULE, "rules/time.md": OTHER_RULE})
    return store


def test_lexical_evidence_lifts_a_rule_over_the_threshold_only_in_hybrid_mode() -> None:
    dense, hybrid = _store("dense"), _store("hybrid")
    cosine = dense.search("RetryBudget", k=1, min_score=0.0)[0]
    assert cosine.source == "rules/retry.md"
    threshold = cosine.score + 0.05  # the dense score alone misses it
    assert dense.search("RetryBudget", k=1, min_score=threshold) == []
    lifted = hybrid.search("RetryBudget", k=1, min_score=threshold)
    assert [h.source for h in lifted] == ["rules/retry.md"]
    assert lifted[0].score == pytest.approx(min(1.0, cosine.score + 0.15), abs=1e-3)


def test_a_question_without_shared_terms_scores_as_in_dense_mode() -> None:
    question = "Which colour should the logo have?"
    dense = _store("dense").search(question, k=2, min_score=0.0)
    hybrid = _store("hybrid").search(question, k=2, min_score=0.0)
    assert [(h.source, h.score) for h in hybrid] == [(h.source, h.score) for h in dense]


def test_scopes_and_exclusions_apply_to_the_lexical_side_too() -> None:
    store = _store()
    excluded = store.search("RetryBudget", k=3, min_score=0.0, exclude=["rules/retry.md"])
    assert "rules/retry.md" not in {h.source for h in excluded}
    assert store.search("RetryBudget", k=3, min_score=0.0, scopes=["elsewhere"]) == []


def test_an_index_in_the_old_layout_is_copied_with_sparse_vectors() -> None:
    client = QdrantClient(location=":memory:")
    embedder = HashingEmbedder()
    legacy = f"knowledge_{embedder.name}_{embedder.dim}"
    client.create_collection(
        legacy, vectors_config=qm.VectorParams(size=embedder.dim, distance=qm.Distance.COSINE)
    )
    payload = {
        "source": "uploads/retry.md",
        "heading": "Retries",
        "text": RETRY_RULE,
        "index": 0,
        "origin": "upload",
    }
    vector = embedder.embed_documents([RETRY_RULE])[0]
    client.upsert(legacy, points=[qm.PointStruct(id=7, vector=vector, payload=payload)])

    store = KnowledgeStore(client, embedder)  # creates the v2 collection and copies the old one into it

    assert store.collection == f"{legacy}_v2"
    assert client.count(legacy).count == 1  # the old index is left untouched for a rollback
    hits = store.search("RetryBudget", k=1, min_score=0.0)
    assert [h.source for h in hits] == ["uploads/retry.md"]  # an upload survives the layout change
    copied = client.retrieve(store.collection, ids=[7], with_vectors=True)[0]
    assert isinstance(copied.vector, dict) and {"dense", "sparse"} <= set(copied.vector)

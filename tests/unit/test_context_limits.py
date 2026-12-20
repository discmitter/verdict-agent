"""Configurable context, retrieval and snippet limits; truncation is reported; short rules arrive whole."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from pydantic import ValidationError
from qdrant_client import QdrantClient

from app.core.config import Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import DecisionRequest, VerdictDraft
from app.graph import prompts
from app.graph.service import GraphVerdictEngine, build_engine
from app.graph.tools import KnowledgeToolKit
from app.rag import HashingEmbedder, KnowledgeStore
from app.schemas import Citation, Decision, Mode, RiskLevel, Usage, WorkItemContext

SettingsFactory = Callable[..., Settings]

# A short rule: rule, rationale and how to apply under three headings, ~700 characters in all.
SHORT_RULE = """# Retry policy

## Rule
Outbound HTTP clients retry with the tenacity library and exponential backoff, at most 3 attempts.

## Rationale
Hand-rolled retry loops have repeatedly caused retry storms during partial outages of the billing provider,
because they had no jitter and no cap on attempts. A shared library keeps the behaviour reviewable.

## How to apply
Wrap only idempotent calls. Add jitter, cap the total wait at 30 seconds and log every final failure with the
request id so that an on-call engineer can follow it.
"""
FILLER = "Unrelated operational detail about the queue consumer and its dashboards. " * 12


def _long_rule(section_body: str) -> str:
    """A document far over the section limit, so only the matched section can be cited whole."""
    return (
        "# Queue standard\n\n## Consumers\n"
        + FILLER
        + "\n\n## Retries in consumers\n"
        + section_body
        + "\n\n## Dashboards\n"
        + FILLER
        + "\n\n## Alerts\n"
        + FILLER
    )


def _store(**limits: Any) -> KnowledgeStore:
    return KnowledgeStore(QdrantClient(location=":memory:"), HashingEmbedder(), **limits)


TENACITY = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="Should we add the `tenacity` library to retry the billing client with exponential backoff?",
    options=["Add tenacity with exponential backoff", "Hand-roll a while-loop retry"],
)


class _RecordingModel(HeuristicDecisionModel):
    """Escalates; records the decide prompt it was given."""

    def __init__(self) -> None:
        super().__init__()
        self.prompt = ""

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        self.prompt = req.decide_prompt
        draft = VerdictDraft(
            decision=Decision.ESCALATED, confidence=0.5, risk_level=RiskLevel.MEDIUM, reasoning="Recorded."
        )
        return draft, Usage()


# ---------------------------------------------------------------- settings


def test_defaults_keep_the_previous_limits(settings_factory: SettingsFactory) -> None:
    s = settings_factory()
    assert (s.prompt_context_chars, s.retrieval_k, s.retrieval_query_chars, s.snippet_chars) == (
        20_000,
        4,
        1_500,
        600,
    )
    assert s.section_chars == 2_000


@pytest.mark.parametrize(
    "override",
    [
        {"prompt_context_chars": 60_001},  # more than a request may carry
        {"prompt_context_chars": 10},
        {"retrieval_k": 0},
        {"snippet_chars": 50_000},
        {"section_chars": -1},
    ],
)
def test_limits_are_bounded(settings_factory: SettingsFactory, override: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        settings_factory(**override)


# ---------------------------------------------------------------- prompt context


def test_prompt_shows_the_configured_prefix_and_says_it_was_cut() -> None:
    text = prompts.render_untrusted(
        Mode.PR_DECISION, "t", "q", "a" * 1_000 + "TAIL", [], max_context_chars=1_000
    )
    assert "a" * 1_000 in text and "TAIL" not in text
    assert "(context truncated: the first 1000 of 1004 characters are shown)" in text
    assert "truncated" not in prompts.render_untrusted(Mode.PR_DECISION, "t", "q", "short", [])


async def test_verdict_reports_a_truncated_context(settings_factory: SettingsFactory) -> None:
    model = _RecordingModel()
    engine = build_engine(settings_factory(prompt_context_chars=1_000), model=model)
    context = "+ retry the billing call\n" * 100  # 2,500 characters
    verdict = await engine.evaluate(TENACITY.model_copy(update={"context": context}))
    assert verdict.context_truncated_at == 1_000
    assert "first 1000 of 2500 characters" in model.prompt
    redact = next(s for s in verdict.trace if s.node == "redact_input")
    assert "context truncated for the prompt: first 1000 of 2500 chars" in redact.detail
    assert "Only the first 1,000 characters of the context were reviewed" in verdict.pr_comment_markdown


async def test_a_context_within_the_limit_is_not_flagged(engine: GraphVerdictEngine) -> None:
    verdict = await engine.evaluate(TENACITY.model_copy(update={"context": "+ import tenacity\n"}))
    assert verdict.context_truncated_at is None
    assert "were reviewed" not in verdict.pr_comment_markdown


# ---------------------------------------------------------------- retrieval


async def test_retrieval_uses_the_configured_k_and_query_length(settings_factory: SettingsFactory) -> None:
    engine = build_engine(settings_factory(retrieval_k=2, retrieval_query_chars=200))
    calls: list[tuple[str, int, str | None]] = []
    search = engine.store.search

    def spy(query: str, k: int = 5, **kwargs: Any) -> Any:
        calls.append((query, k, kwargs.get("layer")))
        return search(query, k, **kwargs)

    engine.store.search = spy  # type: ignore[method-assign]
    await engine.evaluate(TENACITY.model_copy(update={"context": "x" * 5_000}))
    rule_calls = [(q, k) for q, k, layer in calls if layer == "rule"]
    assert rule_calls and all(k == 2 for _, k in rule_calls)
    assert "x" * 200 in [q for q, _ in rule_calls]  # the context query is cut at RETRIEVAL_QUERY_CHARS
    assert not any("x" * 201 in q for q, _ in rule_calls)


def test_search_tool_returns_at_most_k_passages() -> None:
    store = _store()
    store.ingest(
        {f"ADR-00{i}-retries.md": f"# Retries {i}\n\nRetry with tenacity, variant {i}." for i in range(6)}
    )
    hits = KnowledgeToolKit(store, k=2).run("search_knowledge_base", {"query": "retry with tenacity"})
    assert hits.data["hits"] == 2


# ---------------------------------------------------------------- snippets and whole rules


def test_snippet_chars_bounds_a_chunk_when_sections_are_off() -> None:
    store = _store(snippet_chars=120, section_chars=0)
    store.ingest({"STANDARD-retries.md": SHORT_RULE})
    hits = store.search("tenacity exponential backoff retry", k=4, min_score=0.0)
    assert hits and all(len(c.snippet) <= 120 for c in hits)


def test_a_short_rule_document_is_cited_whole_and_once() -> None:
    store = _store(snippet_chars=120, section_chars=2_000)
    store.ingest({"STANDARD-retries.md": SHORT_RULE})
    hits = store.search("tenacity exponential backoff retry jitter", k=4, min_score=0.0)
    assert [c.source for c in hits] == ["STANDARD-retries.md"]  # three sections, one citation
    snippet = hits[0].snippet
    assert "at most 3 attempts" in snippet and "retry storms" in snippet and "request id" in snippet
    assert "## How to apply" in snippet


def _retries_hit(store: KnowledgeStore) -> Citation:
    hits = store.search("consumers retry tenacity backoff", k=4, min_score=0.0)
    return next(c for c in hits if c.heading.endswith("Retries in consumers"))


def test_a_long_document_contributes_its_whole_matched_section() -> None:
    section = ("Consumers retry with tenacity and exponential backoff. " * 20).strip()  # ~1,100 chars
    store = _store(snippet_chars=200, section_chars=1_500)
    store.ingest({"STANDARD-queue.md": _long_rule(section)})
    hit = _retries_hit(store)  # the section was stored as two chunks
    assert hit.snippet.split() == section.split()  # whole; chunk joins only add whitespace
    assert FILLER.split()[0] not in hit.snippet  # the rest of the document stays out


def test_a_section_over_the_limit_falls_back_to_one_chunk() -> None:
    section = ("Consumers retry with tenacity and exponential backoff. " * 60).strip()  # ~3,300 chars
    store = _store(snippet_chars=200, section_chars=1_500)
    store.ingest({"STANDARD-queue.md": _long_rule(section)})
    assert len(_retries_hit(store).snippet) == 200


def test_background_keeps_one_chunk() -> None:
    store = _store(snippet_chars=120, section_chars=2_000)
    store.ingest({"STANDARD-retries.md": "---\nauthority: context\n---\n" + SHORT_RULE})
    hits = store.search("tenacity exponential backoff retry", k=4, min_score=0.0, layer="context")
    assert hits and all(len(c.snippet) <= 120 for c in hits)

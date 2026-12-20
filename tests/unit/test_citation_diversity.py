"""MAX_CITATIONS_PER_SOURCE: one long document cannot fill every citation slot."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from app.core.config import Settings
from app.graph.nodes import merge_citations
from app.graph.service import build_engine
from app.schemas import Citation, Decision, WorkItemContext


def _cite(source: str, heading: str, score: float) -> Citation:
    return Citation(source=source, heading=heading, score=score)


LONG = [_cite("issues/long.md", f"Part {i}", 0.9 - i * 0.01) for i in range(6)]
OTHER = [_cite("ADR-7-retries.md", "Decision", 0.7), _cite("runbooks/billing.md", "Retries", 0.6)]


def test_one_document_takes_at_most_its_share_of_the_slots() -> None:
    merged = merge_citations(LONG, OTHER, per_source=2)
    assert [c.source for c in merged] == [
        "issues/long.md",
        "issues/long.md",
        "ADR-7-retries.md",
        "runbooks/billing.md",
    ]
    assert [c.heading for c in merged[:2]] == ["Part 0", "Part 1"]  # its best chunks, still by score


def test_a_single_relevant_document_still_gets_its_share() -> None:
    assert [c.heading for c in merge_citations(LONG, per_source=2)] == ["Part 0", "Part 1"]


def test_without_a_cap_the_best_scores_win_as_before() -> None:
    assert merge_citations(LONG, OTHER) == LONG  # limit 6: all slots go to the long document


def test_cap_and_limit_apply_together() -> None:
    many = [_cite(f"doc-{i}.md", "H", 0.5) for i in range(10)]
    assert len(merge_citations(LONG, many, limit=6, per_source=1)) == 6


def test_setting_is_bounded(settings_factory: Callable[..., Settings]) -> None:
    assert settings_factory().max_citations_per_source == 2
    for bad in (0, 7):
        with pytest.raises(ValueError):
            settings_factory(max_citations_per_source=bad)


# A long issue whose eight sections all match better than the one ADR that also applies.
LONG_DOC = "# Billing retries\n\n" + "\n\n".join(
    f"## Retry note {i}\n\nRetry the billing client with exponential backoff on 503 errors, attempt {i}."
    for i in range(8)
)
ADR_DOC = "# Retries\n\nUse exponential backoff for the billing client. Never retry forever."
QUESTION = WorkItemContext(
    title="Retry the billing client",
    question="Should we retry the billing client with exponential backoff on 503 errors?",
)


def _engine(settings_factory: Callable[..., Settings], docs: dict[str, str], **overrides: object) -> Any:
    # section_chars=0 isolates the cap: LONG_DOC is under SECTION_CHARS, so by default it is cited whole, once
    # (ADR-A21), which caps it on its own; see the last test.
    overrides = {"section_chars": 0, **overrides}
    engine = build_engine(settings_factory(seed_on_startup=False, **overrides))
    engine.ingest_markdown(docs)
    return engine


def _retrieved(engine: Any) -> list[str]:
    return [c.source for c in engine.store.search(QUESTION.question, k=4, layer="rule", per_source=2)]


def test_search_looks_past_a_document_that_fills_the_page(settings_factory: Callable[..., Settings]) -> None:
    engine = _engine(settings_factory, {"issues/long.md": LONG_DOC, "ADR-7-retries.md": ADR_DOC})
    uncapped = [c.source for c in engine.store.search(QUESTION.question, k=4, layer="rule")]
    assert set(uncapped) == {"issues/long.md"}  # without the cap the ADR never makes the top 4
    assert _retrieved(engine) == ["issues/long.md", "issues/long.md", "ADR-7-retries.md"]


async def test_verdict_grounds_on_more_than_the_dominant_document(
    settings_factory: Callable[..., Settings],
) -> None:
    docs = {"issues/long.md": LONG_DOC, "ADR-7-retries.md": ADR_DOC}
    capped = await _engine(settings_factory, docs).evaluate(QUESTION)
    uncapped = await _engine(settings_factory, docs, max_citations_per_source=6).evaluate(QUESTION)
    assert {c.source for c in uncapped.citations} == {"issues/long.md"}  # four slots, one document
    assert [c.source for c in capped.citations] == ["issues/long.md", "issues/long.md", "ADR-7-retries.md"]


async def test_one_relevant_document_still_grounds_the_verdict(
    settings_factory: Callable[..., Settings],
) -> None:
    v = await _engine(settings_factory, {"issues/long.md": LONG_DOC}).evaluate(QUESTION)
    assert [c.source for c in v.citations] == ["issues/long.md", "issues/long.md"]
    assert v.decision == Decision.APPROVED  # the cap never costs the grounding


async def test_a_short_dominant_document_is_cited_whole_once_next_to_the_adr(
    settings_factory: Callable[..., Settings],
) -> None:
    docs = {"issues/long.md": LONG_DOC, "ADR-7-retries.md": ADR_DOC}
    v = await _engine(settings_factory, docs, section_chars=2_000).evaluate(QUESTION)
    assert [c.source for c in v.citations] == ["issues/long.md", "ADR-7-retries.md"]
    assert "Retry note 7" in v.citations[0].snippet  # every section of it, in one citation
    assert v.decision == Decision.APPROVED

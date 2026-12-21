"""Grounding comes from what the question matched: a rule found only through the shared context is related
material, never the basis of an APPROVED/REJECTED (ADR-A24)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from app.core.config import Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import DecisionRequest, VerdictDraft
from app.graph.nodes import merge_citations
from app.graph.service import GraphVerdictEngine, build_engine
from app.schemas import Citation, Decision, QueryKind, RiskLevel, Usage, WorkItemContext

PAGINATION_RULE = """# Pagination

List endpoints paginate with opaque cursor tokens. Page numbers are not used: cursor tokens stay stable
while rows are inserted, so clients never skip or repeat orders in the list.
"""
FLAGS_RULE = """# Legacy feature flags

Legacy feature flags are removed within 30 days after the rollout reaches 100 percent. The flag removal
lands in its own pull request, with the flag cleanup checklist from the rollout ticket.
"""
# One pull request description shared by several questions, as a runner asks them in one consultation.
SHARED_CONTEXT = (
    "Pull request 88: remove the legacy feature flags for checkout. The rollout reached 100 percent, so "
    "the legacy feature flags and their flag cleanup checklist are done in this pull request."
)
ON_TOPIC = WorkItemContext(
    title="Cursor tokens for the orders list endpoint",
    question="Should the orders list endpoint paginate with cursor tokens instead of page numbers?",
    context=SHARED_CONTEXT,
)
OFF_TOPIC = WorkItemContext(
    title="Duplicate webhook events",
    question="Should we discard duplicate webhook events before storing them?",
    context=SHARED_CONTEXT,
)


@pytest.fixture
def engine(settings_factory: Callable[..., Settings]) -> GraphVerdictEngine:
    engine = build_engine(settings_factory(seed_on_startup=False))
    engine.ingest_markdown({"rules/pagination.md": PAGINATION_RULE, "rules/feature-flags.md": FLAGS_RULE})
    return engine


async def test_a_rule_reached_only_through_the_shared_context_cannot_ground_a_verdict(
    engine: GraphVerdictEngine,
) -> None:
    verdict = await engine.evaluate(OFF_TOPIC)
    assert verdict.decision == Decision.ESCALATED
    assert verdict.escalation_reason is not None
    assert "only through the context" in verdict.escalation_reason
    assert "rules/feature-flags.md" in verdict.escalation_reason


async def test_the_rule_the_question_matched_ranks_first_and_grounds(engine: GraphVerdictEngine) -> None:
    verdict = await engine.evaluate(ON_TOPIC)
    assert verdict.decision == Decision.APPROVED
    assert verdict.citations[0].source == "rules/pagination.md"
    assert "question" in verdict.citations[0].matched_by


async def test_provenance_is_reported_per_citation(engine: GraphVerdictEngine) -> None:
    verdict = await engine.evaluate(OFF_TOPIC)
    flags = [c for c in verdict.citations if c.source == "rules/feature-flags.md"]
    assert flags and flags[0].matched_by == ["context"]
    retrieve = next(s for s in verdict.trace if s.node == "retrieve_context")
    assert "0 for the question" in retrieve.detail


# ---------------------------------------------------------------- every provider path


class _ApprovingModel(HeuristicDecisionModel):
    """A confident model that approves and cites what it is told; `tools=False` acts like a CLI engine."""

    def __init__(self, cited: list[str], *, tools: bool = True) -> None:
        super().__init__()
        self.cited = cited
        self.supports_tools = tools  # type: ignore[misc]
        self.prompt = ""

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        self.prompt = req.decide_prompt
        draft = VerdictDraft(
            decision=Decision.APPROVED,
            confidence=0.92,
            risk_level=RiskLevel.LOW,
            reasoning="Grounded.",
            cited_sources=self.cited,
        )
        return draft, Usage()


def _engine(settings_factory: Callable[..., Settings], model: HeuristicDecisionModel) -> GraphVerdictEngine:
    engine = build_engine(settings_factory(seed_on_startup=False), model=model)
    engine.ingest_markdown({"rules/pagination.md": PAGINATION_RULE, "rules/feature-flags.md": FLAGS_RULE})
    return engine


@pytest.mark.parametrize("tools", [True, False], ids=["api-model", "upfront-cli"])
async def test_a_model_approving_on_a_context_only_rule_is_escalated(
    settings_factory: Callable[..., Settings], tools: bool
) -> None:
    model = _ApprovingModel(["feature-flags.md"], tools=tools)
    verdict = await _engine(settings_factory, model).evaluate(OFF_TOPIC)
    assert verdict.decision == Decision.ESCALATED
    assert "only through the context" in (verdict.escalation_reason or "")
    assert "matched the context, not the question" in model.prompt  # the model is told, too


async def test_citing_only_the_context_rule_when_the_question_has_its_own_is_escalated(
    settings_factory: Callable[..., Settings],
) -> None:
    model = _ApprovingModel(["feature-flags.md"])
    verdict = await _engine(settings_factory, model).evaluate(ON_TOPIC)
    assert verdict.decision == Decision.ESCALATED
    assert "cited only rules matched through the context (rules/feature-flags.md)" in (
        verdict.escalation_reason or ""
    )


async def test_citing_the_rule_the_question_matched_approves(
    settings_factory: Callable[..., Settings],
) -> None:
    model = _ApprovingModel(["pagination.md", "feature-flags.md"])
    verdict = await _engine(settings_factory, model).evaluate(ON_TOPIC)
    assert verdict.decision == Decision.APPROVED
    assert [c.source for c in verdict.citations][:1] == ["rules/pagination.md"]


# ---------------------------------------------------------------- merging


def _cite(source: str, score: float, *kinds: QueryKind) -> Citation:
    return Citation(source=source, heading="H", snippet=f"{source} text", score=score, matched_by=list(kinds))


def test_merge_ranks_what_the_question_matched_before_higher_context_scores() -> None:
    merged = merge_citations([_cite("flags.md", 0.85, "context")], [_cite("pagination.md", 0.41, "question")])
    assert [c.source for c in merged] == ["pagination.md", "flags.md"]


def test_merge_unions_provenance_and_keeps_the_question_score() -> None:
    merged = merge_citations([_cite("a.md", 0.85, "context")], [_cite("a.md", 0.52, "question")])
    assert len(merged) == 1
    assert merged[0].matched_by == ["question", "context"]
    assert merged[0].score == 0.52  # how well it answers the question, not the long context query


def test_citations_without_provenance_count_as_before() -> None:
    assert Citation(source="ADR-1.md").answers_question()  # built outside retrieval or stored earlier
    assert not Citation(source="ADR-1.md", matched_by=["context", "path"]).answers_question()
    assert Citation(source="ADR-1.md", matched_by=["context", "tool"]).answers_question()

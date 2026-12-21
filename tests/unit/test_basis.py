"""`basis` (direct | analogy | none): a signal for the caller that never changes the decision or the gate."""

from __future__ import annotations

from typing import Any

import pytest

from app.cli.main import _summary
from app.core.config import Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import DecisionRequest, VerdictDraft
from app.graph import prompts
from app.graph.service import build_engine
from app.mcp.server import summarize
from app.schemas import Decision, Usage, VerdictResult, WorkItemContext, parse_basis
from app.ui.render import render_badge, stats_rows

TENACITY = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="The billing client hits intermittent 503s. Should we add the `tenacity` library to retry "
    "with exponential backoff?",
    options=["Add tenacity with exponential backoff", "Hand-roll a while-loop retry"],
)
BREAKING = WorkItemContext(
    title="Rename customer_id to client_id in /api/v1/orders",
    question="Should we rename field customer_id to client_id in the /api/v1/orders response?",
    options=["Rename the field in v1 now", "Add client_id and introduce /api/v2 with a deprecation"],
)


class _Reporting(HeuristicDecisionModel):
    """The heuristic's draft with `basis` replaced by what a model might return."""

    def __init__(self, basis: Any) -> None:
        super().__init__()
        self.basis = basis

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        draft, usage = await super().decide(req)
        data = draft.model_dump()
        data["basis"] = self.basis
        return VerdictDraft.model_validate(data), usage  # through validation, like a real model's JSON


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("direct", "direct"),
        ("Analogy", "analogy"),
        (" none ", "none"),
        ("partly", None),
        (None, None),
        (3, None),
    ],
)
def test_basis_is_parsed_leniently(raw: Any, parsed: str | None) -> None:
    assert parse_basis(raw) == parsed
    assert VerdictDraft.model_validate({**_draft_fields(), "basis": raw}).basis == parsed


def _draft_fields() -> dict[str, Any]:
    return {"decision": "APPROVED", "confidence": 0.9, "risk_level": "LOW", "reasoning": "r"}


def test_prompt_and_schema_ask_for_basis_as_information_only() -> None:
    props = VerdictDraft.model_json_schema()["properties"]
    assert "basis" in props
    assert "do not change the decision or the confidence" in prompts.SYSTEM_PROMPT


async def _pair(settings: Settings, ctx: WorkItemContext, basis: Any) -> tuple[VerdictResult, VerdictResult]:
    baseline = await build_engine(settings).evaluate(ctx)
    reported = await build_engine(settings, model=_Reporting(basis)).evaluate(ctx)
    return baseline, reported


@pytest.mark.parametrize("basis", ["direct", "analogy", "none", "bogus"])
@pytest.mark.parametrize("ctx", [TENACITY, BREAKING], ids=["approved", "escalated"])
async def test_basis_never_changes_decision_confidence_or_gate(
    offline_settings: Settings, ctx: WorkItemContext, basis: str
) -> None:
    baseline, reported = await _pair(offline_settings, ctx, basis)
    assert reported.decision == baseline.decision
    assert reported.confidence == baseline.confidence
    assert reported.escalation_reason == baseline.escalation_reason
    assert reported.chosen_option_index == baseline.chosen_option_index
    assert reported.basis == parse_basis(basis)


async def test_heuristic_reports_direct_when_a_rule_grounds_it(offline_settings: Settings) -> None:
    v = await build_engine(offline_settings).evaluate(TENACITY)
    assert v.decision == Decision.APPROVED and v.basis == "direct"


async def test_basis_is_shown_wherever_the_verdict_is(offline_settings: Settings) -> None:
    v = await build_engine(offline_settings, model=_Reporting("analogy")).evaluate(TENACITY)
    assert "**Basis:** by analogy to a rule" in v.pr_comment_markdown
    assert "Basis:</strong> by analogy to a rule" in render_badge(v)
    assert "basis: analogy" in _summary(v)
    assert summarize(v).basis == "analogy"
    assert "analogy" in stats_rows([v])[0]
    escalated = await build_engine(offline_settings, model=_Reporting("direct")).evaluate(BREAKING)
    assert escalated.decision == Decision.ESCALATED and "**Basis:** a rule applies directly" in (
        escalated.pr_comment_markdown
    )


def test_stored_verdicts_without_basis_read_back_as_null() -> None:
    old = VerdictResult(
        mode="pr_decision", title="t", decision="APPROVED", confidence=0.9, risk_level="LOW", reasoning="r"
    )
    assert VerdictResult.model_validate_json(old.model_dump_json(exclude={"basis"})).basis is None

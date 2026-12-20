"""chosen_option_index: a validated 0-based index, and chosen_option as the exact option text."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import DecisionRequest, VerdictDraft
from app.core.options import match_option, resolve_choice
from app.graph import prompts
from app.graph.service import build_engine
from app.mcp.server import summarize
from app.schemas import Decision, Mode, RiskLevel, Usage, WorkItemContext

OPTIONS = ["Add tenacity with exponential backoff", "Hand-roll a while-loop retry"]
TENACITY = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="The billing client hits intermittent 503s. Should we add the `tenacity` library to retry "
    "with exponential backoff?",
    options=OPTIONS,
)


@pytest.mark.parametrize(
    "text",
    [
        "Hand-roll a while-loop retry",
        "2. Hand-roll a while-loop retry",
        "1) hand-roll a  while-loop retry.",
        "[1] Hand-roll a while-loop retry",
        "Option 2: Hand-roll a while-loop retry",
        "Option B - Hand-roll a while-loop retry",
        "(b) **Hand-roll a while-loop retry**",
    ],
)
def test_free_text_with_copied_numbering_matches_its_option(text: str) -> None:
    assert match_option(text, OPTIONS) == 1


def test_no_match_or_an_ambiguous_match_gives_none() -> None:
    assert match_option("Use a circuit breaker", OPTIONS) is None
    assert match_option("Retry", ["Retry", "1. Retry"]) is None  # two options read the same: do not guess
    assert match_option(None, OPTIONS) is None
    assert match_option("Add tenacity with exponential backoff", []) is None


def test_a_leading_article_is_not_mistaken_for_a_label() -> None:
    options = ["A new HTTP client", "Keep the old client"]
    assert match_option("A new HTTP client", options) == 0
    assert match_option("new HTTP client", options) is None


def test_a_valid_index_wins_and_yields_the_exact_option_text() -> None:
    assert resolve_choice(1, "Add tenacity (paraphrased)", OPTIONS) == (1, OPTIONS[1])
    assert resolve_choice(0, None, OPTIONS) == (0, OPTIONS[0])


@pytest.mark.parametrize("index", [2, 7, -1])
def test_an_out_of_range_index_is_dropped_then_the_text_is_matched(index: int) -> None:
    assert resolve_choice(index, None, OPTIONS) == (None, None)
    assert resolve_choice(index, "1. Add tenacity with exponential backoff", OPTIONS) == (0, OPTIONS[0])


def test_without_options_there_is_no_index_but_the_recommendation_stays() -> None:
    assert resolve_choice(0, "Restart the worker pool", []) == (None, "Restart the worker pool")


def test_prompt_numbers_options_like_the_index() -> None:
    text = prompts.render_untrusted(Mode.PR_DECISION, "t", "q", "", OPTIONS)
    assert f"[0] {OPTIONS[0]}\n[1] {OPTIONS[1]}" in text
    assert "chosen_option_index" in prompts.SYSTEM_PROMPT


def test_model_output_schema_carries_the_index() -> None:
    # The same schema is sent to the structured-output providers and to CLI engines (claude --json-schema).
    assert "chosen_option_index" in VerdictDraft.model_json_schema()["properties"]


class _Answering(HeuristicDecisionModel):
    """The heuristic's grounded draft, with the option fields replaced by what a model might return."""

    def __init__(self, **fields: Any) -> None:
        super().__init__()
        self.fields = fields

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        draft, usage = await super().decide(req)
        return draft.model_copy(update=self.fields), usage


async def test_heuristic_reports_the_index_of_its_choice(offline_settings: Settings) -> None:
    v = await build_engine(offline_settings).evaluate(TENACITY)
    assert v.decision == Decision.APPROVED
    assert (v.chosen_option_index, v.chosen_option) == (0, OPTIONS[0])
    assert summarize(v).chosen_option_index == 0  # MCP agents get it too


async def test_copied_numbering_without_an_index_is_resolved(offline_settings: Settings) -> None:
    model = _Answering(chosen_option="Option 2: Hand-roll a while-loop retry", chosen_option_index=None)
    v = await build_engine(offline_settings, model=model).evaluate(TENACITY)
    assert (v.chosen_option_index, v.chosen_option) == (1, OPTIONS[1])


async def test_out_of_range_index_from_the_model_becomes_null(offline_settings: Settings) -> None:
    model = _Answering(chosen_option="something else entirely", chosen_option_index=5)
    v = await build_engine(offline_settings, model=model).evaluate(TENACITY)
    assert v.chosen_option_index is None
    assert v.chosen_option == "something else entirely"


class _EscalatingWithIndex(HeuristicDecisionModel):
    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        draft = VerdictDraft(
            decision=Decision.ESCALATED,
            chosen_option_index=1,
            confidence=0.5,
            risk_level=RiskLevel.HIGH,
            reasoning="a human should pick",
        )
        return draft, Usage()


async def test_an_escalation_carries_the_recommended_index(offline_settings: Settings) -> None:
    v = await build_engine(offline_settings, model=_EscalatingWithIndex()).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert (v.chosen_option_index, v.chosen_option) == (1, OPTIONS[1])
    assert f"{OPTIONS[1]} **(recommended)**" in v.pr_comment_markdown

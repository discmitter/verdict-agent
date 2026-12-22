"""An API model whose decide reply does not parse is asked once more before it escalates (ADR-A31)."""

import asyncio

import pytest

from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import (
    MALFORMED_NOTE,
    DecisionRequest,
    LangChainDecisionModel,
    MalformedOutputError,
    VerdictDraft,
)
from app.schemas import Decision, Mode, RiskLevel


class _Message:
    def __init__(self, tokens_in: int, tokens_out: int) -> None:
        self.usage_metadata = {"input_tokens": tokens_in, "output_tokens": tokens_out}
        self.response_metadata = {"model_name": "m"}


def _draft() -> VerdictDraft:
    return VerdictDraft(
        decision=Decision.APPROVED,
        chosen_option_index=0,
        chosen_option="Use tenacity",
        risk_level=RiskLevel.LOW,
        confidence=0.9,
        reasoning="ADR says so.",
    )


class _Scripted:
    """A structured-output chat model replying from a script: a draft, None (malformed) or an exception."""

    def __init__(self, *replies: object, delay_s: float = 0.0) -> None:
        self.replies = list(replies)
        self.calls: list[list[object]] = []
        self.delay_s = delay_s

    def with_structured_output(self, schema, include_raw=False):
        return self

    async def ainvoke(self, messages, config=None):
        self.calls.append(list(messages))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return {"raw": _Message(100, 20), "parsed": reply, "parsing_error": None if reply else "bad json"}


def _request(allow_fallback: bool = True) -> DecisionRequest:
    return DecisionRequest(
        mode=Mode.PR_DECISION,
        title="Retry strategy",
        question="Use tenacity instead of a hand-rolled retry loop?",
        context="",
        options=["Use tenacity", "Keep custom loop"],
        citations=[],
        allow_fallback=allow_fallback,
    )


def _model(chat: _Scripted, **kwargs) -> LangChainDecisionModel:
    return LangChainDecisionModel(chat, provider="google", model="m", **kwargs)


async def test_a_valid_first_reply_is_not_retried():
    chat = _Scripted(_draft())
    draft, usage = await _model(chat).decide(_request())
    assert draft.decision is Decision.APPROVED
    assert len(chat.calls) == 1
    assert usage.output_retries == 0


async def test_a_malformed_reply_is_asked_again_and_both_attempts_are_counted():
    chat = _Scripted(None, _draft())
    draft, usage = await _model(chat).decide(_request())
    assert draft.decision is Decision.APPROVED
    assert usage.output_retries == 1
    assert (usage.input_tokens, usage.output_tokens) == (200, 40)
    assert len(chat.calls) == 2
    assert chat.calls[1][-1].content == MALFORMED_NOTE
    assert len(chat.calls[1]) == len(chat.calls[0]) + 1  # the bad reply itself is never echoed back


async def test_two_malformed_replies_escalate_and_never_reach_the_offline_model():
    chat = _Scripted(None, None, _draft())
    model = _model(chat, offline_fallback=HeuristicDecisionModel())
    with pytest.raises(MalformedOutputError, match="after 2 attempts"):
        await model.decide(_request())
    assert len(chat.calls) == 2  # exactly one extra attempt


async def test_a_transient_error_on_the_second_attempt_goes_to_the_fallback_chain():
    chat = _Scripted(None, TimeoutError("read timed out"))
    _, usage = await _model(chat, offline_fallback=HeuristicDecisionModel()).decide(_request())
    assert usage.provider == "heuristic"
    assert usage.fallback_reason and usage.fallback_reason.startswith("google/m:")


async def test_no_second_attempt_when_it_cannot_finish_before_the_deadline():
    chat = _Scripted(None, _draft(), delay_s=0.05)
    with pytest.raises(MalformedOutputError) as err:
        await _model(chat, deadline_s=0.5).decide(_request())
    assert "attempts" not in str(err.value)
    assert len(chat.calls) == 1

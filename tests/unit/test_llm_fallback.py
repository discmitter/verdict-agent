"""A slow or failing provider must fall back to the offline model quickly and visibly."""

import asyncio
import time

from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import DecisionRequest, LangChainDecisionModel, ToolResult
from app.schemas import Mode


class _Hanging:
    """Stands in for a LangChain chat model whose provider never answers (e.g. 503/504 retry storms)."""

    def bind_tools(self, tools):
        return self

    def with_structured_output(self, schema, include_raw=False):
        return self

    async def ainvoke(self, messages, config=None):
        await asyncio.sleep(30)


class _StubTools:
    def langchain_tools(self):
        return []

    def run(self, name, args):
        return ToolResult(name=name, args=args, text="stub")


def _request() -> DecisionRequest:
    return DecisionRequest(
        mode=Mode.PR_DECISION,
        title="Retry strategy",
        question="Use tenacity instead of a hand-rolled retry loop?",
        context="",
        options=["Use tenacity", "Keep custom loop"],
        citations=[],
    )


async def test_decide_falls_back_within_deadline_and_records_reason():
    model = LangChainDecisionModel(
        _Hanging(), provider="google", model="m", offline_fallback=HeuristicDecisionModel(), deadline_s=0.2
    )
    started = time.monotonic()
    _, usage = await model.decide(_request())
    assert time.monotonic() - started < 2
    assert usage.provider == "heuristic"
    assert usage.fallback_reason == "google/m: deadline exceeded"


async def test_investigate_falls_back_within_deadline_and_records_reason():
    model = LangChainDecisionModel(
        _Hanging(), provider="google", model="m", offline_fallback=HeuristicDecisionModel(), deadline_s=0.2
    )
    started = time.monotonic()
    _, usage = await model.investigate(_request(), _StubTools(), max_iterations=2)
    assert time.monotonic() - started < 2
    assert usage.fallback_reason == "google/m: deadline exceeded"

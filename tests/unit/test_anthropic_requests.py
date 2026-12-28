"""The requests the real ChatAnthropic sends for the default Claude models, on a fake transport (no network).

Other tests replace the chat model with a script, so they cannot see that the request itself is rejected:
langchain-anthropic raises before sending when `temperature` is set for Claude Sonnet 5.5, and the API rejects
non-default sampling parameters and a forced `tool_choice` on the current models.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
from langchain_core.tools import tool
from pydantic import SecretStr

from app.core.config import Settings
from app.core.llm import DecisionRequest, LangChainDecisionModel, build_decision_model
from app.schemas import Decision, Mode

SAMPLING = ("temperature", "top_p", "top_k")
DRAFT = {
    "decision": "APPROVED",
    "chosen_option_index": 0,
    "chosen_option": "Use tenacity",
    "confidence": 0.9,
    "risk_level": "LOW",
    "reasoning": "ADR-001 approves tenacity.",
    "recommended_actions": ["Add tenacity"],
    "cited_sources": ["ADR-001-tech-stack.md"],
}


class FakeAnthropic:
    """Records each request body; `fail` lists models that answer HTTP 400, the rest return `text`."""

    def __init__(self, text: str, fail: tuple[str, ...] = ()) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.text = text
        self.fail = fail

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if body["model"] in self.fail:
            error = {"type": "invalid_request_error", "message": "rejected by the fake"}
            return httpx2.Response(400, json={"type": "error", "error": error})
        return httpx2.Response(
            200,
            json={
                "id": "msg_fake",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": self.text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
        )


def _model(fake: FakeAnthropic) -> LangChainDecisionModel:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        llm_provider="anthropic",
        anthropic_api_key=SecretStr("sk-ant-fake"),
        fallback_provider="heuristic",
        llm_max_retries=0,
    )
    model, notes = build_decision_model(settings)
    assert isinstance(model, LangChainDecisionModel) and notes == []
    for chat in [model._primary, *model._fallbacks]:
        chat.http_async_client = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    return model


def _request() -> DecisionRequest:
    return DecisionRequest(
        mode=Mode.PR_DECISION,
        title="Retry strategy",
        question="Use tenacity instead of a hand-rolled retry loop?",
        context="",
        options=["Use tenacity", "Keep custom loop"],
        citations=[],
    )


def _assert_current_claude_request(body: dict[str, Any]) -> None:
    assert not set(SAMPLING) & set(body), body.keys()  # non-default sampling: 400 on these models
    assert body.get("tool_choice", {}).get("type") not in ("any", "tool")  # forced tool use: 400
    assert body["max_tokens"] >= 8_000  # adaptive thinking counts toward max_tokens
    assert body["output_config"]["effort"] == "low"


async def test_decide_reaches_sonnet_and_haiku_with_requests_they_accept() -> None:
    fake = FakeAnthropic(json.dumps(DRAFT), fail=("claude-sonnet-5-5",))
    draft, usage = await _model(fake).decide(_request())
    assert [b["model"] for b in fake.bodies] == ["claude-sonnet-5-5", "claude-haiku-5-5"]
    for body in fake.bodies:
        _assert_current_claude_request(body)
        assert "tools" not in body and body["output_config"]["format"]["type"] == "json_schema"
        schema = body["output_config"]["format"]["schema"]
        confidence = schema["properties"]["confidence"]  # numeric bounds are unsupported: moved to the text
        assert schema["additionalProperties"] is False and not {"minimum", "maximum"} & set(confidence)
    assert draft.decision is Decision.APPROVED
    assert usage.fallback_reason is None  # Haiku answered, not the offline heuristic
    assert usage.cost_usd > 0 and not usage.cost_estimated


async def test_investigate_lets_the_model_choose_its_tools() -> None:
    @tool
    def search_knowledge(query: str) -> str:
        """Search the knowledge base."""
        return "ADR-001: tenacity is approved."

    class Toolkit:
        def langchain_tools(self) -> list[Any]:
            return [search_knowledge]

    fake = FakeAnthropic("No tool needed.")
    results, usage = await _model(fake).investigate(_request(), Toolkit(), max_iterations=1)  # type: ignore[arg-type]
    (body,) = fake.bodies
    _assert_current_claude_request(body)
    assert [t["name"] for t in body["tools"]] == ["search_knowledge"]
    assert results == [] and usage.fallback_reason is None

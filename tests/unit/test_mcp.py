from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp.server import LocalBackend, RemoteBackend, build_server, scope_counts
from app.schemas import ScopeInfo, VerdictFeedback, WorkItemContext
from tests.unit.fakes import FakeEngine

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def client(engine: FakeEngine) -> Client:
    return Client(build_server(LocalBackend(lambda: engine)))


def _structured(result: Any) -> Any:
    assert not result.is_error, result.content
    return result.structured_content


async def test_tools_are_listed_with_descriptions_and_hints(client: Client) -> None:
    async with client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"request_verdict", "search_knowledge", "list_scopes", "record_feedback"}
    assert "ESCALATED" in (tools["request_verdict"].description or "")
    assert "scopes" in tools["request_verdict"].input_schema["properties"]
    assert tools["search_knowledge"].annotations and tools["search_knowledge"].annotations.read_only_hint


async def test_request_verdict_returns_an_actionable_summary(client: Client, engine: FakeEngine) -> None:
    async with client:
        approved = _structured(
            await client.call_tool(
                "request_verdict",
                {
                    "title": "approve tenacity",
                    "question": "Add tenacity?",
                    "options": ["yes", "no"],
                    "scopes": ["Payments"],
                    "exclude_sources": ["PRS/pr-121-*"],
                    "context_scopes": ["Payments/PRs"],
                    "allowed_engines": ["Gemini"],
                    "repo": "acme/shop",
                },
            )
        )
        sent = engine.last_ctx
        escalated = _structured(
            await client.call_tool("request_verdict", {"title": "risky", "question": "q?"})
        )
    assert approved["decision"] == "APPROVED" and approved["next_step"].startswith("Proceed")
    assert approved["citations"] == ["ADR-001-tech-stack.md § Libraries"]
    assert sent is not None and sent.scopes == ["payments"] and sent.exclude_sources == ["prs/pr-121-*"]
    assert sent.context_scopes == ["payments/prs"] and approved["context_used"] == []
    assert sent.allowed_engines == ["gemini"]
    assert sent.source.agent == "mcp" and sent.source.repo == "acme/shop"
    assert escalated["decision"] == "ESCALATED" and escalated["next_step"].startswith("Stop and ask")


async def test_invalid_input_is_a_tool_error_not_a_verdict(client: Client, engine: FakeEngine) -> None:
    async with client:
        result = await client.call_tool(
            "request_verdict", {"title": "t", "question": "q", "scopes": ["../x"]}
        )
    assert result.is_error and engine.evaluate_calls == 0


async def test_record_feedback_tool(client: Client, engine: FakeEngine) -> None:
    async with client:
        verdict = _structured(
            await client.call_tool(
                "request_verdict", {"title": "risky", "question": "q?", "options": ["a", "b"]}
            )
        )
        receipt = _structured(
            await client.call_tool(
                "record_feedback",
                {"verdict_id": verdict["id"], "outcome": "override", "chosen_option_index": 1},
            )
        )
        unknown = await client.call_tool("record_feedback", {"verdict_id": "nope", "outcome": "agree"})
        bad_index = await client.call_tool(
            "record_feedback", {"verdict_id": verdict["id"], "outcome": "agree", "chosen_option_index": 4}
        )
    assert receipt == {
        "id": verdict["id"],
        "decision": "ESCALATED",
        "outcome": "override",
        "chosen_option": "b",
    }
    feedback = engine.verdicts[verdict["id"]].feedback
    assert feedback is not None and feedback.given_by == "mcp"
    assert unknown.is_error and bad_index.is_error


async def test_search_and_list_scopes(client: Client, engine: FakeEngine) -> None:
    engine.documents["payments/checkout/RUNBOOK-cart.md"] = "# Cart"
    async with client:
        hits = _structured(
            await client.call_tool("search_knowledge", {"query": "cart", "scopes": ["payments"]})
        )
        scopes = _structured(await client.call_tool("list_scopes", {}))
    assert engine.last_search_scopes == ["payments"] and hits["result"][0]["source"]
    assert {s["scope"]: s["documents"] for s in scopes["result"]} == {
        "": 2,
        "payments": 1,
        "payments/checkout": 1,
    }


def test_scope_counts_include_parents() -> None:
    engine = FakeEngine()
    engine.documents.update({"a/b/x.md": "x", "a/y.md": "y"})
    assert [(s.scope, s.documents) for s in scope_counts(engine.document_stats())] == [
        ("", 3),
        ("a", 2),
        ("a/b", 1),
    ]
    assert scope_counts([]) == [ScopeInfo(scope="", documents=0, rules=0, context=0)]


async def test_remote_backend_forwards_to_the_rest_api() -> None:
    seen: list[httpx.Request] = []
    verdict = {
        "mode": "pr_decision",
        "title": "t",
        "decision": "APPROVED",
        "confidence": 0.9,
        "risk_level": "LOW",
        "reasoning": "r",
        "scopes": ["payments"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/config"):  # an older server without GET /config: checks are skipped
            return httpx.Response(404, json={"detail": "Not Found"})
        seen.append(request)
        if request.url.path.endswith("/verdicts"):
            return httpx.Response(200, json=verdict)
        if request.url.path.endswith("/verdicts/abc/feedback"):
            return httpx.Response(200, json={**verdict, "feedback": json.loads(request.content)})
        if request.url.path.endswith("/knowledge/search"):
            return httpx.Response(
                200, json=[{"source": "a.md", "heading": "H", "snippet": "s", "score": 0.5}]
            )
        return httpx.Response(401, json={"detail": "bad key"})

    key = secrets.token_hex(16)
    backend = RemoteBackend("https://verdict.example/", key, transport=httpx.MockTransport(handler))
    ctx = WorkItemContext(title="t", question="q", scopes=["payments"])
    assert (await backend.evaluate(ctx)).scopes == ["payments"]
    assert json.loads(seen[0].content)["scopes"] == ["payments"] and seen[0].headers["X-API-Key"] == key
    assert (await backend.search("q", 3, ["payments", "mobile"]))[0].source == "a.md"
    assert seen[1].url.params.get_list("scope") == ["payments", "mobile"]
    recorded = await backend.record_feedback("abc", VerdictFeedback(outcome="agree"))
    assert recorded.feedback is not None and recorded.feedback.outcome == "agree"
    assert seen[2].method == "POST"
    with pytest.raises(ToolError, match="HTTP 401"):
        await backend.document_stats()


async def test_remote_backend_reports_when_to_retry_a_starting_server() -> None:
    def starting(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "Engine is starting"}, headers={"Retry-After": "10"})

    backend = RemoteBackend("https://verdict.example", None, transport=httpx.MockTransport(starting))
    with pytest.raises(ToolError, match=r"HTTP 503: .*starting.*\(retry after 10 s\)"):
        await backend.document_stats()


def test_remote_backend_waits_long_for_a_verdict_but_connects_fast() -> None:
    default = RemoteBackend("https://verdict.example", None)._client.timeout
    assert (default.read, default.write, default.connect) == (400.0, 400.0, 10.0)
    custom = RemoteBackend("https://verdict.example", None, timeout_s=600)._client.timeout
    assert (custom.read, custom.connect) == (600.0, 10.0)


async def test_stdio_server_speaks_clean_mcp_with_the_real_engine() -> None:
    """Real `verdict mcp` subprocess: any log line on stdout would break the protocol."""
    env = {
        **os.environ,
        "LLM_PROVIDER": "heuristic",
        "HEURISTIC_MAY_RESOLVE": "true",
        "EMBEDDING_BACKEND": "hashing",
        "QDRANT_PATH": ":memory:",
        "DATA_DIR": ":memory:",
        "LOG_LEVEL": "INFO",
    }
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "app.cli.main", "mcp"], env=env, cwd=str(ROOT)
    )
    async with Client(params, read_timeout_seconds=120) as client:
        result = await client.call_tool(
            "request_verdict",
            {
                "title": "Add tenacity for retries in the billing client",
                "question": "Should we add the `tenacity` library to retry with exponential backoff?",
                "options": ["Add tenacity with exponential backoff", "Hand-roll a retry loop"],
            },
        )
        verdict = _structured(result)
        scopes = _structured(await client.call_tool("list_scopes", {}))
    assert verdict["decision"] == "APPROVED" and verdict["citations"]
    assert "payments" in {s["scope"] for s in scopes["result"]}

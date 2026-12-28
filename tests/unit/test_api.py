"""API surface tests: auth, idempotency, rate limiting, uploads, health. Offline (FakeEngine)."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import Client

from app.api.deps import client_ip, get_engine_dep, get_settings_dep
from app.api.idempotency import IdempotencyStore
from app.core.store import IdempotencyRecordStore, VerdictStore
from app.core.telemetry import LANGSMITH_TRACING_ENV, OTLP_ENV
from app.main import create_app
from app.mcp.server import LocalBackend, build_server
from app.schemas import VerdictResult, WorkItemContext
from tests.unit.fakes import TEST_API_KEY, FakeEngine, FakeSettings

AUTH = {"X-API-Key": TEST_API_KEY}
BODY = {"title": "approve tenacity", "question": "Use tenacity?", "options": ["tenacity", "loop"]}


def _app(engine: FakeEngine, settings: FakeSettings | None = None) -> FastAPI:
    app = create_app(with_ui=False, warm_engine=False)
    app.dependency_overrides[get_engine_dep] = lambda: engine
    app.dependency_overrides[get_settings_dep] = lambda: settings or FakeSettings()
    return app


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def client(engine: FakeEngine) -> Iterator[TestClient]:
    with TestClient(_app(engine)) as c:
        yield c


def test_missing_or_wrong_key_is_401(client: TestClient) -> None:
    assert client.post("/api/v1/verdicts", json=BODY).status_code == 401
    assert client.post("/api/v1/verdicts", json=BODY, headers={"X-API-Key": "nope"}).status_code == 401
    assert client.get("/api/v1/knowledge").status_code == 401


def test_empty_key_list_rejects_everyone(engine: FakeEngine) -> None:
    with TestClient(_app(engine, FakeSettings(verdict_api_keys=[]))) as c:
        assert c.post("/api/v1/verdicts", json=BODY, headers={"X-API-Key": ""}).status_code == 401
        assert c.post("/api/v1/verdicts", json=BODY, headers=AUTH).status_code == 401


def test_valid_key_returns_verdict(client: TestClient) -> None:
    r = client.post("/api/v1/verdicts", json=BODY, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["decision"] == "APPROVED"
    assert client.get(f"/api/v1/verdicts/{body['id']}", headers=AUTH).json()["id"] == body["id"]
    assert client.get("/api/v1/verdicts/missing", headers=AUTH).status_code == 404


def test_invalid_body_is_422_json(client: TestClient) -> None:
    r = client.post("/api/v1/verdicts", json={"title": ""}, headers=AUTH)
    assert r.status_code == 422
    assert "detail" in r.json()


def test_idempotent_replay_returns_stored_result(client: TestClient, engine: FakeEngine) -> None:
    headers = {**AUTH, "Idempotency-Key": "abc-1"}
    first = client.post("/api/v1/verdicts", json=BODY, headers=headers)
    second = client.post("/api/v1/verdicts", json=BODY, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert "Idempotency-Replayed" not in first.headers
    assert second.headers["Idempotency-Replayed"] == "true"
    assert engine.evaluate_calls == 1


def test_idempotency_key_reuse_with_different_body_is_422(client: TestClient) -> None:
    headers = {**AUTH, "Idempotency-Key": "abc-2"}
    assert client.post("/api/v1/verdicts", json=BODY, headers=headers).status_code == 200
    r = client.post("/api/v1/verdicts", json={**BODY, "question": "other"}, headers=headers)
    assert r.status_code == 422


def test_idempotency_key_too_long_is_422(client: TestClient) -> None:
    r = client.post("/api/v1/verdicts", json=BODY, headers={**AUTH, "Idempotency-Key": "x" * 201})
    assert r.status_code == 422


async def test_concurrent_duplicates_run_engine_once() -> None:
    engine = FakeEngine(delay_s=0.2)
    transport = httpx.ASGITransport(app=_app(engine))
    headers = {**AUTH, "Idempotency-Key": "concurrent"}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        responses = await asyncio.gather(
            *(ac.post("/api/v1/verdicts", json=BODY, headers=headers) for _ in range(3))
        )
    assert {r.status_code for r in responses} == {200}
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.headers.get("Idempotency-Replayed") == "true" for r in responses) == 2
    assert engine.evaluate_calls == 1


def test_rate_limit_returns_429_with_retry_after(engine: FakeEngine) -> None:
    with TestClient(_app(engine, FakeSettings(rate_limit_per_minute=2))) as c:
        assert c.get("/api/v1/knowledge", headers=AUTH).status_code == 200
        assert c.get("/api/v1/knowledge", headers=AUTH).status_code == 200
        r = c.get("/api/v1/knowledge", headers=AUTH)
        assert r.status_code == 429
        assert int(r.headers["Retry-After"]) >= 1


def test_upload_accepts_markdown(client: TestClient, engine: FakeEngine) -> None:
    files = [("files", ("ADR-009-queues.md", b"# Queues\nUse SQS.", "text/markdown"))]
    r = client.post("/api/v1/knowledge", files=files, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["documents"][0]["source"] == "ADR-009-queues.md"
    listing = client.get("/api/v1/knowledge", headers=AUTH).json()
    assert "ADR-009-queues.md" in listing["documents"]
    assert {"ADR-009-queues.md": "Doc"}.items() <= {d["source"]: d["kind"] for d in listing["stats"]}.items()


@pytest.mark.parametrize(
    "name",
    [
        "notes.txt",
        "../evil.md",
        "..\\evil.md",
        "a/b.md",
        ".hidden.md",
        "x.md.exe",
        "-evil.md",
        "evil\u2215x.md",  # division slash
        "evil\uff0fx.md",  # fullwidth solidus
        "evil\u202ex.md",  # right-to-left override
    ],
)
def test_upload_rejects_non_markdown_and_traversal(client: TestClient, engine: FakeEngine, name: str) -> None:
    r = client.post("/api/v1/knowledge", files=[("files", (name, b"# x", "text/markdown"))], headers=AUTH)
    assert r.status_code == 422
    assert not any("evil" in d for d in engine.documents)


def test_upload_accepts_unicode_names_in_nfc(client: TestClient, engine: FakeEngine) -> None:
    nfd = "Decyzje-a\u0328e\u0328.md"  # decomposed ą/ę, as a macOS client may send it
    files = [("files", (n, b"# x", "text/markdown")) for n in ("Decyzje-ąę.md", "_wspólne.md", nfd)]
    data = {"scope": "Zespo\u0301ł/_wspólne"}
    r = client.post("/api/v1/knowledge", files=files, data=data, headers=AUTH)
    assert r.status_code == 200
    uploaded = sorted(d for d in engine.documents if d.startswith("zesp"))
    assert uploaded == ["zespół/_wspólne/Decyzje-ąę.md", "zespół/_wspólne/_wspólne.md"]


def test_upload_rejects_oversized_file(client: TestClient) -> None:
    big = b"#" * 1_000_001
    r = client.post("/api/v1/knowledge", files=[("files", ("big.md", big, "text/markdown"))], headers=AUTH)
    assert r.status_code == 413


def test_search_and_resolve_escalation(client: TestClient, engine: FakeEngine) -> None:
    assert client.get("/api/v1/knowledge/search", params={"q": "retries", "k": 1}, headers=AUTH).json()
    escalated = client.post("/api/v1/verdicts", json={**BODY, "title": "risky"}, headers=AUTH).json()
    approved = client.post("/api/v1/verdicts", json=BODY, headers=AUTH).json()
    inbox = client.get("/api/v1/verdicts", params={"escalated_only": True}, headers=AUTH).json()
    assert [v["id"] for v in inbox] == [escalated["id"]]
    ruling = {"chosen_option": "tenacity", "note": "ok"}
    r = client.post(f"/api/v1/verdicts/{escalated['id']}/resolve", json=ruling, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["resolution"]["chosen_option"] == "tenacity"
    assert r.json()["adr_source"] == f"ADR-resolution-{escalated['id'][:8]}.md"
    assert (
        client.post(f"/api/v1/verdicts/{approved['id']}/resolve", json=ruling, headers=AUTH).status_code
        == 409
    )


@pytest.fixture
def no_tracing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*LANGSMITH_TRACING_ENV, *OTLP_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures("no_tracing_env")
def test_healthz_is_public(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() | {"version": None} == {
        "status": "ok",
        "provider": "heuristic",
        "documents": 1,
        "version": None,
        "telemetry": {"allowed": True, "backend": "auto", "active": [], "blocked": []},
        "latest_version": None,  # UPDATE_CHECK is off in tests
        "update_available": None,
    }


@pytest.mark.usefixtures("no_tracing_env")
def test_healthz_flags_tracing_keys_blocked_by_the_telemetry_switch(engine: FakeEngine) -> None:
    keys = {"langfuse_public_key": secrets.token_hex(8), "langfuse_secret_key": secrets.token_hex(8)}
    with TestClient(_app(engine, FakeSettings(telemetry_allowed=False, **keys))) as c:
        body = c.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["telemetry"] == {"allowed": False, "backend": "auto", "active": [], "blocked": ["langfuse"]}
    assert keys["langfuse_secret_key"] not in str(body)


@pytest.mark.usefixtures("no_tracing_env")
def test_healthz_shows_the_otlp_endpoint_host_but_never_credentials(
    engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = secrets.token_hex(8)
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", f"http://user:{token}@phoenix:6006/v1/traces?k={token}"
    )
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", f"authorization=Bearer {token}")
    keys = {"langfuse_public_key": secrets.token_hex(8), "langfuse_secret_key": secrets.token_hex(8)}
    with TestClient(_app(engine, FakeSettings(tracing_backend="otlp", **keys))) as c:
        body = c.get("/healthz").json()
    assert body["telemetry"] == {
        "allowed": True,
        "backend": "otlp",
        "active": ["otlp"],
        "blocked": ["langfuse"],  # an explicit backend is the only channel
        "endpoint": "phoenix:6006",
        "content": "redacted",
    }
    assert token not in str(body)


def test_unhandled_errors_do_not_leak(engine: FakeEngine) -> None:
    async def boom(ctx: object) -> None:
        raise RuntimeError("secret internal detail")

    engine.evaluate = boom  # type: ignore[method-assign,assignment]
    with TestClient(_app(engine), raise_server_exceptions=False) as c:
        r = c.post("/api/v1/verdicts", json=BODY, headers=AUTH)
    assert r.status_code == 500
    assert "secret" not in r.text
    assert r.json() == {"detail": "Internal server error"}


@pytest.mark.parametrize(
    ("forwarded", "hops", "expected"),
    [
        ("6.6.6.6, 1.2.3.4", 0, "10.0.0.1"),  # untrusted header ignored by default
        ("6.6.6.6, 1.2.3.4", 1, "1.2.3.4"),  # one proxy appended the real client
        ("6.6.6.6, 1.2.3.4, 10.9.9.9", 2, "1.2.3.4"),
        ("1.2.3.4", 2, "10.0.0.1"),  # shorter than the proxy chain: do not trust it
        (None, 1, "10.0.0.1"),
    ],
)
def test_client_ip_trusts_only_configured_proxy_hops(forwarded: str | None, hops: int, expected: str) -> None:
    assert client_ip("10.0.0.1", forwarded, hops) == expected


def test_spoofed_forwarded_for_does_not_bypass_rate_limit(engine: FakeEngine) -> None:
    with TestClient(_app(engine, FakeSettings(rate_limit_per_minute=2))) as c:
        codes = [
            c.get("/api/v1/knowledge", headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code
            for i in range(4)
        ]
    assert codes[:2] == [401, 401] and codes[2:] == [429, 429]


def _idempotency_store(ttl_s: float = 86_400, clock: list[float] | None = None) -> IdempotencyStore:
    now = clock if clock is not None else [1_000_000.0]
    return IdempotencyStore(IdempotencyRecordStore(":memory:"), ttl_s=ttl_s, clock=lambda: now[0])


async def _load(engine: FakeEngine, verdict_id: str) -> VerdictResult | None:
    return engine.get_verdict(verdict_id)


async def test_idempotency_store_keeps_finished_runs_on_disk_not_in_memory() -> None:
    store = _idempotency_store()
    engine = FakeEngine()
    ctx = WorkItemContext(title="approve it", question="q?")
    for i in range(10):
        await store.run(f"key-{i}", "hash", lambda: engine.evaluate(ctx), lambda v: _load(engine, v))
    assert len(store) == 0  # memory holds only in-flight runs; client-chosen keys cannot grow it
    _, replayed = await store.run("key-3", "hash", lambda: engine.evaluate(ctx), lambda v: _load(engine, v))
    assert replayed and engine.evaluate_calls == 10


async def test_idempotency_key_expires_after_the_ttl() -> None:
    clock = [1_000_000.0]
    store = _idempotency_store(ttl_s=60, clock=clock)
    engine = FakeEngine()
    ctx = WorkItemContext(title="approve it", question="q?")
    first, _ = await store.run("k", "hash", lambda: engine.evaluate(ctx), lambda v: _load(engine, v))
    clock[0] += 59
    _, replayed = await store.run("k", "hash", lambda: engine.evaluate(ctx), lambda v: _load(engine, v))
    assert replayed
    clock[0] += 2  # past the TTL: the key is free again, even with another body
    again, replayed = await store.run("k", "other", lambda: engine.evaluate(ctx), lambda v: _load(engine, v))
    assert not replayed and again.id != first.id and engine.evaluate_calls == 2


def test_idempotent_replay_survives_a_restart(tmp_path: Path) -> None:
    """Replays come from the verdicts database: a new app and a new store over the same data dir."""
    db = tmp_path / "verdicts.sqlite3"
    settings = FakeSettings(verdicts_db=str(db))
    headers = {**AUTH, "Idempotency-Key": "after-crash"}
    before = FakeEngine(verdict_store=VerdictStore(db))
    with TestClient(_app(before, settings)) as c:
        first = c.post("/api/v1/verdicts", json=BODY, headers=headers)
    assert first.status_code == 200 and before.evaluate_calls == 1

    after = FakeEngine(verdict_store=VerdictStore(db))  # the process restarted: nothing in memory
    with TestClient(_app(after, settings)) as c:
        replay = c.post("/api/v1/verdicts", json=BODY, headers=headers)
        conflict = c.post("/api/v1/verdicts", json={**BODY, "question": "other"}, headers=headers)
    assert replay.status_code == 200
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json() == first.json()
    assert after.evaluate_calls == 0
    assert conflict.status_code == 422


def test_idempotency_failed_run_releases_the_key(engine: FakeEngine) -> None:
    calls = {"n": 0}
    original = engine.evaluate

    async def flaky(ctx: WorkItemContext) -> VerdictResult:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("model down")
        return await original(ctx)

    engine.evaluate = flaky  # type: ignore[method-assign]
    headers = {**AUTH, "Idempotency-Key": "flaky"}
    with TestClient(_app(engine), raise_server_exceptions=False) as c:
        assert c.post("/api/v1/verdicts", json=BODY, headers=headers).status_code == 500
        retry = c.post("/api/v1/verdicts", json=BODY, headers=headers)
    assert retry.status_code == 200 and "Idempotency-Replayed" not in retry.headers


def test_upload_into_a_scope_and_search_within_scopes(client: TestClient, engine: FakeEngine) -> None:
    files = [("files", ("ADR-P1.md", b"# Charges\nIdempotent.", "text/markdown"))]
    r = client.post("/api/v1/knowledge", files=files, data={"scope": " Payments/ "}, headers=AUTH)
    assert r.status_code == 200 and r.json()["documents"][0]["source"] == "payments/ADR-P1.md"
    stats = client.get("/api/v1/knowledge", headers=AUTH).json()["stats"]
    assert {"payments/ADR-P1.md": "payments"}.items() <= {d["source"]: d["scope"] for d in stats}.items()
    bad = client.post("/api/v1/knowledge", files=files, data={"scope": "../x"}, headers=AUTH)
    assert bad.status_code == 422
    r = client.get("/api/v1/knowledge/search?q=charges&scope=payments&scope=Mobile", headers=AUTH)
    assert r.status_code == 200 and engine.last_search_scopes == ["payments", "mobile"]
    assert client.get("/api/v1/knowledge/search?q=x&scope=..", headers=AUTH).status_code == 422
    r = client.get("/api/v1/knowledge/search", params={"q": "x", "scope": "Zespół/_Wspólne"}, headers=AUTH)
    assert r.status_code == 200 and engine.last_search_scopes == ["zespół/_wspólne"]
    assert client.get("/api/v1/knowledge/search?q=x&scope=a/.b", headers=AUTH).status_code == 422


def test_verdict_scopes_are_validated_and_passed_through(client: TestClient, engine: FakeEngine) -> None:
    body = {"title": "approve it", "question": "q?", "scopes": ["Payments/Checkout"]}
    r = client.post("/api/v1/verdicts", json=body, headers=AUTH)
    assert r.status_code == 200 and engine.last_ctx is not None
    assert engine.last_ctx.scopes == ["payments/checkout"]
    bad = client.post("/api/v1/verdicts", json={**body, "scopes": ["../etc"]}, headers=AUTH)
    assert bad.status_code == 422


def test_reindex_requires_a_key_and_returns_the_counts(client: TestClient, engine: FakeEngine) -> None:
    assert client.post("/api/v1/knowledge/reindex").status_code == 401
    assert client.post("/api/v1/knowledge/reindex", headers={"X-API-Key": "nope"}).status_code == 401
    assert engine.reindex_calls == []

    r = client.post("/api/v1/knowledge/reindex", params={"prune": "true"}, headers=AUTH)
    assert r.status_code == 200 and engine.reindex_calls == [True]
    body = r.json()
    assert (body["added"], body["updated"], body["unchanged"]) == (1, 0, 1)
    assert body["pruned"] == ["old.md"] and body["duration_ms"] == 12.5
    assert client.post("/api/v1/knowledge/reindex", headers=AUTH).json()["pruned"] == []
    assert engine.reindex_calls == [True, False]


def test_reindex_without_knowledge_dir_is_409(client: TestClient, engine: FakeEngine) -> None:
    engine.knowledge_dir_missing = True
    assert client.post("/api/v1/knowledge/reindex", headers=AUTH).status_code == 409


def test_api_fails_fast_with_503_while_the_engine_is_starting(engine: FakeEngine) -> None:
    factory_calls: list[int] = []

    def blocking_factory() -> FakeEngine:  # stands in for get_engine() blocking on KB seeding
        factory_calls.append(1)
        time.sleep(5)
        return engine

    app = _app(engine)
    app.dependency_overrides[get_engine_dep] = blocking_factory
    with TestClient(app) as c:
        app.state.engine_status = "starting"
        started = time.monotonic()
        r = c.post("/api/v1/verdicts", json=BODY, headers={**AUTH, "Idempotency-Key": "warm-1"})
        assert time.monotonic() - started < 2
        assert r.status_code == 503
        assert int(r.headers["Retry-After"]) >= 1
        assert "starting" in r.json()["detail"]
        assert c.get("/api/v1/knowledge", headers=AUTH).status_code == 503
        assert c.get("/api/v1/knowledge").status_code == 401  # auth still comes first
        assert c.get("/healthz").json()["status"] == "starting"
        assert factory_calls == []

        app.state.engine_status = "ready"
        app.dependency_overrides[get_engine_dep] = lambda: engine
        r = c.post("/api/v1/verdicts", json=BODY, headers={**AUTH, "Idempotency-Key": "warm-1"})
    assert r.status_code == 200
    assert "Idempotency-Replayed" not in r.headers  # the 503 did not claim the key
    assert engine.evaluate_calls == 1


def test_readyz_is_503_while_starting_but_healthz_stays_200(engine: FakeEngine) -> None:
    factory_calls: list[int] = []

    def factory() -> FakeEngine:
        factory_calls.append(1)
        return engine

    app = _app(engine)
    app.dependency_overrides[get_engine_dep] = factory
    with TestClient(app) as c:
        app.state.engine_status = "starting"
        ready = c.get("/readyz")
        health = c.get("/healthz")
    assert ready.status_code == 503
    assert ready.json() == {"status": "starting"}
    assert int(ready.headers["Retry-After"]) >= 1
    assert health.status_code == 200  # liveness: a slow seed must not get the container restarted
    assert health.json()["status"] == "starting"
    assert factory_calls == []  # neither probe waits on the engine build


def test_readyz_is_200_when_the_engine_is_ready(client: TestClient) -> None:
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert client.get("/healthz").json()["status"] == "ok"


def test_readyz_and_healthz_are_503_when_the_engine_fails(engine: FakeEngine) -> None:
    def broken() -> FakeEngine:
        raise RuntimeError("vector store unreachable")

    app = _app(engine)
    app.dependency_overrides[get_engine_dep] = broken
    with TestClient(app) as c:
        app.state.engine_status = "error"  # a failed warm-up; both probes retry the build lazily
        ready, health = c.get("/readyz"), c.get("/healthz")
        assert (ready.status_code, ready.json()) == (503, {"status": "degraded"})
        assert "Retry-After" not in ready.headers
        assert (health.status_code, health.json()["status"]) == (503, "degraded")

        app.dependency_overrides[get_engine_dep] = lambda: engine  # the lazy retry succeeds
        assert c.get("/readyz").status_code == 200
        assert app.state.engine_status == "ready"


async def test_knowledge_scopes_match_mcp_list_scopes(engine: FakeEngine) -> None:
    engine.documents.update(
        {
            "payments/ADR-P1.md": "# Charges",
            "payments/prs/pr-412.md": "---\nauthority: context\n---\n# PR 412",
            "payments/checkout/ADR-7.md": "# Cart locking",
        }
    )
    transport = httpx.ASGITransport(app=_app(engine))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        assert (await ac.get("/api/v1/knowledge/scopes")).status_code == 401
        r = await ac.get("/api/v1/knowledge/scopes", headers=AUTH)
    async with Client(build_server(LocalBackend(lambda: engine))) as mcp:
        listed = await mcp.call_tool("list_scopes", {})
    assert r.status_code == 200
    assert r.json() == listed.structured_content["result"]
    assert {s["scope"]: (s["documents"], s["rules"], s["context"]) for s in r.json()} == {
        "": (4, 3, 1),
        "payments": (3, 2, 1),
        "payments/checkout": (1, 1, 0),
        "payments/prs": (1, 0, 1),
    }

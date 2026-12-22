"""Human feedback on verdicts (agree / override) and agreement stats. Offline: fake and real engine."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_engine_dep, get_settings_dep
from app.core.config import Settings
from app.core.store import VerdictStore
from app.graph.service import GraphVerdictEngine, build_engine
from app.main import create_app
from app.schemas import (
    Decision,
    EscalationResolution,
    FeedbackStats,
    RecordedFeedback,
    RiskLevel,
    SourceRef,
    VerdictFeedback,
    VerdictFilter,
    VerdictResult,
    WorkItemContext,
)
from tests.unit.fakes import TEST_API_KEY, FakeEngine, FakeSettings

AUTH = {"X-API-Key": TEST_API_KEY}
OPTIONS = ["tenacity", "hand-rolled loop"]


@pytest.fixture
def fake() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def client(fake: FakeEngine) -> Iterator[TestClient]:
    app = create_app(with_ui=False, warm_engine=False)
    app.dependency_overrides[get_engine_dep] = lambda: fake
    app.dependency_overrides[get_settings_dep] = lambda: FakeSettings()
    with TestClient(app) as c:
        yield c


def _verdict(client: TestClient, title: str, options: list[str] = OPTIONS) -> dict[str, Any]:
    body = {"title": title, "question": "Which retry approach?", "options": options}
    response = client.post("/api/v1/verdicts", json=body, headers=AUTH)
    assert response.status_code == 200
    return dict(response.json())


# ---------------------------------------------------------------- REST


@pytest.mark.parametrize(
    ("title", "decision"), [("approve it", "APPROVED"), ("reject it", "REJECTED"), ("risky", "ESCALATED")]
)
def test_feedback_works_for_every_decision_and_shows_in_get(
    client: TestClient, fake: FakeEngine, title: str, decision: str
) -> None:
    verdict = _verdict(client, title)
    assert verdict["decision"] == decision and verdict["options"] == OPTIONS
    documents = dict(fake.documents)
    body = {"outcome": "override", "chosen_option_index": 1, "note": "team prefers no new dependency"}
    response = client.post(f"/api/v1/verdicts/{verdict['id']}/feedback", json=body, headers=AUTH)
    assert response.status_code == 200, response.text
    feedback = response.json()["feedback"]
    assert feedback["outcome"] == "override" and feedback["chosen_option"] == "hand-rolled loop"
    stored = client.get(f"/api/v1/verdicts/{verdict['id']}", headers=AUTH).json()
    assert stored["feedback"]["chosen_option_index"] == 1 and stored["decision"] == decision
    assert fake.documents == documents  # nothing was written to the knowledge base


def test_latest_feedback_wins(client: TestClient) -> None:
    verdict = _verdict(client, "approve it")
    url = f"/api/v1/verdicts/{verdict['id']}/feedback"
    assert client.post(url, json={"outcome": "override"}, headers=AUTH).status_code == 200
    assert client.post(url, json={"outcome": "agree"}, headers=AUTH).status_code == 200
    stored = client.get(f"/api/v1/verdicts/{verdict['id']}", headers=AUTH).json()
    assert stored["feedback"]["outcome"] == "agree" and stored["feedback"]["chosen_option"] is None


def test_feedback_errors(client: TestClient) -> None:
    verdict = _verdict(client, "approve it")
    no_options = _verdict(client, "approve bare", options=[])
    url = f"/api/v1/verdicts/{verdict['id']}/feedback"
    assert client.post(url, json={"outcome": "agree"}).status_code == 401
    missing = client.post("/api/v1/verdicts/missing/feedback", json={"outcome": "agree"}, headers=AUTH)
    assert missing.status_code == 404
    out_of_range = client.post(url, json={"outcome": "override", "chosen_option_index": 2}, headers=AUTH)
    assert out_of_range.status_code == 422 and "outside" in out_of_range.json()["detail"]
    bare = client.post(
        f"/api/v1/verdicts/{no_options['id']}/feedback",
        json={"outcome": "override", "chosen_option_index": 0},
        headers=AUTH,
    )
    assert bare.status_code == 422
    for bad in ({"outcome": "maybe"}, {"outcome": "agree", "chosen_option_index": -1}, {"note": "x"}):
        assert client.post(url, json=bad, headers=AUTH).status_code == 422
    assert client.post(url, json={"outcome": "agree", "note": "x" * 4_001}, headers=AUTH).status_code == 422
    assert client.get(f"/api/v1/verdicts/{verdict['id']}", headers=AUTH).json()["feedback"] is None


def test_stats_endpoint(client: TestClient) -> None:
    approved, rejected, escalated = (_verdict(client, t) for t in ("approve a", "reject b", "risky c"))
    _verdict(client, "approve d")  # no feedback
    for verdict, outcome in ((approved, "agree"), (rejected, "override"), (escalated, "agree")):
        url = f"/api/v1/verdicts/{verdict['id']}/feedback"
        assert client.post(url, json={"outcome": outcome}, headers=AUTH).status_code == 200
    stats = client.get("/api/v1/verdicts/stats", headers=AUTH).json()
    assert stats["overall"] == {
        "verdicts": 4,
        "agree": 2,
        "override": 1,
        "without_feedback": 1,
        "agreement_rate": round(2 / 3, 4),
    }
    assert stats["by_decision"]["APPROVED"]["agreement_rate"] == 1.0
    assert stats["by_decision"]["REJECTED"]["agreement_rate"] == 0.0
    assert stats["by_risk_level"]["LOW"]["without_feedback"] == 1
    assert stats["by_risk_level"]["MEDIUM"]["override"] == 1
    assert client.get("/api/v1/verdicts/stats").status_code == 401


# ---------------------------------------------------------------- store and stats


def _stored(decision: Decision, risk: RiskLevel) -> VerdictResult:
    return VerdictResult(
        mode="pr_decision", title="t", decision=decision, confidence=0.9, risk_level=risk, reasoning="r"
    )


def test_stats_from_a_small_fixture() -> None:
    store = VerdictStore()
    fixture = [
        (Decision.APPROVED, RiskLevel.LOW, "agree"),
        (Decision.APPROVED, RiskLevel.LOW, "agree"),
        (Decision.APPROVED, RiskLevel.MEDIUM, "override"),
        (Decision.REJECTED, RiskLevel.MEDIUM, "agree"),
        (Decision.ESCALATED, RiskLevel.HIGH, "override"),
        (Decision.ESCALATED, RiskLevel.HIGH, None),
    ]
    for decision, risk, outcome in fixture:
        verdict = _stored(decision, risk)
        store.save(verdict)
        if outcome:
            store.save_feedback(verdict.id, RecordedFeedback(outcome=outcome))
    stats = store.feedback_stats()
    assert (stats.overall.verdicts, stats.overall.agree, stats.overall.override) == (6, 3, 2)
    assert stats.overall.without_feedback == 1 and stats.overall.agreement_rate == 0.6
    assert stats.by_decision[Decision.APPROVED].agreement_rate == round(2 / 3, 4)
    assert stats.by_decision[Decision.REJECTED].agreement_rate == 1.0
    assert stats.by_decision[Decision.ESCALATED].agreement_rate == 0.0
    assert stats.by_risk_level[RiskLevel.MEDIUM].agreement_rate == 0.5
    assert stats.by_risk_level[RiskLevel.HIGH].without_feedback == 1
    assert FeedbackStats().overall.agreement_rate is None  # no feedback yet: no rate, not 0%


def test_feedback_survives_reopen_and_verdict_rewrites(tmp_path: Path) -> None:
    path = tmp_path / "verdicts.sqlite3"
    store = VerdictStore(path)
    verdict = _stored(Decision.ESCALATED, RiskLevel.HIGH)
    store.save(verdict)
    store.save_feedback(verdict.id, RecordedFeedback(outcome="agree"))
    store.save(verdict.model_copy(update={"reasoning": "rewritten"}))  # e.g. resolve saves the verdict
    store.close()
    reopened = VerdictStore(path)
    stored = reopened.get(verdict.id)
    assert stored is not None and stored.reasoning == "rewritten"
    assert stored.feedback is not None and stored.feedback.outcome == "agree"
    assert [v.feedback for v in reopened.list()] == [stored.feedback]
    reopened.close()


# ---------------------------------------------------------------- real engine

QUESTION = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="The billing client hits intermittent 503s. Should we add the `tenacity` library to retry "
    "with exponential backoff?",
    options=["Add tenacity with exponential backoff", "Hand-roll a loop, ask ops@example.com"],
)


async def test_engine_records_redacted_feedback_without_touching_the_kb(
    engine: GraphVerdictEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = await engine.evaluate(QUESTION)
    assert verdict.options[0] == QUESTION.options[0] and "ops@example.com" not in verdict.options[1]

    def no_ingest(*_: object, **__: object) -> None:
        raise AssertionError("feedback must not write to the knowledge base")

    monkeypatch.setattr(engine.store, "ingest", no_ingest)
    feedback = VerdictFeedback(
        outcome="override", chosen_option_index=1, note="Lead: lead@example.com", given_by="alice"
    )
    updated = engine.record_feedback(verdict.id, feedback)
    assert updated.feedback is not None and updated.feedback.chosen_option == verdict.options[1]
    assert "lead@example.com" not in updated.feedback.note
    assert engine.get_verdict(verdict.id) == updated
    assert engine.feedback_stats().by_decision[verdict.decision].override == 1
    with pytest.raises(KeyError):
        engine.record_feedback("does-not-exist", feedback)
    with pytest.raises(ValueError, match="outside"):
        engine.record_feedback(verdict.id, VerdictFeedback(outcome="agree", chosen_option_index=5))


async def test_resolve_keeps_feedback(settings_factory: Callable[..., Settings], tmp_path: Path) -> None:
    engine = build_engine(settings_factory(data_dir=str(tmp_path), qdrant_path=":memory:"))
    verdict = await engine.evaluate(
        WorkItemContext(
            title="Rename customer_id to client_id in /api/v1/orders",
            question="Should we rename field customer_id to client_id in the /api/v1/orders response?",
            options=["Rename the field in v1 now", "Add client_id and introduce /api/v2"],
        )
    )
    assert verdict.decision == Decision.ESCALATED
    engine.record_feedback(verdict.id, VerdictFeedback(outcome="agree", chosen_option_index=1))
    resolved = engine.resolve_escalation(verdict.id, EscalationResolution(chosen_option="v2"))
    stored = engine.get_verdict(verdict.id)
    assert resolved.resolution is not None
    assert stored is not None and stored.feedback is not None and stored.feedback.chosen_option_index == 1


# ---------------------------------------------------------------- filters


def test_stats_and_list_filter_by_agent_and_reject_a_reversed_window(client: TestClient) -> None:
    for title, agent in (("approve runner", "backlog-runner"), ("reject manual", "manual")):
        body = {"title": title, "question": "Which retry approach?", "source": {"agent": agent}}
        assert client.post("/api/v1/verdicts", json=body, headers=AUTH).status_code == 200
    stats = client.get("/api/v1/verdicts/stats", params={"agent": "backlog-runner"}, headers=AUTH).json()
    assert stats["overall"]["verdicts"] == 1 and "APPROVED" in stats["by_decision"]
    listed = client.get("/api/v1/verdicts", params={"agent": "manual"}, headers=AUTH).json()
    assert [v["title"] for v in listed] == ["reject manual"]
    assert listed[0]["source"]["agent"] == "manual"
    window = {"since": "2026-12-02T00:00:00", "until": "2026-12-01T00:00:00"}
    assert client.get("/api/v1/verdicts/stats", params=window, headers=AUTH).status_code == 422
    assert client.get("/api/v1/verdicts", params={"mode": "nope"}, headers=AUTH).status_code == 422


def test_stats_and_list_filter_by_basis(client: TestClient) -> None:
    body = {"title": "approve runner", "question": "Which retry approach?"}
    assert client.post("/api/v1/verdicts", json=body, headers=AUTH).status_code == 200
    stats = client.get("/api/v1/verdicts/stats", headers=AUTH).json()
    assert set(stats["by_basis"]) == {"direct", "analogy", "none", "unknown"}
    assert sum(group["verdicts"] for group in stats["by_basis"].values()) == 1
    stored = client.get("/api/v1/verdicts", headers=AUTH).json()[0]
    group = stored["basis"] or "unknown"
    assert stats["by_basis"][group]["verdicts"] == 1
    if stored["basis"]:
        matching = client.get("/api/v1/verdicts", params={"basis": stored["basis"]}, headers=AUTH).json()
        assert [v["id"] for v in matching] == [stored["id"]]
    other = "analogy" if stored["basis"] != "analogy" else "direct"
    narrowed = client.get("/api/v1/verdicts/stats", params={"basis": other}, headers=AUTH).json()
    assert narrowed["overall"]["verdicts"] == 0
    assert client.get("/api/v1/verdicts/stats", params={"basis": "bogus"}, headers=AUTH).status_code == 422


async def test_engine_stores_the_redacted_source_and_filters_on_it(
    settings_factory: Callable[..., Settings], tmp_path: Path
) -> None:
    engine = build_engine(settings_factory(data_dir=str(tmp_path), qdrant_path=":memory:"))
    secret_url = "https://ci.example.com/run?token=ghp_" + "a" * 36
    verdict = await engine.evaluate(
        WorkItemContext(
            title="Add tenacity for retries",
            question="Should we add tenacity?",
            source=SourceRef(agent="backlog-runner", url=secret_url),
        )
    )
    assert verdict.source.agent == "backlog-runner" and "ghp_" not in (verdict.source.url or "")
    assert engine.verdict_agents() == ["backlog-runner"]
    only_runner = VerdictFilter(agent="backlog-runner")
    assert [v.id for v in engine.list_verdicts(filters=only_runner)] == [verdict.id]
    assert engine.feedback_stats(VerdictFilter(agent="other")).overall.verdicts == 0
    assert engine.verdict_summary(filters=only_runner).verdicts == 1

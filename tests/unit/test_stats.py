"""Stats tab: verdict summary (pure aggregation + SQLite), render helpers and the tab's loaders."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import gradio as gr
import pytest

from app.core.store import VerdictStore
from app.schemas import (
    Decision,
    FeedbackStats,
    Mode,
    RecordedFeedback,
    RiskLevel,
    SourceRef,
    TraceStep,
    Usage,
    VerdictFilter,
    VerdictResult,
    VerdictSummary,
    WorkItemContext,
)
from app.ui.blocks import _stats_tab
from app.ui.render import (
    ALL_AGENTS,
    EMPTY_FILTERED_STATS,
    EMPTY_STATS,
    render_agreement,
    render_badge,
    render_stats_summary,
    stats_filter,
    stats_rows,
)
from tests.unit.fakes import FakeEngine

EVIL = '<img src=x onerror="alert(1)">'


def _verdict(
    decision: Decision,
    latency_ms: float,
    *,
    cost: float = 0.0,
    provider: str = "heuristic",
    model: str = "heuristic",
    fallback: str | None = None,
    title: str = "Add tenacity",
    minutes_ago: int = 0,
) -> VerdictResult:
    return VerdictResult(
        mode=Mode.PR_DECISION,
        title=title,
        decision=decision,
        confidence=0.8,
        risk_level=RiskLevel.LOW if decision != Decision.ESCALATED else RiskLevel.HIGH,
        reasoning="because",
        usage=Usage(provider=provider, model=model, cost_usd=cost, fallback_reason=fallback),
        latency_ms=latency_ms,
        trace=[TraceStep(node="decide", duration_ms=latency_ms)],
        created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
    )


def _rows(verdicts: list[VerdictResult]) -> list[tuple[str, float, float, str, str, bool]]:
    return [
        (
            v.decision.value,
            v.latency_ms,
            v.usage.cost_usd,
            v.usage.provider,
            v.usage.model,
            v.usage.fallback_reason is not None,
        )
        for v in verdicts
    ]


MIXED = [
    _verdict(Decision.APPROVED, 100, cost=0.01, provider="google", model="gemini-flash-lite-latest"),
    _verdict(Decision.APPROVED, 200, cost=0.01, provider="google", model="gemini-flash-lite-latest"),
    _verdict(Decision.REJECTED, 300, cost=0.02, provider="google", model="gemini-flash-lite-latest"),
    _verdict(Decision.ESCALATED, 400, fallback="GoogleRateLimitError"),
]


def test_summary_of_nothing_has_no_rates() -> None:
    s = VerdictSummary.from_rows([], window=1_000)
    assert s.verdicts == 0 and s.escalation_rate is None and s.cost_avg_usd is None
    assert s.latency_p50_ms is None and s.latency_p95_ms is None
    assert render_stats_summary(s) == EMPTY_STATS


def test_summary_counts_decisions_latency_cost_models_and_fallbacks() -> None:
    s = VerdictSummary.from_rows(_rows(MIXED), window=1_000)
    assert s.verdicts == 4
    assert s.decisions == {Decision.APPROVED: 2, Decision.REJECTED: 1, Decision.ESCALATED: 1}
    assert s.escalation_rate == 0.25
    assert (s.latency_p50_ms, s.latency_p95_ms) == (200.0, 400.0)  # nearest rank
    assert s.cost_total_usd == 0.04 and s.cost_avg_usd == 0.01
    assert s.models == {"google/gemini-flash-lite-latest": 3, "heuristic/heuristic": 1}
    assert s.fallbacks == 1
    html = render_stats_summary(s)
    assert "25% to a human" in html and "p95 400 ms" in html and "$0.0400" in html
    assert "Gemini Flash-Lite 3 · offline demo model 1" in html


def test_store_summary_reads_the_json_in_sql_and_honours_the_window() -> None:
    store = VerdictStore()
    for i, v in enumerate(MIXED):
        store.save(v.model_copy(update={"created_at": datetime.now(UTC) - timedelta(minutes=10 - i)}))
    assert store.summary() == VerdictSummary.from_rows(_rows(MIXED), window=1_000)
    latest_two = store.summary(window=2)  # newest first: the REJECTED and the ESCALATED one
    assert latest_two.verdicts == 2 and latest_two.window == 2
    assert latest_two.decisions[Decision.APPROVED] == 0 and latest_two.fallbacks == 1
    assert "the most recent 2" in render_stats_summary(latest_two)


def test_agreement_empty_state_says_how_to_record_feedback() -> None:
    html = render_agreement(FeedbackStats.from_counts([("APPROVED", "LOW", None, None, 3)]))
    assert "No feedback yet" in html
    assert (
        "/api/v1/verdicts/{id}/feedback" in html and "record_feedback" in html and "verdict feedback" in html
    )


def test_agreement_shows_rates_per_decision_risk_and_basis() -> None:
    stats = FeedbackStats.from_counts(
        [
            ("APPROVED", "LOW", "direct", "agree", 3),
            ("ESCALATED", "HIGH", "analogy", "override", 1),
            ("REJECTED", "MEDIUM", None, None, 2),
        ]
    )
    html = render_agreement(stats)
    assert "75%" in html  # 3 agree / 4 rated
    assert "2 without feedback" in html
    assert "<td>APPROVED</td><td>100%</td><td>3 / 3</td>" in html
    assert "<td>HIGH</td><td>0%</td><td>0 / 1</td>" in html
    assert "<td>direct</td><td>100%</td><td>3 / 3</td>" in html
    assert "<td>analogy</td><td>0%</td><td>0 / 1</td>" in html
    assert stats.by_basis["unknown"].verdicts == 2  # no basis: an error, or stored before the field


def test_an_unexpected_stored_basis_counts_as_unknown() -> None:
    stats = FeedbackStats.from_counts([("APPROVED", "LOW", "bogus", None, 1)])
    assert stats.by_basis["unknown"].verdicts == 1 and set(stats.by_basis) == {
        "direct",
        "analogy",
        "none",
        "unknown",
    }


def test_user_text_is_escaped_in_html_and_plain_in_the_table() -> None:
    v = _verdict(Decision.APPROVED, 50, provider=EVIL, title=EVIL).model_copy(update={"chosen_option": EVIL})
    summary = render_stats_summary(VerdictSummary.from_rows(_rows([v]), window=10))
    badge = render_badge(v)
    for html in (summary, badge):
        assert "<img" not in html.lower() and "&lt;img" in html.lower()  # provider names are title-cased
    assert stats_rows([v])[0][2] == EVIL  # a Dataframe cell renders as text, not HTML


def test_rows_show_feedback_and_cost_label() -> None:
    v = _verdict(Decision.APPROVED, 1_500, cost=0.0123, provider="google", model="gemini-flash")
    v.feedback = RecordedFeedback(outcome="agree")
    row = stats_rows([v])[0]
    assert row[3:] == ["APPROVED", "LOW", "80%", "Gemini Flash", "1.5 s", "$0.0123", "—", "agree"]


async def test_stats_tab_loads_the_summary_table_and_a_verdicts_trace() -> None:
    engine = FakeEngine()
    approved = await engine.evaluate(WorkItemContext(title="approve tenacity", question="Add retries?"))
    await engine.evaluate(WorkItemContext(title="escalate a breaking rename", question="Rename it?"))
    with gr.Blocks() as demo:
        load_stats, inputs, view = _stats_tab(lambda: engine)
    _agents, summary, agreement, ids, rows = await load_stats(ALL_AGENTS, "All time")
    assert len(inputs) == 3 and len(view) == 5 and len(ids) == 2 and len(rows) == 2
    assert "50% to a human" in summary and "No feedback yet" in agreement
    show = next(f.fn for f in demo.fns.values() if getattr(f.fn, "__name__", "") == "show")
    badge, details, _how, _tools, _trace = await show(approved.id)
    assert "APPROVED" in badge and "fake reasoning" in details
    traced = _verdict(Decision.REJECTED, 250)
    engine.verdicts[traced.id] = traced
    _badge, _details, how, _tools, trace = await show(f"  {traced.id} ")  # pasted with spaces
    assert trace == [["decide", "ok", 250.0, ""]] and "1 steps" in how["label"]
    missing = await show("does-not-exist")
    assert "Not found" in missing[0]


# ---- filters (agent, scope, mode, provider, time window) ------------------------------------------------


def _tagged(
    agent: str | None,
    *,
    scopes: list[str] | None = None,
    provider: str = "cli",
    basis: str | None = None,
    **kw: object,
) -> VerdictResult:
    v = _verdict(Decision.APPROVED, 100, provider=provider, **kw)  # type: ignore[arg-type]
    return v.model_copy(update={"source": SourceRef(agent=agent), "scopes": scopes or [], "basis": basis})


def _store_with(verdicts: list[VerdictResult]) -> VerdictStore:
    store = VerdictStore()
    for v in verdicts:
        store.save(v)
    return store


RUNNER = _tagged("backlog-runner", scopes=["team/decisions"], basis="direct", minutes_ago=5)
OLD_RUNNER = _tagged("backlog-runner", scopes=["team/decisions"], basis="analogy", minutes_ago=60 * 24 * 10)
MANUAL = _tagged("manual", provider="google", basis="analogy", minutes_ago=1)
LEGACY = _tagged(None, minutes_ago=2)  # stored before `source` and `basis` were recorded
ALL = [RUNNER, OLD_RUNNER, MANUAL, LEGACY]
NOW = datetime.now(UTC)

FILTER_CASES = [
    (VerdictFilter(), {RUNNER.id, OLD_RUNNER.id, MANUAL.id, LEGACY.id}),
    (VerdictFilter(agent="backlog-runner"), {RUNNER.id, OLD_RUNNER.id}),
    (VerdictFilter(agent="backlog-runner", since=NOW - timedelta(days=7)), {RUNNER.id}),
    (VerdictFilter(until=NOW - timedelta(days=7)), {OLD_RUNNER.id}),
    (VerdictFilter(scope="team/decisions"), {RUNNER.id, OLD_RUNNER.id}),
    (VerdictFilter(provider="google"), {MANUAL.id}),
    (VerdictFilter(mode=Mode.INCIDENT_TRIAGE), set()),
    (VerdictFilter(agent="nobody"), set()),
    (VerdictFilter(basis="direct"), {RUNNER.id}),
    (VerdictFilter(basis="analogy"), {OLD_RUNNER.id, MANUAL.id}),
    (VerdictFilter(basis="analogy", agent="backlog-runner"), {OLD_RUNNER.id}),
    (VerdictFilter(basis="none"), set()),  # a verdict without a basis never matches
]


@pytest.mark.parametrize(("filters", "expected"), FILTER_CASES)
def test_sql_filters_match_the_python_rules(filters: VerdictFilter, expected: set[str]) -> None:
    store = _store_with(ALL)
    assert {v.id for v in store.list(filters=filters)} == expected
    assert {v.id for v in ALL if filters.matches(v)} == expected  # the fake engine uses this
    assert store.summary(filters=filters).verdicts == len(expected)
    assert store.feedback_stats(filters).overall.verdicts == len(expected)


def test_naive_datetimes_are_utc_and_the_window_must_be_ordered() -> None:
    naive = VerdictFilter(since=datetime(2026, 12, 1, 0, 0))
    assert naive.since == datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="earlier"):
        VerdictFilter(since=NOW, until=NOW - timedelta(hours=1))
    assert VerdictFilter().is_empty() and not VerdictFilter(agent="x").is_empty()


def test_offset_timestamps_compare_by_instant() -> None:
    v = _tagged("a").model_copy(update={"created_at": datetime(2026, 12, 1, 12, 0, tzinfo=UTC)})
    store = _store_with([v])
    cet = timezone(timedelta(hours=2))
    assert store.list(filters=VerdictFilter(since=datetime(2026, 12, 1, 13, 30, tzinfo=cet)))  # 11:30 UTC
    assert not store.list(filters=VerdictFilter(since=datetime(2026, 12, 1, 14, 30, tzinfo=cet)))


def test_stats_break_agreement_down_by_basis() -> None:
    store = _store_with(ALL)
    store.save_feedback(MANUAL.id, RecordedFeedback(outcome="override"))
    store.save_feedback(OLD_RUNNER.id, RecordedFeedback(outcome="agree"))
    by_basis = store.feedback_stats().by_basis
    assert by_basis["direct"].verdicts == 1 and by_basis["unknown"].verdicts == 1
    assert by_basis["analogy"].agreement_rate == 0.5 and by_basis["none"].verdicts == 0


def test_agents_are_distinct_most_recent_first() -> None:
    store = _store_with(ALL)
    assert store.agents() == ["manual", "backlog-runner"]


def test_stats_filter_from_the_dropdowns() -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert stats_filter(ALL_AGENTS, "All time", now).is_empty()
    f = stats_filter("backlog-runner", "Last 7 days", now)
    assert f.agent == "backlog-runner" and f.since == now - timedelta(days=7)
    assert stats_filter(None, "bogus", now).is_empty()  # unknown values never raise
    assert stats_filter(ALL_AGENTS, "All time", now, basis="By analogy to a rule").basis == "analogy"
    assert stats_filter(ALL_AGENTS, "All time", now, basis="Any basis").is_empty()
    assert stats_filter(ALL_AGENTS, "All time", now, basis="bogus").is_empty()


def test_empty_filtered_summary_says_so() -> None:
    empty = VerdictSummary.from_rows([], window=10)
    assert render_stats_summary(empty, filtered=True) == EMPTY_FILTERED_STATS


async def test_stats_tab_filters_by_agent_and_lists_the_agents() -> None:
    engine = FakeEngine()
    await engine.evaluate(
        WorkItemContext(title="approve a", question="q?", source=SourceRef(agent="backlog-runner"))
    )
    await engine.evaluate(
        WorkItemContext(title="escalate b", question="q?", source=SourceRef(agent="manual"))
    )
    with gr.Blocks():
        load_stats, _inputs, _view = _stats_tab(lambda: engine)
    agents, summary, _agreement, ids, rows = await load_stats("backlog-runner", "Last 24 hours")
    assert agents["choices"] == [ALL_AGENTS, "backlog-runner", "manual"]
    assert len(ids) == 1 and rows[0][3] == "APPROVED" and "0% to a human" in summary

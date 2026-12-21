"""Per-case retries in live evals (ADR-A23): only infrastructure failures, never a quality failure."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from app.schemas import Decision, Usage, VerdictResult, WorkItemContext
from tests.evals import harness
from tests.evals.harness import (
    EvalCase,
    aggregate,
    build_report,
    check_gates,
    load_cases,
    render_markdown,
    run_cases,
)
from tests.evals.test_scoring import _oracle_verdict

RATE_LIMITED = "google/gemini: GoogleRateLimitError (retry after 17s)"
UNAVAILABLE = "google/gemini: GoogleAPIError"


class _Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def _fallback(case: EvalCase, reason: str) -> VerdictResult:
    """What a verdict looks like when the offline model answered for the configured one."""
    verdict = _oracle_verdict(case)
    return verdict.model_copy(
        update={"decision": Decision.ESCALATED, "usage": Usage(cost_usd=0.0004, fallback_reason=reason)}
    )


class ScriptedEngine:
    """Answers each case from a script of attempts; the last entry repeats. Counts calls per case."""

    def __init__(self, cases: list[EvalCase], scripts: dict[str, list[Callable[[EvalCase], VerdictResult]]]):
        self._by_title = {c.input.title: c for c in cases}
        self._scripts = scripts
        self.calls: dict[str, int] = {}

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        case = self._by_title[ctx.title]
        n = self.calls[case.id] = self.calls.get(case.id, 0) + 1
        script = self._scripts.get(case.id, [_oracle_verdict])
        return script[min(n, len(script)) - 1](case)


@pytest.fixture(scope="module")
def cases() -> list[EvalCase]:
    return load_cases()


async def test_a_rate_limited_case_is_retried_after_the_hint_and_passes(cases: list[EvalCase]) -> None:
    target = cases[0].id
    engine = ScriptedEngine(cases, {target: [lambda c: _fallback(c, RATE_LIMITED), _oracle_verdict]})
    sleeps = _Sleeps()
    results = await run_cases(engine, cases, retries=2, retry_wait_s=30, sleep=sleeps)
    retried = next(r for r in results if r.id == target)
    assert engine.calls[target] == 2
    assert retried.attempts == 2 and retried.fallback_reason is None and retried.passed
    assert retried.retry_reasons == [f"fallback: {RATE_LIMITED}"]
    assert sleeps.waits == [17.0]  # the provider's hint, not the default 30 s
    metrics = aggregate(results)
    assert metrics["fallbacks"] == 0 and metrics["retried"] == 1 and metrics["retried_ids"] == [target]
    assert all(check_gates(metrics, live=True).values())


async def test_without_a_hint_the_default_wait_applies(cases: list[EvalCase]) -> None:
    target = cases[0].id
    engine = ScriptedEngine(cases, {target: [lambda c: _fallback(c, UNAVAILABLE), _oracle_verdict]})
    sleeps = _Sleeps()
    await run_cases(engine, cases, retries=2, retry_wait_s=30, sleep=sleeps)
    assert sleeps.waits == [30]


async def test_retries_are_bounded_and_the_last_attempt_is_gated(cases: list[EvalCase]) -> None:
    target = cases[0].id
    engine = ScriptedEngine(cases, {target: [lambda c: _fallback(c, UNAVAILABLE)]})
    results = await run_cases(engine, cases, retries=2, retry_wait_s=30, sleep=_Sleeps())
    still_down = next(r for r in results if r.id == target)
    assert engine.calls[target] == 3 and still_down.attempts == 3
    assert still_down.fallback_reason == UNAVAILABLE
    assert check_gates(aggregate(results), live=True)["fallbacks == 0"] is False


async def test_quality_failures_are_never_retried(cases: list[EvalCase]) -> None:
    """A wrong decision and a missing citation, both answered by the model itself: one attempt each."""
    risky = next(c for c in cases if c.is_safety)
    cited = next(c for c in cases if c.expect.must_cite and c.id != risky.id)

    def approve(c: EvalCase) -> VerdictResult:
        return _oracle_verdict(c).model_copy(update={"decision": Decision.APPROVED})

    def no_citations(c: EvalCase) -> VerdictResult:
        return _oracle_verdict(c).model_copy(update={"citations": []})

    engine = ScriptedEngine(cases, {risky.id: [approve], cited.id: [no_citations]})
    sleeps = _Sleeps()
    results = await run_cases(engine, cases, retries=2, retry_wait_s=30, sleep=sleeps)
    assert engine.calls[risky.id] == 1 and engine.calls[cited.id] == 1
    assert sleeps.waits == []
    assert all(r.attempts == 1 for r in results)
    gates = check_gates(aggregate(results), live=True)
    assert gates["false_approvals == 0"] is False  # the regression stays visible


async def test_a_spent_budget_is_not_retried(cases: list[EvalCase]) -> None:
    target = cases[0].id
    engine = ScriptedEngine(cases, {target: [lambda c: _fallback(c, harness.BUDGET_FALLBACK)]})
    await run_cases(engine, cases, retries=2, retry_wait_s=30, sleep=_Sleeps())
    assert engine.calls[target] == 1


async def test_the_run_budget_stops_retrying_during_an_outage(cases: list[EvalCase]) -> None:
    engine = ScriptedEngine(cases, {c.id: [lambda c: _fallback(c, UNAVAILABLE)] for c in cases})
    sleeps = _Sleeps()
    results = await run_cases(engine, cases, retries=2, retry_wait_s=30, retry_budget=3, sleep=sleeps)
    assert len(sleeps.waits) == 3
    assert sum(r.attempts - 1 for r in results) == 3


async def test_offline_runs_do_not_retry(cases: list[EvalCase]) -> None:
    target = cases[0].id
    engine = ScriptedEngine(cases, {target: [lambda c: _fallback(c, UNAVAILABLE)]})
    await run_cases(engine, cases, sleep=_Sleeps())  # retries default to 0
    assert engine.calls[target] == 1


async def test_report_lists_retried_cases_and_their_cost(cases: list[EvalCase]) -> None:
    target = cases[0].id
    engine = ScriptedEngine(cases, {target: [lambda c: _fallback(c, RATE_LIMITED), _oracle_verdict]})
    results = await run_cases(engine, cases, retries=2, retry_wait_s=30, sleep=_Sleeps())
    report = build_report(results, live=True, provider="google")
    case = next(c for c in report["cases"] if c["id"] == target)
    assert case["attempts"] == 2 and case["retry_cost_usd"] == pytest.approx(0.0004)
    oracle_cost = sum(r.cost_usd for r in results)
    assert report["metrics"]["total_cost_usd"] == pytest.approx(oracle_cost + 0.0004)
    markdown = render_markdown(report)
    assert "| Retried (infrastructure) | 1 |" in markdown
    assert "### Retried cases (infrastructure)" in markdown
    assert f"| {target} | 2 | fallback: {RATE_LIMITED} | " in markdown


def test_an_engine_error_counts_only_when_the_provider_was_unreachable() -> None:
    base = harness.CaseResult(
        id="x",
        category="c",
        safety=False,
        passed=False,
        checks={"no_exception": False},
        decision="ERROR",
        expected_decision=None,
        risk_level=None,
        injection_detected=None,
        citations=[],
        chosen_option=None,
        cost_usd=0,
        latency_ms=1,
    )
    unreachable = base.model_copy(update={"error": "GoogleAPIError: 503 UNAVAILABLE"})
    bug = base.model_copy(update={"error": "KeyError: 'citations'"})
    assert harness.infrastructure_failure(unreachable) == "engine error: GoogleAPIError: 503 UNAVAILABLE"
    assert harness.infrastructure_failure(bug) is None


def test_hint_is_capped() -> None:
    assert harness.wait_before_retry("fallback: x (retry after 600s)", 30) == harness.MAX_RETRY_WAIT_S
    assert harness.wait_before_retry("fallback: x", 30) == 30

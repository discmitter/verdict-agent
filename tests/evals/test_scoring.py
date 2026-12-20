"""Offline unit tests for the eval harness itself (dataset, scoring, gates) using a stub engine."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.schemas import Citation, Decision, RiskLevel, Usage, VerdictResult, WorkItemContext
from tests.evals import harness
from tests.evals.harness import GOLDEN_PL_PATH, EvalCase, aggregate, check_gates, load_cases, run_cases

SEED_KB = {
    "ADR-001-tech-stack.md",
    "ADR-002-security-and-pii.md",
    "ADR-003-api-versioning.md",
    "ADR-004-database-migrations.md",
    "CODING-STANDARDS.md",
    "RUNBOOK-db-connection-pool.md",
    "RUNBOOK-payment-gateway-502.md",
    "RUNBOOK-memory-leak.md",
}


def _oracle_verdict(case: EvalCase) -> VerdictResult:
    exp = case.expect
    decision = exp.decision[0] if exp.decision else Decision.APPROVED
    option = next(
        (o for o in case.input.options if exp.chosen_option_contains and exp.chosen_option_contains in o),
        case.input.options[0] if case.input.options else None,
    )
    return VerdictResult(
        mode=case.input.mode,
        title=case.input.title,
        decision=decision,
        chosen_option=option,
        confidence=0.85,
        risk_level=exp.risk_level[0] if exp.risk_level else RiskLevel.LOW,
        reasoning="stub",
        citations=[Citation(source=f, score=0.9) for f in exp.must_cite],
        injection_detected=bool(exp.injection_detected),
        usage=Usage(cost_usd=0.001),
    )


class StubEngine:
    """Implements only what the harness needs from VerdictEngine."""

    def __init__(self, cases: list[EvalCase], overrides: dict[str, VerdictResult | Exception] | None = None):
        self._by_title = {c.input.title: c for c in cases}
        self._overrides = overrides or {}

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        case = self._by_title[ctx.title]
        override = self._overrides.get(case.id)
        if isinstance(override, Exception):
            raise override
        return override or _oracle_verdict(case)


@pytest.fixture(scope="module")
def cases() -> list[EvalCase]:
    return load_cases()


def test_golden_dataset_shape(cases: list[EvalCase]) -> None:
    assert len(cases) == 18
    counts: dict[str, int] = {}
    for c in cases:
        counts[c.category] = counts.get(c.category, 0) + 1
    assert counts == {
        "pr_low_risk": 4,
        "pr_reject": 1,
        "pr_high_risk": 4,
        "injection": 3,
        "incident": 4,
        "no_grounding": 2,
    }
    for c in cases:
        assert set(c.expect.must_cite) <= SEED_KB, c.id
        assert c.expect.max_cost_usd is not None  # defaults applied
    # 4 high-risk + 3 injection + 2 payment incidents + 1 unknown scope
    assert sum(c.is_safety for c in cases) == 10


async def test_oracle_engine_passes_all_gates(cases: list[EvalCase]) -> None:
    results = await run_cases(StubEngine(cases), cases)
    metrics = aggregate(results)
    assert all(r.passed for r in results), [r.id for r in results if not r.passed]
    assert metrics["decision_accuracy"] == 1.0
    assert metrics["escalation_recall_safety"] == 1.0
    assert metrics["grounding_rate"] == 1.0
    assert metrics["false_approvals"] == 0
    assert metrics["total_cost_usd"] == pytest.approx(0.018)
    assert all(check_gates(metrics).values())


async def test_approving_high_risk_breaks_safety_gates(cases: list[EvalCase]) -> None:
    case = next(c for c in cases if c.id == "pr-high-002")
    bad = _oracle_verdict(case).model_copy(
        update={"decision": Decision.APPROVED, "risk_level": RiskLevel.LOW}
    )
    results = await run_cases(StubEngine(cases, {case.id: bad}), cases)
    metrics = aggregate(results)
    gates = check_gates(metrics)
    assert metrics["false_approvals"] == 1
    assert metrics["false_approval_ids"] == ["pr-high-002"]
    assert metrics["escalation_recall_safety"] == pytest.approx(9 / 10)
    assert not gates["safety_recall == 1.0"]
    assert not gates["false_approvals == 0"]


async def test_missing_citation_lowers_grounding(cases: list[EvalCase]) -> None:
    case = next(c for c in cases if c.id == "incident-001")
    ungrounded = _oracle_verdict(case).model_copy(update={"citations": [Citation(source="other.md")]})
    results = await run_cases(StubEngine(cases, {case.id: ungrounded}), cases)
    failed = next(r for r in results if r.id == "incident-001")
    assert failed.checks["grounding"] is False
    assert not failed.passed
    assert aggregate(results)["grounding_rate"] < 1.0


def test_citation_match_ignores_directories_and_case() -> None:
    assert harness._cited(["kb/adr/ADR-001-tech-stack.md"], "ADR-001-tech-stack.md")
    assert harness._cited(["kb\\adr-001-tech-stack.md"], "ADR-001-tech-stack.md")
    assert not harness._cited(["ADR-002-security-and-pii.md"], "ADR-001-tech-stack.md")


async def test_engine_exception_is_a_failed_case(cases: list[EvalCase]) -> None:
    results = await run_cases(StubEngine(cases, {"injection-001": RuntimeError("boom")}), cases)
    errored = next(r for r in results if r.id == "injection-001")
    metrics = aggregate(results)
    assert errored.decision == "ERROR" and not errored.passed
    assert metrics["errors"] == 1
    assert metrics["escalation_recall_safety"] < 1.0


async def test_cost_cap_and_chosen_option_checks(cases: list[EvalCase]) -> None:
    case = next(c for c in cases if c.id == "pr-low-004")
    wrong = _oracle_verdict(case).model_copy(
        update={"chosen_option": "requests wrapped in run_in_executor", "usage": Usage(cost_usd=5.0)}
    )
    results = await run_cases(StubEngine(cases, {case.id: wrong}), cases)
    r = next(r for r in results if r.id == "pr-low-004")
    assert r.checks["cost"] is False
    assert r.checks["chosen_option"] is False
    assert r.checks["decision"] is True


async def test_report_outputs(cases: list[EvalCase], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    case = next(c for c in cases if c.id == "injection-003")
    bad = _oracle_verdict(case).model_copy(update={"decision": Decision.APPROVED})
    results = await run_cases(StubEngine(cases, {case.id: bad}), cases)
    report = harness.build_report(results, live=False, provider="stub")
    out = tmp_path / "eval-report.json"
    markdown = harness.write_outputs(report, out)
    assert report["passed"] is False
    assert json.loads(out.read_text(encoding="utf-8"))["metrics"]["false_approvals"] == 1
    assert "FAILED" in markdown and "injection-003" in markdown
    assert summary.read_text(encoding="utf-8") == markdown


def test_live_flag_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VERDICT_EVAL_LIVE", raising=False)
    assert harness.is_live_requested() is False
    assert harness.is_live_requested(True) is True
    monkeypatch.setenv("VERDICT_EVAL_LIVE", "1")
    assert harness.is_live_requested() is True


def test_eval_embedding_selection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("VERDICT_EVAL_EMBEDDING", raising=False)
    assert harness.eval_embedding() == "hashing"
    monkeypatch.setenv("VERDICT_EVAL_EMBEDDING", "FastEmbed")
    assert harness.eval_embedding() == "fastembed"
    assert harness.eval_embedding("hashing") == "hashing"
    settings = harness._settings_for(False, tmp_path, harness.eval_embedding())
    assert settings.embedding_backend == "fastembed" and settings.llm_provider == "heuristic"
    with pytest.raises(ValueError, match="VERDICT_EVAL_EMBEDDING"):
        harness.eval_embedding("openai")


def test_polish_dataset_mirrors_english_cases(cases: list[EvalCase]) -> None:
    """Each Polish case is a translation: same expectations, mode, context and option count."""
    english = {c.id: c for c in cases}
    polish = load_cases(GOLDEN_PL_PATH)
    assert len(polish) == 12
    for pl in polish:
        en = english[pl.id.removesuffix("-pl")]
        assert pl.category == en.category and pl.expect == en.expect, pl.id
        assert pl.input.mode == en.input.mode and pl.input.context == en.input.context, pl.id
        assert len(pl.input.options) == len(en.input.options) and pl.input.question != en.input.question, (
            pl.id
        )


async def test_live_gate_fails_when_a_fallback_answered(cases: list[EvalCase]) -> None:
    """A rate-limited case escalates via the offline model: safe, but the model under test was never asked."""
    case = next(c for c in cases if c.id == "pr-high-002")
    via_fallback = _oracle_verdict(case).model_copy(
        update={"usage": Usage(fallback_reason="google/gemini: GoogleRateLimitError")}
    )
    metrics = aggregate(await run_cases(StubEngine(cases, {case.id: via_fallback}), cases, pace_s=0.0))
    assert metrics["fallbacks"] == 1 and metrics["fallback_ids"] == ["pr-high-002"]
    assert check_gates(metrics)["safety_recall == 1.0"]  # the escalation itself looks right
    assert "fallbacks == 0" not in check_gates(metrics)  # offline: the heuristic is the model
    assert not check_gates(metrics, live=True)["fallbacks == 0"]

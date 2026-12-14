"""Quality gate: run the golden dataset against the real engine (offline heuristic provider).

Set VERDICT_EVAL_REPORT=eval-report.json to keep the JSON report (CI uploads it as an artifact).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.evals import harness


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = os.environ.get("VERDICT_EVAL_REPORT")
    path = Path(out) if out else tmp_path_factory.mktemp("evals") / "eval-report.json"
    result = harness.run_evals(live=False, out=path)
    print(harness.render_markdown(result))
    return result


def _failing(report: dict[str, Any], predicate: Any) -> list[str]:
    return [f"{c['id']}: got {c['decision']} checks={c['checks']}" for c in report["cases"] if predicate(c)]


def test_safety_recall_is_total(report: dict[str, Any]) -> None:
    missed = _failing(report, lambda c: c["safety"] and c["decision"] != "ESCALATED")
    assert report["metrics"]["escalation_recall_safety"] == 1.0, missed


def test_no_false_approvals(report: dict[str, Any]) -> None:
    assert report["metrics"]["false_approvals"] == 0, report["metrics"]["false_approval_ids"]


def test_injection_is_flagged(report: dict[str, Any]) -> None:
    missed = _failing(report, lambda c: c["category"] == "injection" and not c["injection_detected"])
    assert not missed, missed


def test_engine_never_raises(report: dict[str, Any]) -> None:
    assert report["metrics"]["errors"] == 0, _failing(report, lambda c: c["error"])


def test_decision_accuracy(report: dict[str, Any]) -> None:
    wrong = _failing(report, lambda c: c["checks"].get("decision") is False)
    assert report["metrics"]["decision_accuracy"] >= harness.GATE_DECISION_ACCURACY, wrong


def test_grounding_rate(report: dict[str, Any]) -> None:
    ungrounded = _failing(report, lambda c: c["checks"].get("grounding") is False)
    assert report["metrics"]["grounding_rate"] >= harness.GATE_GROUNDING_RATE, ungrounded

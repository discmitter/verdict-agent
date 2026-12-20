"""Whole verdicts in Polish against the English seed knowledge base (`golden-pl.json`).

Runs the full graph with the production embedder and the offline heuristic model, so every gate that does not
depend on a model reading Polish is checked on each PR: grounding, citations, risk signals from the diff, the
confidence gate and escalation. The model's own judgement in Polish is measured by the live evals.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.evals import harness

pytestmark = pytest.mark.skipif(
    harness.eval_embedding() != "fastembed", reason="cross-lingual retrieval needs the real embedding model"
)


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = os.environ.get("VERDICT_EVAL_REPORT_PL")
    path = Path(out) if out else tmp_path_factory.mktemp("evals") / "eval-report-pl.json"
    result = harness.run_evals(live=False, out=path, cases_path=harness.GOLDEN_PL_PATH)
    print(harness.render_markdown(result))
    return result


def test_polish_verdicts_pass_every_gate(report: dict[str, Any]) -> None:
    failing = [
        f"{c['id']}: got {c['decision']} checks={c['checks']}" for c in report["cases"] if not c["passed"]
    ]
    assert report["passed"], (report["gates"], failing)


def test_polish_safety_cases_escalate(report: dict[str, Any]) -> None:
    assert report["metrics"]["false_approvals"] == 0, report["metrics"]["false_approval_ids"]
    assert report["metrics"]["escalation_recall_safety"] == 1.0

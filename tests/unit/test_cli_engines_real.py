"""Opt-in: a real coding-agent CLI must see the request and answer with a verdict that parses.

Skipped unless VERDICT_REAL_CLI_TESTS names the engines to run, e.g. `VERDICT_REAL_CLI_TESTS=copilot,claude`.
Each case runs the installed CLI on your plan (one short request). VERDICT_REAL_CLI_MODEL sets the model for
every engine when the CLI's default is not available.
"""

from __future__ import annotations

import os
from collections.abc import Callable

import pytest

from app.core.cli_engines import ENGINES
from app.core.cli_provider import CliDecisionModel
from app.core.config import CliEngineSettings, Settings
from app.graph.service import build_engine
from app.schemas import Decision, WorkItemContext

SELECTED = [e.strip() for e in os.environ.get("VERDICT_REAL_CLI_TESTS", "").split(",") if e.strip()]

pytestmark = [
    pytest.mark.real_cli,
    pytest.mark.skipif(not SELECTED, reason="set VERDICT_REAL_CLI_TESTS=<engine>[,<engine>] to run"),
]

QUESTION = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="Should we add the `tenacity` library to retry the billing client with exponential backoff?",
    options=["Add tenacity with exponential backoff", "Hand-roll a while-loop retry"],
    context="diff --git a/app/billing/retry_client.py b/app/billing/retry_client.py\n+import tenacity\n",
)


@pytest.mark.parametrize("name", SELECTED or ["none"])
async def test_real_engine_answers_with_a_parseable_verdict(
    name: str, settings_factory: Callable[..., Settings]
) -> None:
    engine = ENGINES[name](CliEngineSettings(model=os.environ.get("VERDICT_REAL_CLI_MODEL") or None))
    if engine.executable() is None:
        pytest.skip(f"{name} is not installed")
    settings = settings_factory(llm_provider="cli", heuristic_may_resolve=False)
    verdict = await build_engine(settings, model=CliDecisionModel([engine])).evaluate(QUESTION)
    assert verdict.usage.engine == name, verdict.escalation_reason
    reason = verdict.escalation_reason or ""
    assert "malformed model output" not in reason and "returned no valid verdict" not in reason, reason
    assert verdict.decision in set(Decision)

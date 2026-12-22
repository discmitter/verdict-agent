"""ADR-A30: a CLI engine that crashes, times out or gives no valid verdict hands over to the next one."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from app.core.cli_engines import ClaudeCodeEngine, GeminiCliEngine, ProcessResult
from app.core.cli_provider import CliDecisionModel
from app.core.config import CliEngineSettings, Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import add_usage
from app.graph.service import GraphVerdictEngine, build_engine
from app.schemas import Decision, Usage
from tests.unit.test_cli_provider import GOOD, INSTALLED, TENACITY, claude_json

GEMINI_OK = json.dumps({"response": GOOD})
CLAUDE_LIMIT = claude_json("Claude AI usage limit reached|1767225600", is_error=True)
CRASH = ProcessResult(2, "", "fatal: something broke at /home/me/secret-path")
TIMEOUT = "timeout"  # the runner raises TimeoutError, as run_process does after killing the process tree
HANG = "hang"  # the runner sleeps past the deadline


class ScriptedRunner:
    """One scripted outcome per call: stdout of a successful run, a ProcessResult, TIMEOUT or HANG."""

    def __init__(self, *outcomes: str | ProcessResult) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[list[str]] = []

    async def __call__(
        self, argv: Sequence[str], stdin: str, timeout_s: float, cwd: str, env: Mapping[str, str]
    ) -> ProcessResult:
        self.calls.append(list(argv))
        outcome = self.outcomes[len(self.calls) - 1]
        if outcome == TIMEOUT:
            raise TimeoutError
        if outcome == HANG:
            await asyncio.sleep(30)
        return outcome if isinstance(outcome, ProcessResult) else ProcessResult(0, str(outcome), "")


def _engines(
    settings_factory: Callable[..., Settings],
    runner: ScriptedRunner,
    *,
    deadline_s: float = 60.0,
    offline: bool = True,
) -> GraphVerdictEngine:
    settings = settings_factory(llm_provider="cli", heuristic_may_resolve=False)
    model = CliDecisionModel(
        [ClaudeCodeEngine(INSTALLED), GeminiCliEngine(CliEngineSettings(command=sys.executable))],
        runner=runner,
        offline_fallback=HeuristicDecisionModel() if offline else None,
        timeout_s=30.0,
        deadline_s=deadline_s,
        environ={"PATH": "/usr/bin"},
    )
    return build_engine(settings, model=model)


def _decide_detail(v: Any) -> str:
    return str(next(s for s in v.trace if s.node == "decide").detail)


async def test_a_crashed_engine_hands_over_to_the_next_allowed_one(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = ScriptedRunner(CRASH, GEMINI_OK)
    v = await _engines(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.APPROVED and v.usage.engine == "gemini"
    assert v.usage.engine_failures == ["cli/claude: exited with code 2"]
    assert v.usage.limit_reached == [] and v.usage.fallback_reason is None
    assert "handed over to gemini after cli/claude: exited with code 2" in _decide_detail(v)
    assert "secret-path" not in v.model_dump_json()


async def test_a_timed_out_engine_hands_over_even_without_fallback(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = ScriptedRunner(TIMEOUT, GEMINI_OK)
    v = await _engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allow_fallback": False})
    )
    assert v.decision == Decision.APPROVED and v.usage.engine == "gemini"  # an allowed engine, not a fallback
    assert v.usage.engine_failures == ["cli/claude: timed out after 30s; the process was killed"]


async def test_malformed_output_hands_over_after_the_engines_own_retry(
    settings_factory: Callable[..., Settings],
) -> None:
    prose = claude_json("I would approve this.")
    runner = ScriptedRunner(prose, prose, GEMINI_OK)
    v = await _engines(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.APPROVED and v.usage.engine == "gemini"
    assert len(runner.calls) == 3  # claude, claude's retry, gemini
    [failure] = v.usage.engine_failures
    assert failure.startswith("cli/claude: claude returned no valid verdict after one retry")


async def test_every_engine_crashed_lists_each_failure(settings_factory: Callable[..., Settings]) -> None:
    runner = ScriptedRunner(CRASH, TIMEOUT)
    v = await _engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allow_fallback": False})
    )
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == (
        "cli/claude: exited with code 2; cli/gemini: timed out after 30s; the process was killed; "
        "the request disallows fallback"
    )


async def test_every_engine_crashed_falls_back_when_allowed(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = ScriptedRunner(CRASH, CRASH)
    v = await _engines(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED and v.usage.provider == "heuristic"
    assert v.usage.fallback_reason == "cli/claude: exited with code 2; cli/gemini: exited with code 2"
    assert v.usage.engine_failures == ["cli/claude: exited with code 2", "cli/gemini: exited with code 2"]


async def test_malformed_output_everywhere_escalates_and_never_falls_back(
    settings_factory: Callable[..., Settings],
) -> None:
    prose = claude_json("I would approve this.")
    runner = ScriptedRunner(prose, prose, "not json", "not json")
    v = await _engines(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED and v.usage.fallback_reason is None
    assert v.escalation_reason is not None
    assert v.escalation_reason.startswith("malformed model output: claude returned no valid verdict")
    assert "; gemini returned no valid verdict after one retry" in v.escalation_reason


async def test_a_crash_after_an_exhausted_plan_names_both(settings_factory: Callable[..., Settings]) -> None:
    runner = ScriptedRunner(CLAUDE_LIMIT, CRASH)
    v = await _engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allow_fallback": False})
    )
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == (
        "cli/claude: the subscription's usage limit is reached (resets at 2026-01-01T00:00Z); "
        "cli/gemini: exited with code 2; the request disallows fallback"
    )
    assert [h.engine for h in v.usage.limit_reached] == ["claude"]  # limits stay in limit_reached only


async def test_the_deadline_bounds_the_handover(settings_factory: Callable[..., Settings]) -> None:
    runner = ScriptedRunner(CRASH, HANG)
    v = await _engines(settings_factory, runner, deadline_s=0.3).evaluate(
        TENACITY.model_copy(update={"allow_fallback": False})
    )
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == (
        "cli/claude: exited with code 2; cli/gemini: deadline of 0.3s exceeded; the process was killed; "
        "the request disallows fallback"
    )


async def test_an_engine_outside_allowed_engines_is_never_tried(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = ScriptedRunner(CRASH, GEMINI_OK)
    v = await _engines(settings_factory, runner, offline=False).evaluate(
        TENACITY.model_copy(update={"allowed_engines": ["claude"]})
    )
    assert v.decision == Decision.ESCALATED and len(runner.calls) == 1
    assert v.escalation_reason == "cli/claude: exited with code 2; no fallback provider is configured"


def test_engine_failures_add_up_across_usages() -> None:
    a = Usage(engine_failures=["cli/claude: exited with code 2"])
    b = Usage(engine_failures=["cli/gemini: exited with code 1"])
    assert add_usage(a, b).engine_failures == [*a.engine_failures, *b.engine_failures]
    assert Usage().model_dump()["engine_failures"] == []

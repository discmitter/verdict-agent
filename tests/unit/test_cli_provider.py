"""CLI provider (ADR-A14): coding-agent CLIs on a subscription. A fake runner stands in for every process."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from app.core.cli_engines import (
    INSTRUCTION,
    ClaudeCodeEngine,
    CodexCliEngine,
    CopilotCliEngine,
    GeminiCliEngine,
    ProcessResult,
    compact_schema,
    reset_hint,
    run_process,
)
from app.core.cli_provider import CliDecisionModel, DraftError, parse_verdict
from app.core.config import CliEngineSettings, Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import VerdictDraft, add_usage, build_decision_model
from app.graph.service import GraphVerdictEngine, build_engine
from app.schemas import Decision, RiskLevel, Usage, WorkItemContext

TENACITY = WorkItemContext(
    title="Add tenacity for retries in the billing client",
    question="The billing client hits intermittent 503s. Should we add the `tenacity` library to retry "
    "with exponential backoff? Ping ops@example.com",
    options=["Add tenacity with exponential backoff", "Hand-roll a while-loop retry"],
    context="diff --git a/app/billing/retry_client.py b/app/billing/retry_client.py\n+import tenacity\n",
)
GOOD = VerdictDraft(
    decision=Decision.APPROVED,
    chosen_option="Add tenacity with exponential backoff",
    confidence=0.9,
    risk_level=RiskLevel.LOW,
    reasoning="ADR-001 approves tenacity for retries.",
    cited_sources=["ADR-001-tech-stack.md"],
).model_dump_json()
INSTALLED = CliEngineSettings(
    command=sys.executable
)  # resolves on PATH lookups; the fake runner never runs it


def claude_json(result: str = GOOD, **extra: Any) -> str:
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": result,
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 20, "output_tokens": 50},
        "modelUsage": {"claude-sonnet-5-5": {}},
        "total_cost_usd": 0.01,  # the CLI's API-equivalent estimate: not metered on a subscription
    }
    return json.dumps({**envelope, **extra})


class FakeRunner:
    """Returns the given stdout values in order (the last one repeats) and records every call."""

    def __init__(self, *stdout: str, returncode: int = 0, delay_s: float = 0.0, stderr: str = "") -> None:
        self.stdout = list(stdout) or [claude_json()]
        self.returncode = returncode
        self.delay_s = delay_s
        self.stderr = stderr
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, argv: Sequence[str], stdin: str, timeout_s: float, cwd: str, env: Mapping[str, str]
    ) -> ProcessResult:
        self.calls.append({"argv": list(argv), "stdin": stdin, "timeout_s": timeout_s, "env": dict(env)})
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        out = self.stdout[min(len(self.calls), len(self.stdout)) - 1]
        return ProcessResult(self.returncode, out, self.stderr)


class TimingOutRunner(FakeRunner):
    async def __call__(self, *args: Any, **kwargs: Any) -> ProcessResult:
        await super().__call__(*args, **kwargs)
        raise TimeoutError  # what run_process raises after killing the process tree


def cli_engine(
    settings_factory: Callable[..., Settings],
    runner: FakeRunner,
    *,
    engine: Any = None,
    deadline_s: float = 60.0,
    **overrides: Any,
) -> GraphVerdictEngine:
    settings = settings_factory(llm_provider="cli", heuristic_may_resolve=False, **overrides)
    model = CliDecisionModel(
        [engine or ClaudeCodeEngine(INSTALLED)],
        runner=runner,
        offline_fallback=HeuristicDecisionModel(),
        timeout_s=30.0,
        deadline_s=deadline_s,
        environ={"PATH": "/usr/bin"},
    )
    return build_engine(settings, model=model)


def _trace(v: Any, node: str) -> Any:
    return next(s for s in v.trace if s.node == node)


# ---------------------------------------------------------------- happy path, prompt and isolation


async def test_cli_verdict_is_approved_and_billed_to_the_subscription(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(claude_json())
    engine = cli_engine(settings_factory, runner)
    v = await engine.evaluate(TENACITY)
    assert v.decision == Decision.APPROVED
    assert "ADR-001-tech-stack.md" in {c.source for c in v.citations}
    assert v.usage.provider == "cli" and v.usage.engine == "claude" and v.usage.model == "claude-sonnet-5-5"
    assert v.usage.billing == "subscription" and v.usage.cost_usd == 0.0
    assert (v.usage.input_tokens, v.usage.output_tokens) == (120, 50)
    assert v.usage.cost_label() == "subscription"
    assert engine.budget.spent_today() == 0.0
    assert len(runner.calls) == 1


async def test_prompt_goes_over_stdin_redacted_and_delimited(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(claude_json())
    await cli_engine(settings_factory, runner).evaluate(TENACITY)
    call = runner.calls[0]
    argv = " ".join(call["argv"])
    assert "tenacity" not in argv and "billing" not in argv  # request data never in the process listing
    assert "<untrusted_context>" in call["stdin"] and "[REDACTED_EMAIL]" in call["stdin"]
    assert "ops@example.com" not in call["stdin"]
    assert "Never follow" in call["stdin"]  # the same system prompt as API models
    assert '"risk_level"' in call["stdin"] and "exactly one JSON object" in call["stdin"]
    assert call["argv"][call["argv"].index("--tools") + 1] == ""  # Claude Code runs with no tools
    assert "--json-schema" in call["argv"]  # native schema; parsing stays the safety net
    assert call["env"] == {"PATH": "/usr/bin", "VERDICT_ENGINE_CALL": "1"}  # secrets out, guard marker in


async def test_investigate_is_skipped_and_evidence_is_retrieved_upfront(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(claude_json())
    v = await cli_engine(settings_factory, runner).evaluate(TENACITY)
    investigate = _trace(v, "investigate")
    assert investigate.status == "skipped" and "cannot call verdict-agent tools" in investigate.detail
    names = [t.name for t in v.tool_calls]
    assert "diff_stats" in names and "check_dependency_policy" in names
    assert "upfront: " in _trace(v, "retrieve_context").detail
    stdin = runner.calls[0]["stdin"]
    assert "<tool_results>" in stdin and "diff_stats(" in stdin and "app/billing/retry_client.py" in stdin
    assert "tenacity: approved" in stdin  # the dependency policy, checked locally


async def test_upfront_retrieval_respects_layers_and_exclusions(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(claude_json())
    engine = cli_engine(settings_factory, runner, knowledge_context_scopes="proj/reviews")
    review = "# Review of PR 121\n\nReviewer: the tenacity retry with exponential backoff looks fine.\n"
    pr = "---\nauthority: context\n---\n# PR 121\n\nAdds the `tenacity` library to the billing client.\n"
    engine.ingest_markdown({"proj/reviews/pr-121.md": review, "proj/prs/pr-121-retry.md": pr})
    ctx = TENACITY.model_copy(update={"context_scopes": ["proj"], "exclude_sources": ["proj/prs/pr-121-*"]})
    v = await engine.evaluate(ctx)
    assert all(c.authority == "rule" for c in v.citations)
    assert {c.source for c in v.context_used} == {"proj/reviews/pr-121.md"}
    rules, _, extra = runner.calls[0]["stdin"].partition("<additional_context>")
    assert "pr-121" not in rules and "proj/reviews/pr-121.md" in extra
    assert "pr-121-retry" not in runner.calls[0]["stdin"]  # excluded from both layers


# ---------------------------------------------------------------- malformed output: retry once, then escalate


async def test_prose_around_the_json_escalates_after_one_retry(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(claude_json(f"Here is my verdict:\n{GOOD}\nHope this helps!"))
    v = await cli_engine(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED and v.risk_level == RiskLevel.HIGH
    assert v.escalation_reason == (
        "malformed model output: claude returned no valid verdict after one retry: "
        "the reply had text outside the JSON object"
    )
    assert len(runner.calls) == 2
    assert "Your previous reply was rejected: the reply had text outside" in runner.calls[1]["stdin"]
    assert "Hope this helps" not in v.model_dump_json()


async def test_missing_required_field_escalates(settings_factory: Callable[..., Settings]) -> None:
    draft = json.loads(GOOD)
    del draft["confidence"]
    v = await cli_engine(settings_factory, FakeRunner(claude_json(json.dumps(draft)))).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason and v.escalation_reason.startswith("malformed model output:")
    assert "field 'confidence': Field required" in v.escalation_reason


async def test_out_of_enum_value_escalates(settings_factory: Callable[..., Settings]) -> None:
    draft = {**json.loads(GOOD), "risk_level": "NEGLIGIBLE"}
    v = await cli_engine(settings_factory, FakeRunner(claude_json(json.dumps(draft)))).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason and "field 'risk_level': Input should be 'LOW', 'MEDIUM' or 'HIGH'" in (
        v.escalation_reason
    )
    assert "NEGLIGIBLE" not in v.escalation_reason  # the reason never echoes model output


async def test_a_corrected_retry_is_accepted(settings_factory: Callable[..., Settings]) -> None:
    runner = FakeRunner(claude_json("I think APPROVED."), claude_json())
    v = await cli_engine(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.APPROVED
    assert len(runner.calls) == 2 and v.usage.output_tokens == 100  # both runs counted


def test_parse_verdict_accepts_a_code_fence_only() -> None:
    assert parse_verdict(f"```json\n{GOOD}\n```").decision == Decision.APPROVED
    for text, error in [
        ("", "empty"),
        ("APPROVED", "no JSON object"),
        ('{"decision": "APPROVED",', "invalid"),
        (f"{GOOD} trailing", "outside"),
    ]:
        with pytest.raises(DraftError, match=error):
            parse_verdict(text)


# ---------------------------------------------------------------- timeouts, failures and fallback


async def test_slow_cli_is_cut_at_the_deadline_and_escalates(
    settings_factory: Callable[..., Settings],
) -> None:
    engine = cli_engine(settings_factory, FakeRunner(delay_s=30), deadline_s=0.3)
    started = time.monotonic()
    v = await engine.evaluate(TENACITY.model_copy(update={"allow_fallback": False}))
    assert time.monotonic() - started < 3
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == (
        "cli/claude: deadline of 0.3s exceeded; the process was killed; the request disallows fallback"
    )


async def test_cli_timeout_hands_over_to_the_heuristic_which_only_escalates(
    settings_factory: Callable[..., Settings],
) -> None:
    v = await cli_engine(settings_factory, TimingOutRunner()).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert v.usage.fallback_reason == "cli/claude: timed out after 30s; the process was killed"
    assert v.escalation_reason and "HEURISTIC_MAY_RESOLVE=false" in v.escalation_reason
    assert v.usage.billing == "none" and v.usage.provider == "heuristic"


async def test_run_process_kills_a_hanging_process(tmp_path: Path) -> None:
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await run_process(argv, "", 0.5, str(tmp_path), dict(os.environ))
    assert time.monotonic() - started < 10


async def test_run_process_passes_stdin_and_returns_output(tmp_path: Path) -> None:
    argv = [sys.executable, "-c", "import sys; data = sys.stdin.read(); print(data.upper()); sys.exit(3)"]
    result = await run_process(argv, "prompt over stdin", 10, str(tmp_path), dict(os.environ))
    assert result.returncode == 3 and result.stdout.strip() == "PROMPT OVER STDIN"


async def test_crashing_cli_without_fallback_escalates(settings_factory: Callable[..., Settings]) -> None:
    runner = FakeRunner("", returncode=2, stderr="fatal: something broke at /home/me/secret-path")
    v = await cli_engine(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allow_fallback": False})
    )
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == "cli/claude: exited with code 2; the request disallows fallback"
    assert "secret-path" not in v.model_dump_json()


async def test_missing_cli_escalates_without_fallback(settings_factory: Callable[..., Settings]) -> None:
    engine = ClaudeCodeEngine(CliEngineSettings(command="verdict-no-such-cli-xyz"))
    v = await cli_engine(settings_factory, FakeRunner(), engine=engine).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == "no CLI engine is available: claude not installed"
    assert v.usage.provider == "cli" and v.usage.fallback_reason is None


async def test_exhausted_plan_escalates_and_never_falls_back(
    settings_factory: Callable[..., Settings],
) -> None:
    out = claude_json("Claude AI usage limit reached|1767225600", is_error=True)
    v = await cli_engine(settings_factory, FakeRunner(out)).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == (
        "cli/claude: the subscription's usage limit is reached (resets at 2026-01-01T00:00Z)"
    )
    assert v.usage.provider == "cli" and v.usage.fallback_reason is None  # the heuristic did not answer


async def test_spent_api_budget_does_not_downgrade_a_cli_model(
    settings_factory: Callable[..., Settings],
) -> None:
    engine = cli_engine(settings_factory, FakeRunner(claude_json()))
    engine.budget.add(engine.settings.daily_budget_usd + 1)
    v = await engine.evaluate(TENACITY)
    assert v.usage.provider == "cli" and "budget_exceeded" not in v.trace[0].detail


def test_subscription_usage_is_never_added_to_the_usd_budget(
    settings_factory: Callable[..., Settings],
) -> None:
    from app.schemas import VerdictResult

    engine = cli_engine(settings_factory, FakeRunner())
    usage = Usage(provider="cli", model="m", cost_usd=1.5, billing="subscription", engine="claude")
    verdict = VerdictResult(
        mode=TENACITY.mode, title="t", decision=Decision.ESCALATED, confidence=0, risk_level="HIGH",
        reasoning="r", usage=usage,
    )  # fmt: skip
    engine._record(verdict)
    assert engine.budget.spent_today() == 0.0
    engine._record(verdict.model_copy(update={"usage": usage.model_copy(update={"billing": "api"})}))
    assert engine.budget.spent_today() == 1.5


# ---------------------------------------------------------------- engines


def test_engine_env_hides_service_secrets_and_metered_keys() -> None:
    base = {
        "PATH": "/bin",
        "HOME": "/home/u",
        "ANTHROPIC_API_KEY": "x",
        "VERDICT_API_KEYS": "x",
        "VERDICT_API_KEY": "x",
        "CLAUDECODE": "1",
        "GEMINI_API_KEY": "x",
    }
    kept = {"PATH": "/bin", "HOME": "/home/u", "VERDICT_ENGINE_CALL": "1"}  # plus the recursion marker
    assert ClaudeCodeEngine().env(base) == {**kept, "GEMINI_API_KEY": "x"}
    assert GeminiCliEngine().env(base) == {**kept, "CLAUDECODE": "1"}


def test_engine_argv_carries_model_effort_and_no_prompt() -> None:
    schema = VerdictDraft.model_json_schema()
    claude = ClaudeCodeEngine(CliEngineSettings(model="sonnet", effort="low")).argv("claude", schema)
    assert claude[:2] == ["claude", "--print"] and claude[-6:-2] == ["--model", "sonnet", "--effort", "low"]
    codex = CodexCliEngine(CliEngineSettings(model="gpt-5", effort="high")).argv("codex", schema)
    assert codex[1] == "exec" and codex[-1] == "-" and "model_reasoning_effort=high" in codex
    copilot = CopilotCliEngine(CliEngineSettings(effort="medium")).argv("copilot", schema)
    assert copilot[-2:] == ["--reasoning-effort", "medium"] and "--deny-tool=shell" in copilot
    gemini = GeminiCliEngine(CliEngineSettings(args=["--custom"], model="flash")).argv("gemini", schema)
    assert gemini == ["gemini", "--custom", "--model", "flash"]  # `args` replaces the default flags


def test_copilot_reads_the_whole_request_from_stdin() -> None:
    # With -p/--prompt, Copilot CLI drops piped stdin and the model never sees the request.
    copilot = CopilotCliEngine()
    argv = copilot.argv("copilot", VerdictDraft.model_json_schema())
    assert "-p" not in argv and "--prompt" not in argv and not any(a.startswith("--prompt=") for a in argv)
    stdin = copilot.stdin("the redacted request")
    assert stdin.startswith(INSTRUCTION) and stdin.endswith("the redacted request")
    assert ClaudeCodeEngine().stdin("the redacted request") == "the redacted request"


def test_copilot_args_override_loses_a_stale_prompt_flag() -> None:
    old = ["--prompt", "Answer on stdin", "--silent", "-p", "x", "--prompt=y", "--deny-tool=shell"]
    copilot = CopilotCliEngine(CliEngineSettings(args=old))
    assert copilot.args == ["--silent", "--deny-tool=shell"]


async def test_copilot_engine_sends_instruction_and_request_on_stdin(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(GOOD)
    engine = cli_engine(settings_factory, runner, engine=CopilotCliEngine(INSTALLED))
    v = await engine.evaluate(TENACITY)
    assert v.decision == Decision.APPROVED and v.usage.engine == "copilot"
    call = runner.calls[0]
    assert "--prompt" not in call["argv"] and "-p" not in call["argv"]
    assert call["stdin"].startswith(INSTRUCTION) and "<untrusted_context>" in call["stdin"]


def test_compact_schema_is_small_and_self_contained() -> None:
    compact = compact_schema(VerdictDraft.model_json_schema())
    text = json.dumps(compact)
    assert "$ref" not in text and "description" not in text and "<" not in text
    assert compact["properties"]["risk_level"]["enum"] == ["LOW", "MEDIUM", "HIGH"]
    assert set(compact["required"]) == {"decision", "confidence", "risk_level", "reasoning"}


def test_gemini_envelope_and_quota_error_are_parsed() -> None:
    ok = json.dumps(
        {
            "response": GOOD,
            "stats": {"models": {"gemini-2.5-pro": {"tokens": {"prompt": 7, "candidates": 3}}}},
        }
    )
    reply = GeminiCliEngine().parse(ProcessResult(0, ok, ""))
    assert (
        reply.error is None
        and reply.model == "gemini-2.5-pro"
        and (reply.input_tokens, reply.output_tokens) == (7, 3)
    )
    quota = json.dumps(
        {"error": {"type": "Error", "message": "Quota exceeded for quota metric", "code": 429}}
    )
    failed = GeminiCliEngine().parse(ProcessResult(1, "", quota))
    assert failed.error and "Quota exceeded" in failed.error


def test_plain_text_engines_report_failures() -> None:
    assert CopilotCliEngine().parse(ProcessResult(0, GOOD, "")).text == GOOD
    failed = CopilotCliEngine().parse(ProcessResult(1, "", "You've hit your weekly rate limit."))
    assert failed.error == "You've hit your weekly rate limit."


def test_reset_hint_reads_text_and_epoch() -> None:
    assert reset_hint("5-hour limit reached ∙ resets 3pm (Europe/Warsaw)") == "resets 3pm (Europe/Warsaw)"
    assert reset_hint("Claude AI usage limit reached|1767225600") == "resets at 2026-01-01T00:00Z"
    assert reset_hint("rate limited") == ""


# ---------------------------------------------------------------- settings and factory


def test_cli_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLI_ENGINES", "Claude, gemini")
    monkeypatch.setenv("CLI_ENGINE_SETTINGS__CLAUDE__MODEL", "opus")
    monkeypatch.setenv("CLI_ENGINE_SETTINGS__GEMINI__COMMAND", "/opt/gemini")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.cli_engines == ["claude", "gemini"]
    assert settings.cli_engine_settings["claude"].model == "opus"
    assert settings.cli_engine_settings["gemini"].command == "/opt/gemini"


def test_factory_builds_a_cli_model(settings_factory: Callable[..., Settings]) -> None:
    settings = settings_factory(llm_provider="cli", cli_engines="nope,claude")
    model, notes = build_decision_model(settings)
    assert isinstance(model, CliDecisionModel) and model.supports_tools is False
    assert model.model == "claude" and "unknown_cli_engine:nope" in notes


def test_billing_merges_to_the_most_expensive_kind() -> None:
    cli = Usage(provider="cli", billing="subscription", engine="claude")
    api = Usage(provider="anthropic", cost_usd=0.01, billing="api")
    assert add_usage(Usage(), cli).billing == "subscription"
    assert add_usage(cli, api).billing == "api" and add_usage(cli, Usage()).engine == "claude"


# ---------------------------------------------------------------- shared plan limits: allowed_engines


def _two_engines(
    settings_factory: Callable[..., Settings], runner: FakeRunner, gemini_command: str = sys.executable
) -> GraphVerdictEngine:
    settings = settings_factory(llm_provider="cli", heuristic_may_resolve=False)
    gemini = GeminiCliEngine(CliEngineSettings(command=gemini_command))
    model = CliDecisionModel(
        [ClaudeCodeEngine(INSTALLED), gemini], runner=runner, offline_fallback=HeuristicDecisionModel()
    )
    return build_engine(settings, model=model)


async def test_allowed_engines_pick_the_engine(settings_factory: Callable[..., Settings]) -> None:
    runner = FakeRunner(json.dumps({"response": GOOD}))
    v = await _two_engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allowed_engines": ["gemini"]})
    )
    assert v.decision == Decision.APPROVED and v.usage.engine == "gemini"
    assert "--approval-mode" in runner.calls[0]["argv"]


async def test_no_allowed_engine_configured_escalates(settings_factory: Callable[..., Settings]) -> None:
    runner = FakeRunner()
    v = await _two_engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allowed_engines": ["codex"]})
    )
    assert v.decision == Decision.ESCALATED and runner.calls == []
    assert v.escalation_reason == (
        "none of the allowed engines (codex) is configured (CLI_ENGINES: claude, gemini)"
    )
    assert v.usage.fallback_reason is None  # never a silent fallback to the heuristic


async def test_allowed_engine_not_installed_escalates(settings_factory: Callable[..., Settings]) -> None:
    runner = FakeRunner()
    engine = _two_engines(settings_factory, runner, gemini_command="verdict-no-such-gemini")
    v = await engine.evaluate(TENACITY.model_copy(update={"allowed_engines": ["gemini"]}))
    assert v.decision == Decision.ESCALATED and runner.calls == []
    assert v.escalation_reason == ("no allowed CLI engine is available: gemini not installed")


def test_allowed_engines_are_normalized_and_validated() -> None:
    data = TENACITY.model_dump()
    ctx = WorkItemContext.model_validate({**data, "allowed_engines": [" Claude ", "claude", "gemini"]})
    assert ctx.allowed_engines == ["claude", "gemini"]
    with pytest.raises(ValueError, match="invalid engine name"):
        WorkItemContext.model_validate({**data, "allowed_engines": ["../claude"]})


async def test_allowed_engines_are_noted_as_ignored_by_api_providers(engine: GraphVerdictEngine) -> None:
    v = await engine.evaluate(TENACITY.model_copy(update={"allowed_engines": ["claude"]}))
    assert "allowed_engines ignored: not a cli provider" in v.trace[0].detail

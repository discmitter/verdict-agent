"""`usage.limit_reached` (ADR-A27): an exhausted plan, a rate limit or a spent budget as data, not text."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.cli_engines import ClaudeCodeEngine, GeminiCliEngine, limit_hit, reset_time
from app.core.cli_provider import CliDecisionModel
from app.core.config import CliEngineSettings, Settings
from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import LangChainDecisionModel, ModelUnavailableError
from app.core.llm_retry import is_rate_limit, rate_limit_hit
from app.graph.service import build_engine
from app.schemas import Decision, LimitHit, Usage, WorkItemContext, merge_limits
from tests.unit.test_cli_provider import GOOD, INSTALLED, TENACITY, FakeRunner, claude_json
from tests.unit.test_llm_retry import GEMINI_429, _FlakyModel, _ProviderError, _request, _Sleeps

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)  # 11:00 in Warsaw
CLAUDE_LIMIT = claude_json("Claude AI usage limit reached|1767225600", is_error=True)
GEMINI_LIMIT = json.dumps(
    {"error": {"code": 429, "message": "Quota exceeded for quota metric. Please retry in 17.8s."}}
)
GEMINI_OK = json.dumps({"response": GOOD})

# ---------------------------------------------------------------- parsing the CLIs' messages


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Claude AI usage limit reached|1767225600", datetime(2026, 1, 1, tzinfo=UTC)),
        ("Usage limit reached, resets at 2026-12-22T00:00Z.", datetime(2026, 12, 22, tzinfo=UTC)),
        ("weekly limit reached; resets in 2h 30m", NOW + timedelta(hours=2, minutes=30)),
        ("5-hour limit reached ∙ resets 3pm (Europe/Warsaw)", datetime(2026, 12, 21, 14, 0, tzinfo=UTC)),
        ("limit reached ∙ resets 9am (Europe/Warsaw)", datetime(2026, 12, 22, 8, 0, tzinfo=UTC)),  # tomorrow
        ("limit reached ∙ resets 15:30 (UTC)", datetime(2026, 12, 21, 15, 30, tzinfo=UTC)),
    ],
)
def test_reset_time_reads_the_clis_formats(message: str, expected: datetime) -> None:
    assert reset_time(message, NOW) == expected


@pytest.mark.parametrize(
    "message",
    [
        "You've hit your weekly rate limit.",  # Copilot: no reset time at all
        "limit reached, resets 3pm",  # a clock time without a zone is the CLI machine's: ambiguous
        "limit reached, resets 3pm (Mars/Olympus)",  # unknown zone
        "limit reached, resets 25:00 (UTC)",
    ],
)
def test_reset_time_is_none_when_unknown_or_ambiguous(message: str) -> None:
    assert reset_time(message, NOW) is None


def test_limit_hit_uses_a_retry_hint_and_never_copies_cli_text() -> None:
    hit = limit_hit("gemini", None, "Quota exceeded for project 1234. Please retry in 17.8s.", NOW)
    assert hit.kind == "usage_limit" and hit.provider == "cli" and hit.engine == "gemini"
    assert hit.retry_after_s == 18 and hit.resets_at == NOW + timedelta(seconds=17.8)
    assert hit.message == "cli/gemini: the subscription's usage limit is reached"
    assert "1234" not in hit.model_dump_json()  # the CLI's own message stays in the server log


def test_merge_limits_keeps_one_entry_per_engine_and_fills_a_reset_time() -> None:
    a = LimitHit(provider="cli", engine="claude", kind="usage_limit", message="a")
    b = a.model_copy(update={"resets_at": NOW, "message": "b"})
    c = LimitHit(provider="cli", engine="gemini", kind="usage_limit", message="c")
    merged = merge_limits([a], [b, c])
    assert [(h.engine, h.resets_at) for h in merged] == [("claude", NOW), ("gemini", None)]


# ---------------------------------------------------------------- CLI engines: exhausted plans


def _engines(settings_factory: Callable[..., Settings], runner: FakeRunner, **overrides: Any) -> Any:
    settings = settings_factory(llm_provider="cli", heuristic_may_resolve=False, **overrides)
    gemini = GeminiCliEngine(CliEngineSettings(command=sys.executable))
    model = CliDecisionModel(
        [ClaudeCodeEngine(INSTALLED), gemini], runner=runner, offline_fallback=HeuristicDecisionModel()
    )
    return build_engine(settings, model=model)


async def test_one_exhausted_engine_escalates_with_the_limit_as_data(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(CLAUDE_LIMIT)
    v = await _engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allowed_engines": ["claude"]})
    )
    assert v.decision == Decision.ESCALATED
    assert v.escalation_reason == (  # the text stays as it was for callers that read it
        "cli/claude: the subscription's usage limit is reached (resets at 2026-01-01T00:00Z)"
    )
    [hit] = v.usage.limit_reached
    assert (hit.provider, hit.engine, hit.kind) == ("cli", "claude", "usage_limit")
    assert hit.resets_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert v.usage.fallback_reason is None  # still never a silent fallback to the heuristic


async def test_an_exhausted_engine_hands_over_to_the_next_allowed_one(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(CLAUDE_LIMIT, GEMINI_OK)
    v = await _engines(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.APPROVED and v.usage.engine == "gemini"
    assert [h.engine for h in v.usage.limit_reached] == ["claude"]  # listed although gemini answered
    assert len(runner.calls) == 2


async def test_all_allowed_engines_exhausted_lists_each_of_them(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(CLAUDE_LIMIT, GEMINI_LIMIT)
    v = await _engines(settings_factory, runner).evaluate(TENACITY)
    assert v.decision == Decision.ESCALATED
    assert [h.engine for h in v.usage.limit_reached] == ["claude", "gemini"]
    gemini = v.usage.limit_reached[1]
    assert gemini.retry_after_s == 18 and gemini.resets_at is not None
    assert v.escalation_reason is not None and "cli/claude" in v.escalation_reason
    assert "cli/gemini" in v.escalation_reason


async def test_an_engine_outside_allowed_engines_is_never_tried(
    settings_factory: Callable[..., Settings],
) -> None:
    runner = FakeRunner(CLAUDE_LIMIT, GEMINI_OK)
    v = await _engines(settings_factory, runner).evaluate(
        TENACITY.model_copy(update={"allowed_engines": ["claude"]})
    )
    assert v.decision == Decision.ESCALATED and len(runner.calls) == 1


async def test_a_healthy_engine_reports_no_limit(settings_factory: Callable[..., Settings]) -> None:
    v = await _engines(settings_factory, FakeRunner(claude_json())).evaluate(TENACITY)
    assert v.usage.engine == "claude" and v.usage.limit_reached == []


# ---------------------------------------------------------------- API providers: rate limits


def _api_model(primary: _FlakyModel, offline: bool = True) -> LangChainDecisionModel:
    return LangChainDecisionModel(
        primary,
        provider="google",
        model="m",
        offline_fallback=HeuristicDecisionModel() if offline else None,
        deadline_s=30,
        retries=0,
        retry_max_wait_s=20,
        sleep=_Sleeps(),
    )


def test_rate_limits_are_told_apart_from_outages() -> None:
    assert is_rate_limit(_ProviderError(GEMINI_429, code=429))
    assert not is_rate_limit(_ProviderError("model is currently experiencing high demand", code=503))
    assert not is_rate_limit(_ProviderError("overloaded_error", code=529))
    assert rate_limit_hit(_ProviderError("high demand", code=503), "google", "m") is None


async def test_a_rate_limit_that_forces_the_fallback_is_listed() -> None:
    _, usage = await _api_model(_FlakyModel(_ProviderError(GEMINI_429, code=429))).decide(_request())
    assert usage.provider == "heuristic" and usage.fallback_reason
    [hit] = usage.limit_reached
    assert (hit.provider, hit.model, hit.kind, hit.retry_after_s) == ("google", "m", "rate_limit", 18)
    assert hit.resets_at is not None and hit.resets_at > datetime.now(UTC)


async def test_an_outage_is_not_a_limit() -> None:
    _, usage = await _api_model(_FlakyModel(_ProviderError("high demand", code=503))).decide(_request())
    assert usage.provider == "heuristic" and usage.limit_reached == []


async def test_a_rate_limit_without_fallback_carries_the_limit_in_the_error() -> None:
    req = _request()
    req.allow_fallback = False
    with pytest.raises(ModelUnavailableError) as raised:
        await _api_model(_FlakyModel(_ProviderError(GEMINI_429, code=429))).decide(req)
    assert [h.kind for h in raised.value.limits] == ["rate_limit"]


async def test_a_rate_limit_with_no_fallback_provider_names_the_limit() -> None:
    model = _api_model(_FlakyModel(_ProviderError(GEMINI_429, code=429)), offline=False)
    with pytest.raises(ModelUnavailableError, match="no fallback provider is configured") as raised:
        await model.decide(_request())
    assert raised.value.limits[0].provider == "google"


# ---------------------------------------------------------------- the daily budget


class _PaidModel(HeuristicDecisionModel):
    provider = "anthropic"
    model = "claude-sonnet-5-5"


@pytest.mark.parametrize("allow_fallback", [True, False])
async def test_a_spent_budget_is_listed_until_utc_midnight(
    settings_factory: Callable[..., Settings], allow_fallback: bool
) -> None:
    engine = build_engine(settings_factory(), model=_PaidModel())
    engine.budget.add(engine.settings.daily_budget_usd + 1)
    v = await engine.evaluate(TENACITY.model_copy(update={"allow_fallback": allow_fallback}))
    [hit] = v.usage.limit_reached
    assert (hit.provider, hit.model, hit.kind) == ("anthropic", "claude-sonnet-5-5", "budget")
    today = datetime.now(UTC).date()
    assert hit.resets_at == datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=UTC)


async def test_usage_without_limits_serialises_an_empty_list(
    settings_factory: Callable[..., Settings],
) -> None:
    v = await build_engine(settings_factory()).evaluate(WorkItemContext(title="t", question="Use tenacity?"))
    assert v.model_dump(mode="json")["usage"]["limit_reached"] == []
    assert Usage().limit_reached == []

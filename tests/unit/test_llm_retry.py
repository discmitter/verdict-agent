"""Transient provider errors are retried with backoff before any fallback (ADR-A23). Nothing really sleeps."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.heuristic import HeuristicDecisionModel
from app.core.llm import DecisionRequest, LangChainDecisionModel, VerdictDraft
from app.core.llm_retry import backoff_s, failure_label, is_transient, retry_after_s, with_retries
from app.schemas import Decision, Mode, RiskLevel

GEMINI_429 = (
    "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota. "
    "Please retry in 17.84218114s.', 'details': [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', "
    "'retryDelay': '17s'}]}}"
)


class _ProviderError(Exception):
    """Stands in for an SDK error: google-genai sets `.code`, anthropic `.status_code`."""

    def __init__(self, message: str, code: int | None = None, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        if headers is not None:
            self.response = type("Response", (), {"headers": headers, "status_code": code})()


class GoogleRateLimitError(
    Exception
):  # same name as LangChain's wrapper, which re-raises `from` the SDK error
    pass


class _Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def _failing(*errors: BaseException, result: Any = "ok") -> tuple[Any, list[int]]:
    calls: list[int] = []

    async def call() -> Any:
        calls.append(1)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return result

    return call, calls


# ---------------------------------------------------------------- classification


@pytest.mark.parametrize(
    "exc",
    [
        _ProviderError("model is currently experiencing high demand", code=503),
        _ProviderError(GEMINI_429, code=429),
        _ProviderError("overloaded_error", code=529),
        _ProviderError("Error calling model 'gemini' (503): UNAVAILABLE"),
        TimeoutError(),
        type("ReadTimeout", (Exception,), {})("read timed out"),
    ],
)
def test_transient_errors(exc: BaseException) -> None:
    assert is_transient(exc)


@pytest.mark.parametrize(
    "exc",
    [
        _ProviderError("API key not valid", code=400),
        _ProviderError("permission denied: rate limit tier", code=403),  # a 4xx wins over any marker
        _ProviderError("model not found", code=404),
        ValueError("bad schema"),
    ],
)
def test_client_errors_are_not_retried(exc: BaseException) -> None:
    assert not is_transient(exc)


def test_wrapped_sdk_error_is_classified_through_the_chain() -> None:
    try:
        try:
            raise _ProviderError(GEMINI_429, code=429)
        except _ProviderError as inner:
            raise GoogleRateLimitError("Error calling model") from inner
    except GoogleRateLimitError as outer:
        assert is_transient(outer)
        assert retry_after_s(outer) == pytest.approx(17.84218114)


def test_retry_hint_from_headers_and_text() -> None:
    assert retry_after_s(_ProviderError("slow down", code=429, headers={"retry-after": "7"})) == 7
    assert retry_after_s(_ProviderError("slow down", code=429, headers={"retry-after-ms": "1500"})) == 1.5
    assert retry_after_s(_ProviderError("'retryDelay': '12s'", code=429)) == 12
    assert retry_after_s(_ProviderError("no hint", code=503)) is None


def test_failure_label_carries_the_hint_but_no_content() -> None:
    assert failure_label(_ProviderError(GEMINI_429, code=429)) == "_ProviderError (retry after 18s)"
    assert failure_label(TimeoutError()) == "deadline exceeded"


def test_backoff_is_exponential_with_jitter_and_capped() -> None:
    plain = _ProviderError("busy", code=503)
    assert backoff_s(0, plain, 20, lambda: 0.0) == 1.0
    assert backoff_s(0, plain, 20, lambda: 1.0) == 2.0
    assert backoff_s(1, plain, 20, lambda: 1.0) == 4.0
    assert backoff_s(5, plain, 20, lambda: 1.0) == 20  # 64 s, capped
    hinted = _ProviderError("Please retry in 45s.", code=429)
    assert backoff_s(0, hinted, 20, lambda: 0.0) == 20  # the hint is honoured, but capped


# ---------------------------------------------------------------- with_retries


async def test_a_retry_succeeds_after_the_hinted_wait() -> None:
    sleeps = _Sleeps()
    call, calls = _failing(_ProviderError(GEMINI_429, code=429))
    assert await with_retries(call, retries=2, max_wait_s=20, sleep=sleeps) == "ok"
    assert len(calls) == 2
    assert sleeps.waits == [pytest.approx(17.84218114)]


async def test_retries_are_bounded_then_the_error_is_raised() -> None:
    sleeps = _Sleeps()
    busy = _ProviderError("high demand", code=503)
    call, calls = _failing(busy, busy, busy, busy)
    with pytest.raises(_ProviderError):
        await with_retries(call, retries=2, max_wait_s=20, sleep=sleeps, jitter=lambda: 1.0)
    assert len(calls) == 3
    assert sleeps.waits == [2.0, 4.0]


async def test_a_client_error_is_raised_at_once() -> None:
    sleeps = _Sleeps()
    call, calls = _failing(_ProviderError("API key not valid", code=400))
    with pytest.raises(_ProviderError):
        await with_retries(call, retries=2, max_wait_s=20, sleep=sleeps)
    assert len(calls) == 1 and sleeps.waits == []


async def test_no_retry_that_would_run_past_the_stage_deadline() -> None:
    sleeps = _Sleeps()
    call, calls = _failing(_ProviderError(GEMINI_429, code=429))
    with pytest.raises(_ProviderError):  # 17.8 s wait + 1 s call does not fit in 10 s
        await with_retries(call, retries=2, max_wait_s=20, deadline_at=10.0, clock=lambda: 0.0, sleep=sleeps)
    assert len(calls) == 1 and sleeps.waits == []


# ---------------------------------------------------------------- the decision model


def _request() -> DecisionRequest:
    return DecisionRequest(
        mode=Mode.PR_DECISION,
        title="Retry strategy",
        question="Use tenacity instead of a hand-rolled retry loop?",
        context="",
        options=["Use tenacity", "Keep custom loop"],
        citations=[],
    )


class _FlakyModel:
    """A LangChain-like chat model whose first calls fail with the given errors."""

    def __init__(self, *errors: BaseException) -> None:
        self.errors = list(errors)
        self.calls = 0

    def bind_tools(self, tools: Any) -> _FlakyModel:
        return self

    def with_structured_output(self, schema: Any, include_raw: bool = False) -> _FlakyModel:
        return self

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        draft = VerdictDraft(
            decision=Decision.APPROVED, confidence=0.9, risk_level=RiskLevel.LOW, reasoning="per ADR-001"
        )
        return {"raw": None, "parsed": draft}


def _model(primary: _FlakyModel, sleeps: _Sleeps) -> LangChainDecisionModel:
    return LangChainDecisionModel(
        primary,
        provider="google",
        model="m",
        offline_fallback=HeuristicDecisionModel(),
        deadline_s=30,
        retries=2,
        retry_max_wait_s=20,
        sleep=sleeps,
    )


async def test_decide_retries_a_503_and_the_model_answers() -> None:
    sleeps = _Sleeps()
    primary = _FlakyModel(_ProviderError("high demand", code=503))
    draft, usage = await _model(primary, sleeps).decide(_request())
    assert primary.calls == 2 and len(sleeps.waits) == 1
    assert draft.decision == Decision.APPROVED
    assert usage.provider == "google" and usage.fallback_reason is None


async def test_decide_falls_back_once_retries_are_spent_and_says_why() -> None:
    sleeps = _Sleeps()
    rate_limited = _ProviderError(GEMINI_429, code=429)
    primary = _FlakyModel(rate_limited, rate_limited, rate_limited)
    _, usage = await _model(primary, sleeps).decide(_request())
    assert primary.calls == 3 and len(sleeps.waits) == 2
    assert usage.provider == "heuristic"
    assert usage.fallback_reason == "google/m: _ProviderError (retry after 18s)"


async def test_decide_does_not_retry_a_bad_request() -> None:
    sleeps = _Sleeps()
    primary = _FlakyModel(_ProviderError("API key not valid", code=400))
    _, usage = await _model(primary, sleeps).decide(_request())
    assert primary.calls == 1 and sleeps.waits == []
    assert usage.provider == "heuristic"


def test_sdk_retries_are_off_so_nothing_retries_twice(settings_factory: Any) -> None:
    from app.core.llm import _chat_model

    google = _chat_model("google", settings_factory(google_api_key="test-key"))
    anthropic = _chat_model("anthropic", settings_factory(anthropic_api_key="test-key"))
    assert google is not None and google.max_retries == 1  # google-genai counts attempts: one call
    assert anthropic is not None and anthropic.max_retries == 0

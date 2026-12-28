"""LLM provider abstraction: a `DecisionModel` runs a bounded tool-calling investigation, then decides.

Implementations:
- `LangChainDecisionModel` wraps any LangChain chat model (Anthropic / Google) with timeouts, bounded retries,
  model fallbacks and an optional offline last-resort fallback.
- `HeuristicDecisionModel` (app.core.heuristic) is deterministic and offline: tests, evals, budget fallback.
- `CliDecisionModel` (app.core.cli_provider) runs a coding-agent CLI on the user's subscription (ADR-A14).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel, Field, field_validator

from app.core.config import Settings
from app.core.llm_retry import MIN_CALL_S, failure_label, rate_limit_hit, with_retries
from app.core.logging import get_logger
from app.core.pricing import call_cost
from app.core.telemetry import langfuse_callbacks
from app.schemas import Basis, Citation, Decision, LimitHit, Mode, RiskLevel, Usage, merge_limits, parse_basis

log = get_logger(__name__)

ANTHROPIC_MAX_TOKENS = 16_000  # thinking plus the structured verdict; a non-streaming call stays well inside
MALFORMED_RETRIES = 1  # decide calls repeated after a reply with no valid structured verdict (ADR-A31)
MALFORMED_NOTE = (
    "Your previous reply was not a valid structured verdict. Answer again with the required structured "
    "output only, following every field description."
)


class VerdictDraft(BaseModel):
    """Structured output requested from the model."""

    decision: Decision = Field(description="APPROVED, REJECTED, or ESCALATED when a human must decide.")
    chosen_option_index: int | None = Field(
        default=None,
        description="Number [n] of the option to pursue, from the options list (0-based): the one you "
        "approve; when ESCALATED, the one you recommend; when REJECTED, the alternative to pursue instead. "
        "null when no options were given, none fits, or (REJECTED) you recommend none.",
    )
    chosen_option: str | None = Field(
        default=None,
        description="The option to pursue (see chosen_option_index): its exact text, without the [n] number.",
    )
    rejected_option_index: int | None = Field(
        default=None,
        description="REJECTED only: number [n] of the option you reject. Never the same as "
        "chosen_option_index. null on APPROVED and ESCALATED, or when you reject the proposal as a whole.",
    )
    confidence: float = Field(ge=0.0, le=1.0, description="Calibrated confidence in the decision, 0..1.")
    risk_level: RiskLevel = Field(
        description=(
            "LOW, MEDIUM or HIGH: the risk of the situation the question is about, as the knowledge base "
            "rules classify it, not the risk of the option you recommend."
        )
    )
    reasoning: str = Field(description="Concise justification grounded in the cited knowledge base sources.")
    recommended_actions: list[str] = Field(default_factory=list, description="Concrete next steps.")
    cited_sources: list[str] = Field(
        default_factory=list,
        description="Rule files from <knowledge> you relied on, e.g. ADR-001-tech-stack.md. "
        "Never files from <additional_context>.",
    )
    pr_comment_markdown: str = Field(default="", description="Optional PR comment in Markdown.")
    adr_markdown: str | None = Field(
        default=None, description="Optional ADR draft in Markdown when approving."
    )
    basis: Basis | None = Field(
        default=None,
        description="direct: a cited rule addresses this situation explicitly. analogy: you extend a rule "
        "to a case it does not name. none: no rule supports the decision. Informational only.",
    )

    @field_validator("basis", mode="before")
    @classmethod
    def _lenient_basis(cls, value: object) -> str | None:
        return parse_basis(value)


class MalformedOutputError(RuntimeError):
    """The model did not return a parseable VerdictDraft.

    We build the message and it never echoes model output, so it may become the escalation reason.
    """


class ModelUnavailableError(RuntimeError):
    """No model may answer the request. We build the message (no provider detail), so callers may see it.

    `limits` carries the usage, rate or budget limits behind it, so the verdict can report them as data
    (`usage.limit_reached`) even though no model answered.
    """

    def __init__(self, message: str, limits: list[LimitHit] | None = None) -> None:
        super().__init__(message)
        self.limits: list[LimitHit] = list(limits or [])


@dataclass
class ToolResult:
    name: str
    args: dict[str, Any]
    text: str
    data: dict[str, Any] = field(default_factory=dict)
    citations: list[Citation] = field(default_factory=list)


class ToolKit(Protocol):
    def langchain_tools(self) -> list[Any]: ...

    def run(self, name: str, args: dict[str, Any]) -> ToolResult: ...


@dataclass
class DecisionRequest:
    """Everything a model needs. Text fields are already PII-redacted."""

    mode: Mode
    title: str
    question: str
    context: str
    options: list[str]
    citations: list[Citation]  # rules: the only basis for a decision
    injection_markers: list[str] = field(default_factory=list)
    background: list[Citation] = field(default_factory=list)  # context layer: never a basis, never cited
    system_prompt: str = ""
    investigate_prompt: str = ""
    decide_prompt: str = ""
    tool_results: list[ToolResult] = field(default_factory=list)
    allow_fallback: bool = True  # False: a failing model escalates instead of handing over to a fallback
    allowed_engines: list[str] = field(default_factory=list)  # CLI engines this verdict may use; [] = any


class DecisionModel(Protocol):
    provider: str
    model: str
    # False: the model runs out of process (a CLI) and cannot call our tools; the graph skips `investigate`
    # and retrieves the evidence upfront instead.
    supports_tools: bool

    async def investigate(
        self, req: DecisionRequest, toolkit: ToolKit, max_iterations: int
    ) -> tuple[list[ToolResult], Usage]: ...

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]: ...


_BILLING_RANK = {"none": 0, "subscription": 1, "api": 2}


def add_usage(a: Usage, b: Usage) -> Usage:
    """Sum tokens and cost; provider, model and engine of the later usage (`b`) win.

    Billing is the most expensive kind involved: any metered API call makes the whole verdict `api`.
    """
    return Usage(
        provider=b.provider,
        model=b.model,
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cost_usd=round(a.cost_usd + b.cost_usd, 6),
        cost_estimated=a.cost_estimated or b.cost_estimated,
        fallback_reason=b.fallback_reason or a.fallback_reason,
        billing=max(a.billing, b.billing, key=_BILLING_RANK.__getitem__),
        engine=b.engine or a.engine,
        limit_reached=merge_limits(a.limit_reached, b.limit_reached),
        engine_failures=[*a.engine_failures, *b.engine_failures],
        output_retries=a.output_retries + b.output_retries,
    )


def _failure(exc: BaseException) -> str:
    return failure_label(exc)


class UnavailableModel:
    """Stands in when no model may answer, e.g. the budget is spent and the request disallows fallback."""

    provider = "none"
    model = "none"
    supports_tools = True

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def investigate(
        self, req: DecisionRequest, toolkit: ToolKit, max_iterations: int
    ) -> tuple[list[ToolResult], Usage]:
        raise ModelUnavailableError(self.reason)

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        raise ModelUnavailableError(self.reason)


def _structured_verdict(chat_model: Any) -> Any:
    """`VerdictDraft` as structured output. Claude gets JSON-schema output (`output_config.format`): the
    current Claude models reject a forced `tool_choice`, and LangChain's default for Anthropic forces one."""
    if type(chat_model).__name__ == "ChatAnthropic":
        return chat_model.with_structured_output(VerdictDraft, include_raw=True, method="json_schema")
    return chat_model.with_structured_output(VerdictDraft, include_raw=True)


def _usage_from_message(message: Any, provider: str, default_model: str) -> Usage:
    meta = getattr(message, "usage_metadata", None) or {}
    response_meta = getattr(message, "response_metadata", None) or {}
    model = str(response_meta.get("model_name") or response_meta.get("model") or default_model)
    tokens_in, tokens_out = int(meta.get("input_tokens", 0)), int(meta.get("output_tokens", 0))
    cost = call_cost(provider, model, tokens_in, tokens_out)
    return Usage(
        provider=provider,
        model=model,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cost_usd=cost.usd,
        cost_estimated=cost.estimated,
        billing="api",
    )


class LangChainDecisionModel:
    """Wraps LangChain chat models. Network errors fall through model fallbacks, then the offline fallback."""

    supports_tools = True

    def __init__(
        self,
        primary: Any,
        *,
        provider: str,
        model: str,
        fallbacks: list[Any] | None = None,
        offline_fallback: DecisionModel | None = None,
        callbacks: list[Any] | None = None,
        deadline_s: float = 30.0,
        retries: int = 0,
        retry_max_wait_s: float = 20.0,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.provider = provider
        self.model = model
        self._primary = primary
        self._fallbacks = fallbacks or []
        self._offline = offline_fallback
        self._deadline_s = deadline_s
        self._retries = retries
        self._retry_max_wait_s = retry_max_wait_s
        self._sleep = sleep
        self._config: dict[str, Any] = {"callbacks": callbacks or [], "run_name": "verdict"}

    def _with_fallbacks(self, build: Any, allow_fallback: bool = True) -> Any:
        runnable = build(self._primary)
        if self._fallbacks and allow_fallback:
            runnable = runnable.with_fallbacks([build(m) for m in self._fallbacks])
        return runnable

    async def _invoke(self, runnable: Any, messages: list[Any], deadline_at: float) -> Any:
        """One model call, retried on transient errors (ADR-A23) inside the stage deadline."""
        return await with_retries(
            lambda: runnable.ainvoke(messages, config=self._config),
            retries=self._retries,
            max_wait_s=self._retry_max_wait_s,
            deadline_at=deadline_at,
            sleep=self._sleep,
        )

    def _check_offline_fallback(self, req: DecisionRequest, exc: Exception) -> DecisionModel:
        """The offline model to hand a failure to, or raise when there is none or the request forbids it."""
        limits = self._limits(exc)
        if not req.allow_fallback:
            raise ModelUnavailableError(
                f"{self.provider}/{self.model} failed ({_failure(exc)}) and the request disallows fallback",
                limits,
            ) from exc
        if self._offline is None:
            if limits:  # a readable reason that names the limit, and the limit as data
                raise ModelUnavailableError(
                    f"{self.provider}/{self.model} failed ({_failure(exc)}); "
                    "no fallback provider is configured",
                    limits,
                ) from exc
            raise exc
        return self._offline

    def _limits(self, exc: BaseException) -> list[LimitHit]:
        hit = rate_limit_hit(exc, self.provider, self.model)
        return [hit] if hit else []

    async def investigate(
        self, req: DecisionRequest, toolkit: ToolKit, max_iterations: int
    ) -> tuple[list[ToolResult], Usage]:
        from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

        tools = toolkit.langchain_tools()
        runnable = self._with_fallbacks(lambda m: m.bind_tools(tools), req.allow_fallback)
        messages: list[Any] = [SystemMessage(req.system_prompt), HumanMessage(req.investigate_prompt)]
        results: list[ToolResult] = []
        usage = Usage(provider=self.provider, model=self.model, billing="api")
        rounds = 0
        deadline_at = time.monotonic() + self._deadline_s

        async def loop() -> None:
            nonlocal usage, rounds
            for _ in range(max(0, max_iterations)):
                rounds += 1
                ai = await self._invoke(runnable, messages, deadline_at)
                usage = add_usage(usage, _usage_from_message(ai, self.provider, self.model))
                tool_calls = list(getattr(ai, "tool_calls", None) or [])
                if not tool_calls:
                    break
                messages.append(ai)
                for call in tool_calls[:4]:
                    result = await asyncio.to_thread(toolkit.run, call["name"], dict(call.get("args") or {}))
                    results.append(result)
                    messages.append(ToolMessage(result.text[:4000], tool_call_id=call["id"]))

        try:
            await asyncio.wait_for(loop(), timeout=self._deadline_s)
        except Exception as exc:
            offline = self._check_offline_fallback(req, exc)
            reason = f"{self.provider}/{self.model}: {_failure(exc)}"
            log.warning("llm_investigate_fallback", error=_failure(exc))
            extra, offline_usage = await offline.investigate(
                req, toolkit, max(0, max_iterations - rounds + 1)
            )
            offline_usage = offline_usage.model_copy(
                update={"fallback_reason": reason, "limit_reached": self._limits(exc)}
            )
            return results + extra, add_usage(usage, offline_usage)
        return results, usage

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        from langchain_core.messages import HumanMessage, SystemMessage

        runnable = self._with_fallbacks(_structured_verdict, req.allow_fallback)
        messages: list[Any] = [SystemMessage(req.system_prompt), HumanMessage(req.decide_prompt)]
        deadline_at = time.monotonic() + self._deadline_s
        try:
            return await asyncio.wait_for(
                self._decide_attempts(runnable, messages, deadline_at), self._deadline_s
            )
        except MalformedOutputError:
            raise
        except Exception as exc:
            offline = self._check_offline_fallback(req, exc)
            log.warning("llm_decide_fallback", error=_failure(exc))
            draft, offline_usage = await offline.decide(req)
            reason = f"{self.provider}/{self.model}: {_failure(exc)}"
            return draft, offline_usage.model_copy(
                update={"fallback_reason": reason, "limit_reached": self._limits(exc)}
            )

    async def _decide_attempts(
        self, runnable: Any, messages: list[Any], deadline_at: float
    ) -> tuple[VerdictDraft, Usage]:
        """The decide call, asked once more when the reply has no valid structured verdict (ADR-A31).

        Transient errors are retried inside `_invoke` (ADR-A23); a malformed reply is not transient, so the
        two never stack. The second attempt starts only when a call still fits before the stage deadline,
        and every attempt's tokens count in the returned usage.
        """
        from langchain_core.messages import HumanMessage

        usage = Usage(provider=self.provider, model=self.model, billing="api")
        attempts = 0
        while True:
            attempts += 1
            out = await self._invoke(runnable, messages, deadline_at)
            usage = add_usage(usage, _usage_from_message(out.get("raw"), self.provider, self.model))
            parsed = out.get("parsed")
            if isinstance(parsed, VerdictDraft):
                return parsed, usage.model_copy(update={"output_retries": attempts - 1})
            # The parsing error can quote model output: it goes to the server log, never into the verdict.
            log.warning("llm_malformed_output", attempt=attempts, error=f"{out.get('parsing_error')!s:.300}")
            if attempts > MALFORMED_RETRIES:
                break
            if time.monotonic() + MIN_CALL_S >= deadline_at:
                log.warning("llm_retry_skipped", reason="stage deadline", error="malformed output")
                break
            messages = [*messages, HumanMessage(MALFORMED_NOTE)]
        tries = f" after {attempts} attempts" if attempts > 1 else ""
        raise MalformedOutputError(
            f"{self.provider}/{self.model} returned no valid structured verdict{tries}"
        )


def _chat_model(provider: str, settings: Settings, model: str | None = None) -> Any | None:
    """Build a LangChain chat model with an explicit timeout, or None if not configured.

    The SDKs' own retries are off: `with_retries` owns them (ADR-A23), so a 429 is not retried twice.
    """
    if provider == "anthropic" and settings.anthropic_api_key:
        from langchain_anthropic import ChatAnthropic

        # No sampling parameters: Claude Sonnet 5.5 and Haiku 5.5 reject non-default `temperature`/`top_p`/
        # `top_k` (langchain-anthropic raises before sending). Thinking is adaptive and on by default and
        # counts toward `max_tokens`, so the cap leaves room for it; ANTHROPIC_EFFORT sets how much it thinks.
        return ChatAnthropic(  # type: ignore[call-arg]
            model=model or settings.anthropic_model,
            api_key=settings.anthropic_api_key,
            timeout=settings.llm_timeout_s,
            max_retries=0,
            max_tokens=ANTHROPIC_MAX_TOKENS,
            effort=settings.anthropic_effort,
        )
    if provider == "google" and settings.google_api_key:
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=model or settings.google_model,
            google_api_key=settings.google_api_key,
            timeout=settings.llm_timeout_s,
            max_retries=1,  # google-genai counts attempts, not retries: 1 = a single call
            temperature=0,
        )
    return None


def build_decision_model(settings: Settings) -> tuple[DecisionModel, list[str]]:
    """Provider factory. Returns the model plus notes (e.g. why it downgraded to heuristic)."""
    from app.core.heuristic import HeuristicDecisionModel

    heuristic = HeuristicDecisionModel()
    if settings.llm_provider == "heuristic":
        return heuristic, []
    if settings.llm_provider == "cli":
        from app.core.cli_provider import build_cli_model

        return build_cli_model(settings, heuristic if settings.fallback_provider == "heuristic" else None)
    primary = _chat_model(settings.llm_provider, settings)
    if primary is None:
        return heuristic, [f"missing_api_key:{settings.llm_provider}"]

    fallbacks: list[Any] = []
    if settings.llm_provider == "anthropic" and settings.anthropic_fallback_model:
        fallbacks.append(_chat_model("anthropic", settings, settings.anthropic_fallback_model))
    if settings.fallback_provider not in ("heuristic", settings.llm_provider):
        fallbacks.append(_chat_model(settings.fallback_provider, settings))
    model_name = settings.anthropic_model if settings.llm_provider == "anthropic" else settings.google_model
    model = LangChainDecisionModel(
        primary,
        provider=settings.llm_provider,
        model=model_name,
        fallbacks=[f for f in fallbacks if f is not None],
        offline_fallback=heuristic if settings.fallback_provider == "heuristic" else None,
        callbacks=langfuse_callbacks(settings),
        deadline_s=settings.llm_deadline_s,
        retries=settings.llm_max_retries,
        retry_max_wait_s=settings.llm_retry_max_wait_s,
    )
    return model, []

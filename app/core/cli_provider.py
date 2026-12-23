"""`CliDecisionModel`: the decide step on a coding-agent CLI billed to the user's subscription (ADR-A14).

A CLI gives text, not a validated object. So the prompt asks for ONLY a JSON object matching `VerdictDraft`
(schema included), the reply is unwrapped from the engine's envelope, the object is located and validated,
and an invalid reply is retried once with the validation error. A second failure raises
`MalformedOutputError`: the next allowed engine gets the question (ADR-A30), and when none answers the
verdict is ESCALATED. We never guess a verdict from free text.

The CLI runs in its own process, so it cannot call verdict-agent's tools: `supports_tools` is False and the
graph retrieves the evidence upfront instead of running `investigate`.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError

from app.core.cli_engines import (
    CliEngine,
    EngineReply,
    ProcessRunner,
    is_limit_error,
    limit_hit,
    make_engines,
    run_process,
)
from app.core.config import Settings
from app.core.llm import (
    DecisionModel,
    DecisionRequest,
    MalformedOutputError,
    ModelUnavailableError,
    ToolKit,
    ToolResult,
    VerdictDraft,
)
from app.core.logging import get_logger
from app.core.redaction import PIIRedactor
from app.schemas import LimitHit, Usage, merge_limits

log = get_logger(__name__)


class PlanLimitError(ModelUnavailableError):
    """The CLI reported an exhausted subscription window. Never handed to a fallback model."""


class CliRunError(RuntimeError):
    """The CLI timed out, could not start or failed. We build the message: no CLI output in it."""


class DraftError(ValueError):
    """A reply that is not exactly one valid VerdictDraft JSON object. The message never quotes the reply."""


def output_instructions(schema: dict[str, object]) -> str:
    return (
        "Output format (mandatory): reply with exactly one JSON object and nothing else: no prose before "
        "or after it and no Markdown code fence. It must validate against this JSON Schema; use the enum "
        "values exactly as written and put your justification in `reasoning`.\n"
        f"{json.dumps(schema, separators=(',', ':'))}"
    )


def cli_prompt(req: DecisionRequest, schema: dict[str, object]) -> str:
    """The same redacted, delimited prompt an API model gets, plus the output contract. Sent over stdin."""
    return f"{req.system_prompt}\n\n{req.decide_prompt}\n\n{output_instructions(schema)}"


def retry_prompt(prompt: str, error: DraftError) -> str:
    return (
        f"{prompt}\n\nYour previous reply was rejected: {error}. "
        "Reply again with only the JSON object that matches the schema."
    )


def _strip_fence(text: str) -> str:
    """Allow one Markdown code fence around the whole reply; models add it out of habit."""
    if text.startswith("```") and text.endswith("```") and "\n" in text:
        return text[text.index("\n") + 1 : -3].strip()
    return text


def extract_json_object(text: str) -> str:
    """The reply's JSON object. Text outside it is a contract violation, not something to skip over."""
    body = _strip_fence(text.strip())
    if not body:
        raise DraftError("the reply was empty")
    start = body.find("{")
    if start < 0:
        raise DraftError("the reply contained no JSON object")
    try:
        _, end = json.JSONDecoder().raw_decode(body, start)
    except json.JSONDecodeError as exc:
        raise DraftError(f"the JSON object is invalid ({exc.msg} at line {exc.lineno})") from None
    if start > 0 or body[end:].strip():
        raise DraftError("the reply had text outside the JSON object")
    return body[start:end]


def describe_validation_error(exc: ValidationError) -> str:
    """`field 'risk_level': Input should be 'LOW', 'MEDIUM' or 'HIGH'`: locations and rules, no values."""
    parts = [
        f"field '{'.'.join(str(p) for p in e['loc']) or 'object'}': {e['msg']}" for e in exc.errors()[:4]
    ]
    return "; ".join(parts)


def parse_verdict(text: str) -> VerdictDraft:
    raw = extract_json_object(text)
    try:
        return VerdictDraft.model_validate_json(raw)
    except ValidationError as exc:
        problems = describe_validation_error(exc)
        raise DraftError(f"the JSON object does not match the schema: {problems}") from None


def _failure(exc: BaseException, deadline_s: float) -> str:
    if isinstance(exc, CliRunError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return f"deadline of {deadline_s:g}s exceeded; the process was killed"
    return type(exc).__name__


@dataclass(frozen=True)
class EngineFailure:
    """Why one engine did not answer. `reason` is our own message, never the CLI's output."""

    engine: str
    reason: str
    malformed: bool = False

    def label(self) -> str:
        return f"cli/{self.engine}: {self.reason}"


class CliDecisionModel:
    """Runs the decide step on the first configured CLI engine that is installed."""

    provider = "cli"
    supports_tools = False

    def __init__(
        self,
        engines: list[CliEngine],
        *,
        runner: ProcessRunner = run_process,
        offline_fallback: DecisionModel | None = None,
        timeout_s: float = 180.0,
        deadline_s: float = 360.0,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.model = engines[0].name if engines else "none"
        self._engines = engines
        self._runner = runner
        self._offline = offline_fallback
        self._timeout_s = timeout_s
        self._deadline_s = deadline_s
        self._environ = environ
        self._redactor = PIIRedactor()  # CLI error output goes to the log: redact it like any input

    async def investigate(
        self, req: DecisionRequest, toolkit: ToolKit, max_iterations: int
    ) -> tuple[list[ToolResult], Usage]:
        return [], Usage(provider=self.provider, model=self.model, billing="subscription")

    def _candidates(self, req: DecisionRequest) -> list[tuple[CliEngine, str]]:
        """The configured engines the request allows and that are installed, in `CLI_ENGINES` order.

        No usable engine raises ModelUnavailableError: the verdict escalates, it never silently falls back.
        """
        if not self._engines:
            raise ModelUnavailableError("no CLI engine is configured (CLI_ENGINES)")
        allowed = set(req.allowed_engines)
        candidates = [e for e in self._engines if not allowed or e.name in allowed]
        if not candidates:
            configured = ", ".join(e.name for e in self._engines)
            raise ModelUnavailableError(
                f"none of the allowed engines ({', '.join(req.allowed_engines)}) is configured "
                f"(CLI_ENGINES: {configured})"
            )
        installed = [(e, exe) for e in candidates if (exe := e.executable())]
        if installed:
            return installed
        # The configured command can be a server path: it goes to the log, the reason names the engine.
        log.warning("cli_engine_not_found", commands=[e.command for e in candidates])
        missing = ", ".join(e.name for e in candidates)
        which = "allowed " if allowed else ""
        raise ModelUnavailableError(f"no {which}CLI engine is available: {missing} not installed")

    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        """Ask the first allowed engine; one that cannot answer hands over to the next allowed one.

        Every allowed engine is one the caller accepted, and `usage.engine` names the one that answered, so
        moving on is not a silent fallback. An exhausted plan (ADR-A27) is listed in `usage.limit_reached`;
        a crash, a timeout or a reply with no valid verdict (ADR-A30) in `usage.engine_failures`. Only when
        every allowed engine failed, or `CLI_DEADLINE_S` is spent, does the verdict escalate or fall back.
        """
        candidates = await asyncio.to_thread(self._candidates, req)  # PATH lookups hit the disk
        limits: list[LimitHit] = []
        failures: list[EngineFailure] = []
        current = candidates[0][0]

        async def first_that_answers() -> tuple[VerdictDraft, Usage] | None:
            nonlocal current
            for engine, executable in candidates:
                current = engine
                try:
                    draft, usage = await self._decide_with(engine, executable, req)
                except PlanLimitError as exc:
                    limits.extend(exc.limits)
                    log.info("cli_engine_limit_reached", engine=engine.name)
                    continue
                except MalformedOutputError as exc:
                    failures.append(EngineFailure(engine.name, str(exc), malformed=True))
                    log.info("cli_engine_handover", engine=engine.name, error="malformed_output")
                    continue
                except Exception as exc:
                    failures.append(EngineFailure(engine.name, _failure(exc, self._deadline_s)))
                    log.info("cli_engine_handover", engine=engine.name, error=type(exc).__name__)
                    continue
                return draft, usage.model_copy(
                    update={
                        "limit_reached": merge_limits(limits),
                        "engine_failures": [f.label() for f in failures],
                    }
                )
            return None

        try:
            answer = await asyncio.wait_for(first_that_answers(), self._deadline_s)
        except TimeoutError:
            answer = None
            failures.append(EngineFailure(current.name, _failure(TimeoutError(), self._deadline_s)))
        if answer is not None:
            return answer
        return await self._when_all_failed(req, failures, merge_limits(limits))

    async def _when_all_failed(
        self, req: DecisionRequest, failures: list[EngineFailure], limits: list[LimitHit]
    ) -> tuple[VerdictDraft, Usage]:
        """No engine answered: limits and malformed output escalate, crashes and timeouts may fall back.

        The heuristic never answers for an exhausted plan or a reply with no valid verdict: a fallback must
        not paper over them. The reason lists every engine, so the caller sees why each one did not answer.
        """
        if not failures:
            raise PlanLimitError("; ".join(hit.message for hit in limits), limits)
        if all(f.malformed for f in failures) and not limits:
            raise MalformedOutputError("; ".join(f.reason for f in failures))
        reason = "; ".join([*(hit.message for hit in limits), *(f.label() for f in failures)])
        if any(f.malformed for f in failures):
            raise ModelUnavailableError(f"{reason}; no allowed engine returned a valid verdict", limits)
        if not req.allow_fallback:
            raise ModelUnavailableError(f"{reason}; the request disallows fallback", limits)
        if self._offline is None:
            raise ModelUnavailableError(f"{reason}; no fallback provider is configured", limits)
        log.warning("cli_decide_fallback", engines=[f.engine for f in failures])
        draft, usage = await self._offline.decide(req)
        return draft, usage.model_copy(
            update={
                "fallback_reason": reason,
                "limit_reached": limits,
                "engine_failures": [f.label() for f in failures],
            }
        )

    async def _decide_with(
        self, engine: CliEngine, executable: str, req: DecisionRequest
    ) -> tuple[VerdictDraft, Usage]:
        schema = VerdictDraft.model_json_schema()
        prompt = cli_prompt(req, schema)
        argv = engine.argv(executable, schema)
        reply = await self._run(engine, argv, prompt)
        usage = self._usage(engine, reply)
        try:
            return parse_verdict(reply.text), usage
        except DraftError as first:
            log.info("cli_output_retry", engine=engine.name, error=str(first))
            reply = await self._run(engine, argv, retry_prompt(prompt, first))
            usage = self._usage(engine, reply, usage)
            try:
                return parse_verdict(reply.text), usage
            except DraftError as second:
                raise MalformedOutputError(
                    f"{engine.name} returned no valid verdict after one retry: {second}"
                ) from None

    async def _run(self, engine: CliEngine, argv: list[str], prompt: str) -> EngineReply:
        env = engine.env(os.environ if self._environ is None else self._environ)
        # An empty working directory: no project files, CLAUDE.md or settings for the CLI to pick up.
        cwd = await asyncio.to_thread(tempfile.mkdtemp, prefix="verdict-cli-")
        try:
            result = await self._runner(argv, engine.stdin(prompt), self._timeout_s, cwd, env)
        except TimeoutError:
            raise CliRunError(f"timed out after {self._timeout_s:g}s; the process was killed") from None
        except OSError as exc:
            raise CliRunError(f"could not start {engine.name} ({type(exc).__name__})") from None
        finally:
            await asyncio.to_thread(shutil.rmtree, cwd, ignore_errors=True)
        reply = engine.parse(result)
        if reply.error is None:
            return reply
        if is_limit_error(reply.error):
            hit = limit_hit(engine.name, reply.model or engine.model, reply.error)
            raise PlanLimitError(hit.message, [hit])
        log.warning(
            "cli_engine_failed",
            engine=engine.name,
            code=result.returncode,
            detail=self._redactor.redact(reply.error[-500:]).text,
        )
        raise CliRunError(f"exited with code {result.returncode}")

    def _usage(self, engine: CliEngine, reply: EngineReply, before: Usage | None = None) -> Usage:
        tokens_in = reply.input_tokens + (before.input_tokens if before else 0)
        tokens_out = reply.output_tokens + (before.output_tokens if before else 0)
        return Usage(
            provider=self.provider,
            model=reply.model or engine.model or engine.name,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=0.0,  # the plan pays; nothing is metered (see Usage.billing)
            billing="subscription",
            engine=engine.name,
        )


def build_cli_model(
    settings: Settings, offline_fallback: DecisionModel | None
) -> tuple[DecisionModel, list[str]]:
    engines, notes = make_engines(settings)
    if engines and not any(e.executable() for e in engines):
        notes.append("cli_engine_not_found:" + ",".join(e.name for e in engines))
    model = CliDecisionModel(
        engines,
        offline_fallback=offline_fallback,
        timeout_s=settings.cli_timeout_s,
        deadline_s=settings.cli_deadline_s,
    )
    return model, notes

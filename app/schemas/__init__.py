"""Public contract shared by the engine, API, UI, CLI and evals."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from app.core.language import MAX_LANGUAGE_CHARS, normalize_language
from app.core.scopes import MAX_EXCLUDES, MAX_SCOPES, normalize_excludes, normalize_scopes, scope_tree

MAX_CONTEXT_CHARS = 60_000
MAX_ENGINES = 8
_ENGINE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# rule: ADRs, standards, decision registers, human rulings; the only basis for a decision and for citations.
# context: PR descriptions, reviews, backlog tasks, bot comments; background shown to the model, never cited.
Authority = Literal["rule", "context"]
# Which retrieval query found a citation (ADR-A24). `context` and `path` come from the request's context
# (diff, PR description, logs); the others from the question itself or a search the model chose to run.
QueryKind = Literal["question", "options", "context", "path", "tool"]
QUESTION_QUERIES: frozenset[str] = frozenset({"question", "options", "tool"})
# added: a new source; updated: content, layer or ingest format changed, re-embedded;
# unchanged: the stored content hash matches, nothing was embedded.
IngestStatus = Literal["added", "updated", "unchanged"]
# api: metered per-token spend; subscription: a CLI on the user's plan; none: offline model, nothing billed.
Billing = Literal["api", "subscription", "none"]
# usage_limit: a subscription window is spent (a CLI engine's plan); rate_limit: the provider answered 429 /
# RESOURCE_EXHAUSTED and the call failed; budget: DAILY_BUDGET_USD is spent, metered models are not used.
LimitKind = Literal["usage_limit", "rate_limit", "budget"]
# agree: the human decided as the verdict (for ESCALATED: its recommendation) said. override: differently.
FeedbackOutcome = Literal["agree", "override"]
MAX_OPTIONS = 6


class Mode(StrEnum):
    PR_DECISION = "pr_decision"
    INCIDENT_TRIAGE = "incident_triage"


class Decision(StrEnum):
    APPROVED = "APPROVED"  # proceed: the chosen option / proposed fix is safe to apply
    REJECTED = "REJECTED"  # do not proceed: conflicts with knowledge base rules
    ESCALATED = "ESCALATED"  # safe failure mode: a human must decide


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


Basis = Literal["direct", "analogy", "none"]
BASIS_VALUES: tuple[str, ...] = ("direct", "analogy", "none")
BASIS_LABELS = {"direct": "a rule applies directly", "analogy": "by analogy to a rule", "none": "no rule"}
BASIS_UNKNOWN = "unknown"  # the stats group for verdicts without a basis (errors, stored before the field)


def parse_basis(value: object) -> str | None:
    """A model's `basis`, case-insensitive; anything else (or missing) is None, never an error: the field is
    a signal for the caller, so a sloppy value must not turn a verdict into malformed output."""
    text = str(value).strip().lower() if value is not None else ""
    return text if text in BASIS_VALUES else None


class SourceRef(BaseModel):
    """Where the request came from (coding agent, repo, PR, task). Free-form, never trusted."""

    agent: str | None = Field(default=None, max_length=100, examples=["claude-code"])
    repo: str | None = Field(default=None, max_length=200)
    pr: str | None = Field(default=None, max_length=100)
    task_id: str | None = Field(default=None, max_length=100)
    url: str | None = Field(default=None, max_length=500)


class WorkItemContext(BaseModel):
    """Input: one decision or incident to rule on."""

    mode: Mode = Mode.PR_DECISION
    title: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=4_000)
    context: str = Field(default="", max_length=MAX_CONTEXT_CHARS, description="Diff, logs, stack trace…")
    options: list[str] = Field(default_factory=list, max_length=MAX_OPTIONS)
    source: SourceRef = Field(default_factory=SourceRef)
    scopes: list[str] = Field(
        default_factory=list,
        max_length=MAX_SCOPES,
        description="Knowledge scopes (folders) to answer from, e.g. ['payments']. Empty: the whole base.",
        examples=[["payments"], ["payments/checkout", "platform"]],
    )
    context_scopes: list[str] = Field(
        default_factory=list,
        max_length=MAX_SCOPES,
        description="Scopes to take background from: documents of the `context` layer (PR descriptions, "
        "reviews, tasks). Shown to the model as additional information, never cited. Empty: no background.",
        examples=[["payments/prs", "payments/reviews"]],
    )
    allow_fallback: bool = Field(
        default=True,
        description="False: if the configured model fails or the daily budget is spent, escalate instead of "
        "answering with a fallback model.",
    )
    exclude_sources: list[str] = Field(
        default_factory=list,
        max_length=MAX_EXCLUDES,
        description="Documents never to cite: paths or globs relative to the knowledge base, e.g. the "
        "PR or issue export the question came from. Its text belongs in `context`, not in the grounding.",
        examples=[["prs/pr-121-*", "backlog/issue-026.md"]],
    )

    allowed_engines: list[str] = Field(
        default_factory=list,
        max_length=MAX_ENGINES,
        description="CLI engines this verdict may use (LLM_PROVIDER=cli), e.g. the ones whose subscription "
        "window the caller still has room in. Empty: any configured engine. None of them available, or the "
        "engine reports an exhausted plan: ESCALATED, never a silent fallback. Ignored by API providers.",
        examples=[["claude"], ["antigravity", "copilot"]],
    )

    language: str | None = Field(
        default=None,
        max_length=MAX_LANGUAGE_CHARS,
        description="BCP 47 tag of the language to write reasoning, recommended actions, the PR comment and "
        "the ADR draft in, e.g. 'pl'. Decision and risk values, JSON keys and cited file names stay as they "
        "are. Empty: the model's default (English). The offline heuristic always answers in English.",
        examples=["pl", "de", "pt-BR"],
    )

    @field_validator("scopes", "context_scopes")
    @classmethod
    def _normalize_scopes(cls, value: list[str]) -> list[str]:
        return normalize_scopes(value)

    @field_validator("allowed_engines")
    @classmethod
    def _normalize_engines(cls, value: list[str]) -> list[str]:
        names = list(dict.fromkeys(v.strip().lower() for v in value if v.strip()))
        if bad := [n for n in names if not _ENGINE_NAME.match(n)]:
            raise ValueError(f"invalid engine name(s): {', '.join(bad)}")
        return names

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str | None) -> str | None:
        return normalize_language(value)

    @field_validator("exclude_sources")
    @classmethod
    def _normalize_excludes(cls, value: list[str]) -> list[str]:
        return normalize_excludes(value)


class Citation(BaseModel):
    source: str  # file path relative to the knowledge base, e.g. "ADR-001-tech-stack.md"
    heading: str = ""
    snippet: str = ""
    score: float = 0.0
    authority: Authority = "rule"
    # The retrieval queries that found it. Shared context (one PR description, several questions) matches
    # the same rules every time, so a rule found only through it cannot ground a verdict (ADR-A24).
    matched_by: list[QueryKind] = Field(default_factory=list)

    def answers_question(self) -> bool:
        """Found by the question, its options or a tool search. No provenance (a citation built outside
        retrieval, or a verdict stored before ADR-A24) counts as before."""
        return not self.matched_by or not QUESTION_QUERIES.isdisjoint(self.matched_by)


class ToolCallRecord(BaseModel):
    name: str
    args: dict[str, object] = Field(default_factory=dict)
    result_summary: str = ""


class TraceStep(BaseModel):
    node: str
    status: str = "ok"  # ok | skipped | error | escalated
    duration_ms: float = 0.0
    detail: str = ""


class LimitHit(BaseModel):
    """A usage, rate or budget limit that kept a model from answering this verdict (ADR-A27)."""

    provider: str = Field(description="`cli`, `anthropic`, `google`, …: whose limit was hit.")
    engine: str | None = Field(default=None, description="The CLI engine (claude, gemini, …) for `cli`.")
    model: str | None = Field(default=None, description="The model, when known.")
    kind: LimitKind = Field(description="`usage_limit`, `rate_limit` or `budget`.")
    resets_at: datetime | None = Field(
        default=None,
        description="When the limit resets (UTC), if the engine or provider said so; null when unknown.",
    )
    retry_after_s: int | None = Field(
        default=None, description="The provider's retry hint in seconds, if it gave one."
    )
    message: str = Field(description="Our own short label; never raw CLI or provider output.")

    def key(self) -> tuple[str, str | None, str]:
        return (self.provider, self.engine, self.kind)


def merge_limits(*groups: Iterable[LimitHit]) -> list[LimitHit]:
    """One entry per (provider, engine, kind), first seen first; a later hit fills an unknown reset time."""
    merged: dict[tuple[str, str | None, str], LimitHit] = {}
    for hit in (h for group in groups for h in group):
        old = merged.get(hit.key())
        if old is None:
            merged[hit.key()] = hit
        elif old.resets_at is None and hit.resets_at is not None:
            merged[hit.key()] = old.model_copy(update={"resets_at": hit.resets_at})
    return list(merged.values())


class Usage(BaseModel):
    provider: str = "heuristic"
    model: str = "heuristic"
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = Field(
        default=0.0,
        description="Metered per-token API spend in USD. Calls billed to a subscription (`billing: "
        "subscription`) add nothing here: their price is the plan, not $0.",
    )
    cost_estimated: bool = Field(
        default=False,
        description="True when a model of this verdict is missing from the price database, so `cost_usd` "
        "used a default price of $3 / $15 per million input / output tokens. Treat the cost as approximate.",
    )
    fallback_reason: str | None = None  # set when the configured model failed and the offline model answered
    billing: Billing = Field(
        default="none",
        description="api: per-token API spend (counts against DAILY_BUDGET_USD); subscription: a coding-"
        "agent CLI on the user's plan, limited by the plan's usage windows; none: the offline model.",
    )
    engine: str | None = Field(
        default=None, description="The CLI engine that answered (claude, gemini, …) when provider is cli."
    )
    limit_reached: list[LimitHit] = Field(
        default_factory=list,
        description="Every engine or provider that hit a usage, rate or budget limit during this verdict, "
        "also when another engine answered. Pause those until `resets_at` instead of parsing "
        "`escalation_reason`.",
    )
    engine_failures: list[str] = Field(
        default_factory=list,
        description="CLI engines that failed (crashed, timed out or returned no valid verdict) before "
        "`engine` answered or the verdict escalated, as `cli/<engine>: <reason>`. Each one handed the "
        "question to the next allowed engine. Usage limits are in `limit_reached`, not here.",
    )
    output_retries: int = Field(
        default=0,
        description="Times an API model was asked again because its decide reply had no valid structured "
        "verdict (at most 1, ADR-A31). Tokens and cost of every attempt are counted above.",
    )

    def model_id(self) -> str:
        """`cli/claude` for a CLI engine, else the provider: who actually answered."""
        return f"{self.provider}/{self.engine}" if self.provider == "cli" and self.engine else self.provider

    def engine_events(self) -> list[str]:
        """Limits hit and engines that failed during this verdict, one short line each (never raw output)."""
        return [hit.message for hit in self.limit_reached] + self.engine_failures

    def cost_label(self) -> str:
        """`$0.0123`, or `subscription` when nothing was metered and a plan paid for the call."""
        if self.billing == "subscription" and self.cost_usd == 0:
            return "subscription"
        return f"${self.cost_usd:.4f}"


MAX_EXCLUDED_LISTED = 50  # documents named in VerdictResult.excluded_sources; the trace has the count


class VerdictResult(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    mode: Mode
    title: str
    decision: Decision
    chosen_option: str | None = None
    chosen_option_index: int | None = Field(
        default=None,
        description="0-based index into the request's `options` of the option to PURSUE: the one approved; "
        "when ESCALATED, the one recommended; when REJECTED, the alternative to pursue instead (null when "
        "the verdict recommends none). Null when no options were given or none fits.",
    )
    rejected_option_index: int | None = Field(
        default=None,
        description="REJECTED only: 0-based index of the option the verdict rejects (null when it rejects "
        "the proposal as a whole). Never equal to `chosen_option_index`.",
    )
    rejected_option: str | None = Field(
        default=None,
        description="The rejected option's text (PII-redacted), when `rejected_option_index` is set.",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    risk_level: RiskLevel
    reasoning: str
    recommended_actions: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)  # rule layer only
    context_used: list[Citation] = Field(
        default_factory=list,
        description="Background from `context_scopes` shown to the model: not rules, never a basis.",
    )
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    pr_comment_markdown: str = ""
    adr_markdown: str | None = None
    adr_source: str | None = Field(
        default=None, description="Knowledge-base source id the human ruling's ADR was indexed under."
    )
    adr_path: str | None = Field(
        default=None, description="File the human ruling's ADR was written to (under DATA_DIR)."
    )
    escalation_reason: str | None = None
    injection_detected: bool = False
    redactions: dict[str, int] = Field(default_factory=dict)
    trace: list[TraceStep] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    latency_ms: float = 0.0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolution: EscalationResolution | None = None
    scopes: list[str] = Field(default_factory=list)  # knowledge scopes searched; empty = whole knowledge base
    language: str | None = Field(
        default=None,
        description="The language the answer was asked in: the request's `language`, else the server's "
        "DEFAULT_RESPONSE_LANGUAGE; null when neither is set.",
    )
    options: list[str] = Field(
        default_factory=list, description="The request's options (PII-redacted), in request order."
    )
    feedback: RecordedFeedback | None = Field(
        default=None, description="The latest human feedback on this verdict (agree / override)."
    )
    source: SourceRef = Field(
        default_factory=SourceRef,
        description="The request's `source` (agent, repo, PR, task, URL), PII-redacted. Empty on verdicts "
        "stored before it was recorded.",
    )
    context_truncated_at: int | None = Field(
        default=None,
        description="Set when the (redacted) context was longer than PROMPT_CONTEXT_CHARS: the model saw "
        "only this many leading characters. None: the whole context reached the model.",
    )
    excluded_sources: list[str] = Field(
        default_factory=list,
        max_length=MAX_EXCLUDED_LISTED,
        description="Knowledge-base documents the request's `exclude_sources` matched (globs resolved), "
        f"sorted, at most {MAX_EXCLUDED_LISTED}. They were kept out of retrieval: never cited and never "
        "shown to the model as a rule or as background.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Problems with the request that did not stop the verdict, e.g. a `context_scopes` entry "
        "with no documents (no background from it), or a `scopes` entry with no documents: the verdict is "
        "decided from the other scopes, and escalates only when none of the requested scopes exist.",
    )
    basis: Basis | None = Field(
        default=None,
        description="How the cited rules support the decision: `direct` (a rule addresses this situation "
        "explicitly), `analogy` (a rule is extended to a case it does not name), `none` (no rule supports "
        "it). A signal for the caller's own policy: it never changes the decision, confidence or gate. "
        "Null when unknown (e.g. an internal error, or verdicts stored before the field).",
    )

    def option_at(self, index: int | None) -> str | None:
        """The request option at a 0-based `index` (None for None). ValueError when it is out of range."""
        if index is None:
            return None
        if not 0 <= index < len(self.options):
            raise ValueError(
                f"chosen_option_index {index} is outside the verdict's options (0-{len(self.options) - 1})"
                if self.options
                else f"chosen_option_index {index} given, but the verdict's request had no options"
            )
        return self.options[index]


class IngestedDocument(BaseModel):
    source: str
    chunks: int
    authority: Authority = "rule"
    status: IngestStatus = "added"
    redactions: dict[str, int] = Field(default_factory=dict)
    injection_markers: list[str] = Field(
        default_factory=list,
        description="Prompt-injection markers found in the document. A flagged document is stored as "
        "`context` and never retrieved, so it cannot ground or reach a verdict (ADR-A38).",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Why the stored layer differs from what the document asked for: injection markers, "
        "or `authority: rule` ignored in an upload inside KNOWLEDGE_CONTEXT_SCOPES (ADR-A38).",
    )


class DocumentStats(BaseModel):
    """What one knowledge-base document contributes to retrieval (Knowledge tab, GET /api/v1/knowledge)."""

    source: str
    title: str
    kind: str  # ADR | Runbook | Standard | Human ruling | Doc
    scope: str = ""  # folder-based knowledge scope; "" = company-wide
    authority: Authority = "rule"
    sections: int
    chunks: int
    words: int
    injection_markers: list[str] = Field(
        default_factory=list,
        description="Prompt-injection markers found at ingest; non-empty: stored as context, never retrieved",
    )


class ScopeInfo(BaseModel):
    """One knowledge scope and its document counts (MCP `list_scopes`, GET /api/v1/knowledge/scopes)."""

    scope: str = Field(description='Folder path; "" is the company-wide root')
    documents: int = Field(description="Documents in this scope and below it")
    rules: int = Field(default=0, description="Of those, rule documents: a basis for verdicts")
    context: int = Field(default=0, description="Of those, context documents: background, never a basis")


def scope_counts(stats: Sequence[DocumentStats]) -> list[ScopeInfo]:
    """Every scope with a document, plus its parents and the root, counting each document in all of them."""
    counts: dict[str, dict[Authority, int]] = {"": {"rule": 0, "context": 0}}
    for s in stats:
        for scope in ["", *scope_tree(s.scope)]:
            layers = counts.setdefault(scope, {"rule": 0, "context": 0})
            layers[s.authority] += 1
    return [
        ScopeInfo(scope=k, documents=n["rule"] + n["context"], rules=n["rule"], context=n["context"])
        for k, n in sorted(counts.items())
    ]


class IngestReport(BaseModel):
    documents: list[IngestedDocument] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    pruned: list[str] = Field(default_factory=list)  # sources removed because their file no longer exists
    duration_ms: float = 0.0

    @property
    def total_chunks(self) -> int:
        return sum(d.chunks for d in self.documents)

    def _count(self, status: IngestStatus) -> int:
        return sum(1 for d in self.documents if d.status == status)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def added(self) -> int:
        return self._count("added")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def updated(self) -> int:
        return self._count("updated")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def unchanged(self) -> int:
        return self._count("unchanged")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def flagged(self) -> int:
        """Documents with prompt-injection markers: stored as context and never retrieved (ADR-A38)."""
        return sum(1 for d in self.documents if d.injection_markers)


class EscalationResolution(BaseModel):
    """A human ruling on an escalated verdict. Written back to the knowledge base as an ADR."""

    chosen_option: str = Field(min_length=1, max_length=500)
    note: str = Field(default="", max_length=4_000)
    resolved_by: str = Field(default="human", max_length=100)
    resolved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class VerdictFeedback(BaseModel):
    """Did the human decide the way the verdict said? Stored with the verdict; never touches the KB."""

    outcome: FeedbackOutcome = Field(
        description="agree: the human decided as the verdict (for ESCALATED: its recommendation) said. "
        "override: the human decided differently."
    )
    chosen_option_index: int | None = Field(
        default=None,
        ge=0,
        lt=MAX_OPTIONS,
        description="What the human chose: a 0-based index into the verdict request's `options`.",
    )
    note: str = Field(default="", max_length=4_000)
    given_by: str = Field(default="human", max_length=100)


class RecordedFeedback(VerdictFeedback):
    """Feedback as stored: PII-redacted, with the chosen option's text and the time it was recorded."""

    chosen_option: str | None = None
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AgreementStats(BaseModel):
    """Feedback counts for a group of verdicts."""

    verdicts: int = 0
    agree: int = 0
    override: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def without_feedback(self) -> int:
        return self.verdicts - self.agree - self.override

    @computed_field  # type: ignore[prop-decorator]
    @property
    def agreement_rate(self) -> float | None:
        """agree / (agree + override); null while no verdict in the group has feedback."""
        rated = self.agree + self.override
        return round(self.agree / rated, 4) if rated else None

    def add(self, outcome: str | None, count: int) -> None:
        self.verdicts += count
        if outcome == "agree":
            self.agree += count
        elif outcome == "override":
            self.override += count


class FeedbackStats(BaseModel):
    """How often humans agreed with verdicts: overall, per decision and per risk level."""

    overall: AgreementStats = Field(default_factory=AgreementStats)
    by_decision: dict[Decision, AgreementStats] = Field(
        default_factory=lambda: {d: AgreementStats() for d in Decision}
    )
    by_risk_level: dict[RiskLevel, AgreementStats] = Field(
        default_factory=lambda: {r: AgreementStats() for r in RiskLevel}
    )
    by_basis: dict[str, AgreementStats] = Field(
        default_factory=lambda: {b: AgreementStats() for b in (*BASIS_VALUES, BASIS_UNKNOWN)},
        description="Per `basis`: `direct`, `analogy`, `none`, and `unknown` for verdicts without one.",
    )

    @classmethod
    def from_counts(cls, counts: Iterable[tuple[str, str, str | None, str | None, int]]) -> FeedbackStats:
        """Build from (decision, risk_level, basis, feedback outcome, number of verdicts) rows; basis and
        outcome may be None."""
        stats = cls()
        for decision, risk, basis, outcome, count in counts:
            stats.overall.add(outcome, count)
            stats.by_decision[Decision(decision)].add(outcome, count)
            stats.by_risk_level[RiskLevel(risk)].add(outcome, count)
            stats.by_basis[basis if basis in BASIS_VALUES else BASIS_UNKNOWN].add(outcome, count)
        return stats


class CliEngineInfo(BaseModel):
    name: str = Field(
        description="Engine name as used in `allowed_engines` (claude, antigravity, gemini, copilot, codex)."
    )
    model: str | None = Field(default=None, description="Model passed to the CLI; null: the CLI's default.")
    timeout_s: float = Field(description="Cap on one run of this CLI (CLI_TIMEOUT_S).")


class ServerConfig(BaseModel):
    """`GET /api/v1/config`: what a client needs to validate itself against this server. Never secrets."""

    version: str
    provider: str = Field(description="LLM_PROVIDER: `anthropic`, `google`, `cli` or `heuristic`.")
    model: str | None = Field(default=None, description="The API model; null for `cli` and `heuristic`.")
    fallback_models: list[str] = Field(
        default_factory=list, description="Models tried after the primary on a provider error (same vendor)."
    )
    fallback_provider: str = Field(description="FALLBACK_PROVIDER: the offline model behind every provider.")
    cli_engines: list[CliEngineInfo] = Field(
        default_factory=list,
        description="CLI_ENGINES in the order they are tried; empty unless the provider is `cli`.",
    )
    cli_deadline_s: float | None = Field(
        default=None, description="Cap on the decide stage across every CLI engine tried; `cli` only."
    )
    llm_deadline_s: float = Field(description="Cap on each API LLM stage, retries and fallbacks included.")
    llm_max_retries: int
    max_tool_iterations: int
    max_context_chars: int = Field(description="Largest `context` a request may carry.")
    prompt_context_chars: int = Field(description="The part of `context` the model reads; more is cut.")
    retrieval_mode: str = Field(description="`hybrid` (dense + lexical) or `dense`.")
    retrieval_k: int
    snippet_chars: int
    section_chars: int
    max_citations: int = Field(
        description="Citations per verdict (more for CLI engines, which get them upfront)."
    )
    max_citations_per_source: int
    embedding_backend: str
    embedding_model: str
    embedding_min_score: float | None = Field(
        default=None, description="Score a rule passage needs to ground a verdict; null when unknown."
    )
    min_confidence: float = Field(description="Below this confidence a verdict escalates.")
    default_response_language: str | None = None
    adr_writeback: bool
    telemetry_backend: str = Field(description="The tracing backend in effect (`none` when switched off).")
    worst_case_verdict_s: float = Field(description="Longest a verdict can take on the server.")
    recommended_client_timeout_s: float = Field(
        description="Set the client's HTTP timeout at least this high, or a slow verdict is cut off."
    )
    latest_version: str | None = Field(
        default=None,
        description="The latest release on GitHub (UPDATE_CHECK); null while the check is off or unanswered.",
    )
    update_available: bool | None = Field(
        default=None, description="True when `latest_version` is newer than `version`; null when unknown."
    )


def _percentile(sorted_values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (q in 0..1) of an ascending list; None when it is empty."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(len(sorted_values) * q))  # at least the first value
    return round(sorted_values[rank - 1], 1)


def _utc(value: datetime | None) -> datetime | None:
    """A naive datetime is taken as UTC, so `since=2026-12-01T00:00` means the same on every server."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class VerdictFilter(BaseModel):
    """Narrows the stored verdicts that a list, the agreement stats or the summary cover.

    Every field is optional and all given ones must match. `agent` is the request's `source.agent`, so a
    runner's verdicts can be told apart from manual tests; verdicts stored before `source` was recorded have
    no agent and never match an `agent` filter.
    """

    agent: str | None = Field(default=None, min_length=1, max_length=100, description="`source.agent`.")
    scope: str | None = Field(
        default=None, min_length=1, max_length=200, description="A knowledge scope the verdict searched."
    )
    mode: Mode | None = None
    provider: str | None = Field(
        default=None, min_length=1, max_length=50, description="`usage.provider`, e.g. `cli` or `google`."
    )
    basis: Basis | None = Field(
        default=None, description="`basis`: `direct`, `analogy` or `none`; verdicts without one never match."
    )
    since: datetime | None = Field(default=None, description="Created at or after (naive = UTC).")
    until: datetime | None = Field(default=None, description="Created before (naive = UTC).")

    @field_validator("since", "until")
    @classmethod
    def _as_utc(cls, value: datetime | None) -> datetime | None:
        return _utc(value)

    @model_validator(mode="after")
    def _ordered(self) -> VerdictFilter:
        if self.since and self.until and self.since >= self.until:
            raise ValueError("`since` must be earlier than `until`")
        return self

    def is_empty(self) -> bool:
        return not any(getattr(self, name) is not None for name in type(self).model_fields)

    def matches(self, verdict: VerdictResult) -> bool:
        """The same rules the SQLite store applies in SQL (used by in-memory engines and tests)."""
        created = _utc(verdict.created_at)
        return (
            (self.agent is None or verdict.source.agent == self.agent)
            and (self.scope is None or self.scope in verdict.scopes)
            and (self.mode is None or verdict.mode == self.mode)
            and (self.provider is None or verdict.usage.provider == self.provider)
            and (self.basis is None or verdict.basis == self.basis)
            and (self.since is None or (created is not None and created >= self.since))
            and (self.until is None or (created is not None and created < self.until))
        )


class VerdictSummary(BaseModel):
    """Totals over the most recent stored verdicts (at most `window`): the UI's Stats tab."""

    window: int = Field(description="The most recent verdicts this summary covers, at most.")
    verdicts: int = 0
    decisions: dict[Decision, int] = Field(default_factory=lambda: {d: 0 for d in Decision})
    latency_p50_ms: float | None = None
    latency_p95_ms: float | None = None
    cost_total_usd: float = 0.0
    models: dict[str, int] = Field(
        default_factory=dict, description="Verdicts per `provider/model` that answered, most used first."
    )
    fallbacks: int = Field(
        default=0, description="Verdicts the offline model answered after a model failure."
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def escalation_rate(self) -> float | None:
        return round(self.decisions[Decision.ESCALATED] / self.verdicts, 4) if self.verdicts else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cost_avg_usd(self) -> float | None:
        return round(self.cost_total_usd / self.verdicts, 6) if self.verdicts else None

    @classmethod
    def from_rows(
        cls, rows: Iterable[tuple[str, float, float, str, str, bool]], window: int
    ) -> VerdictSummary:
        """Build from (decision, latency_ms, cost_usd, provider, model, answered_by_fallback) rows."""
        summary = cls(window=window)
        latencies: list[float] = []
        models: dict[str, int] = {}
        for decision, latency_ms, cost_usd, provider, model, fallback in rows:
            summary.verdicts += 1
            summary.decisions[Decision(decision)] += 1
            latencies.append(float(latency_ms or 0.0))
            summary.cost_total_usd += float(cost_usd or 0.0)
            key = f"{provider}/{model}"
            models[key] = models.get(key, 0) + 1
            summary.fallbacks += bool(fallback)
        latencies.sort()
        summary.latency_p50_ms = _percentile(latencies, 0.5)
        summary.latency_p95_ms = _percentile(latencies, 0.95)
        summary.cost_total_usd = round(summary.cost_total_usd, 6)
        summary.models = dict(sorted(models.items(), key=lambda kv: (-kv[1], kv[0])))
        return summary


VerdictResult.model_rebuild()

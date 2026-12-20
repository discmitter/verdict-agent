"""Public contract shared by the engine, API, UI, CLI and evals."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, computed_field, field_validator

from app.core.scopes import MAX_EXCLUDES, MAX_SCOPES, normalize_excludes, normalize_scopes, scope_tree

MAX_CONTEXT_CHARS = 60_000
MAX_ENGINES = 8
_ENGINE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# rule: ADRs, standards, decision registers, human rulings; the only basis for a decision and for citations.
# context: PR descriptions, reviews, backlog tasks, bot comments; background shown to the model, never cited.
Authority = Literal["rule", "context"]
# added: a new source; updated: content, layer or ingest format changed, re-embedded;
# unchanged: the stored content hash matches, nothing was embedded.
IngestStatus = Literal["added", "updated", "unchanged"]
# api: metered per-token spend; subscription: a CLI on the user's plan; none: offline model, nothing billed.
Billing = Literal["api", "subscription", "none"]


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
    options: list[str] = Field(default_factory=list, max_length=6)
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
        examples=[["claude"], ["gemini", "copilot"]],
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


class ToolCallRecord(BaseModel):
    name: str
    args: dict[str, object] = Field(default_factory=dict)
    result_summary: str = ""


class TraceStep(BaseModel):
    node: str
    status: str = "ok"  # ok | skipped | error | escalated
    duration_ms: float = 0.0
    detail: str = ""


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
    fallback_reason: str | None = None  # set when the configured model failed and the offline model answered
    billing: Billing = Field(
        default="none",
        description="api: per-token API spend (counts against DAILY_BUDGET_USD); subscription: a coding-"
        "agent CLI on the user's plan, limited by the plan's usage windows; none: the offline model.",
    )
    engine: str | None = Field(
        default=None, description="The CLI engine that answered (claude, gemini, …) when provider is cli."
    )

    def cost_label(self) -> str:
        """`$0.0123`, or `subscription` when nothing was metered and a plan paid for the call."""
        if self.billing == "subscription" and self.cost_usd == 0:
            return "subscription"
        return f"${self.cost_usd:.4f}"


class VerdictResult(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    mode: Mode
    title: str
    decision: Decision
    chosen_option: str | None = None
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
    escalation_reason: str | None = None
    injection_detected: bool = False
    redactions: dict[str, int] = Field(default_factory=dict)
    trace: list[TraceStep] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    latency_ms: float = 0.0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolution: EscalationResolution | None = None
    scopes: list[str] = Field(default_factory=list)  # knowledge scopes searched; empty = whole knowledge base


class IngestedDocument(BaseModel):
    source: str
    chunks: int
    authority: Authority = "rule"
    status: IngestStatus = "added"
    redactions: dict[str, int] = Field(default_factory=dict)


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


class EscalationResolution(BaseModel):
    """A human ruling on an escalated verdict. Written back to the knowledge base as an ADR."""

    chosen_option: str = Field(min_length=1, max_length=500)
    note: str = Field(default="", max_length=4_000)
    resolved_by: str = Field(default="human", max_length=100)
    resolved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


VerdictResult.model_rebuild()

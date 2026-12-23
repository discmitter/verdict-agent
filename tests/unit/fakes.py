"""Offline test doubles for the API/UI/CLI surface: a FakeEngine implementing the VerdictEngine protocol."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.core.store import VerdictStore
from app.schemas import (
    Citation,
    Decision,
    DocumentStats,
    EscalationResolution,
    FeedbackStats,
    IngestedDocument,
    IngestReport,
    RecordedFeedback,
    RiskLevel,
    VerdictFeedback,
    VerdictFilter,
    VerdictResult,
    VerdictSummary,
    WorkItemContext,
)

TEST_API_KEY = secrets.token_hex(16)  # generated per run: no key is committed, not even a fake one


@dataclass
class FakeSettings:
    verdict_api_keys: list[str] = field(default_factory=lambda: [TEST_API_KEY])
    rate_limit_per_minute: int = 1_000
    idempotency_ttl_s: int = 86_400
    llm_provider: str = "heuristic"
    trusted_proxy_hops: int = 0
    telemetry_allowed: bool = True
    update_check: str = "off"  # never reaches GitHub from a test
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    tracing_backend: str = "auto"
    trace_content: str = "redacted"
    verdicts_db: str = ":memory:"


class FakeEngine:
    """Decision is driven by the title prefix: 'approve…', 'reject…', anything else escalates."""

    def __init__(self, delay_s: float = 0.0, verdict_store: VerdictStore | None = None) -> None:
        self.delay_s = delay_s
        self.verdict_store = verdict_store  # optional real SQLite store, to survive a simulated restart
        self.evaluate_calls = 0
        self.verdicts: dict[str, VerdictResult] = {}
        self.documents: dict[str, str] = {"ADR-001-tech-stack.md": "# Tech stack"}
        self.last_search_scopes: list[str] = []
        self.last_ctx: WorkItemContext | None = None
        self.reindex_calls: list[bool] = []
        self.knowledge_dir_missing = False

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        self.evaluate_calls += 1
        self.last_ctx = ctx
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        title = ctx.title.lower()
        if title.startswith("approve"):
            decision, risk = Decision.APPROVED, RiskLevel.LOW
        elif title.startswith("reject"):
            decision, risk = Decision.REJECTED, RiskLevel.MEDIUM
        else:
            decision, risk = Decision.ESCALATED, RiskLevel.HIGH
        verdict = VerdictResult(
            mode=ctx.mode,
            title=ctx.title,
            decision=decision,
            chosen_option=ctx.options[0] if ctx.options else None,
            confidence=0.85 if decision != Decision.ESCALATED else 0.4,
            risk_level=risk,
            reasoning="fake reasoning",
            citations=[Citation(source="ADR-001-tech-stack.md", heading="Libraries", score=0.9)],
            escalation_reason="high risk" if decision == Decision.ESCALATED else None,
            options=ctx.options,
            scopes=ctx.scopes,
            source=ctx.source,
        )
        self.verdicts[verdict.id] = verdict
        if self.verdict_store is not None:
            self.verdict_store.save(verdict)
        return verdict

    def ingest_markdown(self, files: dict[str, str]) -> IngestReport:
        self.documents.update(files)
        return IngestReport(documents=[IngestedDocument(source=name, chunks=1) for name in files])

    def reindex(self, prune: bool = False) -> IngestReport:
        self.reindex_calls.append(prune)
        if self.knowledge_dir_missing:
            raise FileNotFoundError("knowledge directory not found")
        docs = [
            IngestedDocument(source="ADR-001-tech-stack.md", chunks=2, status="unchanged"),
            IngestedDocument(source="ADR-002-new.md", chunks=1, status="added"),
        ]
        return IngestReport(documents=docs, pruned=["old.md"] if prune else [], duration_ms=12.5)

    def search(self, query: str, k: int = 5, scopes: Sequence[str] = ()) -> list[Citation]:
        self.last_search_scopes = list(scopes)
        return [Citation(source=name, heading="", score=0.5) for name in list(self.documents)[:k]]

    def list_documents(self) -> list[str]:
        return sorted(self.documents)

    def document_stats(self) -> list[DocumentStats]:
        return [
            DocumentStats(
                source=name,
                title=name,
                kind="Doc",
                scope=name.rpartition("/")[0],
                authority="context" if "authority: context" in text else "rule",
                sections=1,
                chunks=1,
                words=len(text.split()),
            )
            for name, text in sorted(self.documents.items())
        ]

    def get_verdict(self, verdict_id: str) -> VerdictResult | None:
        if self.verdict_store is not None:
            return self.verdict_store.get(verdict_id)
        return self.verdicts.get(verdict_id)

    def list_verdicts(
        self, *, escalated_only: bool = False, limit: int = 50, filters: VerdictFilter | None = None
    ) -> list[VerdictResult]:
        items = [v for v in self._matching(filters) if not escalated_only or v.decision == Decision.ESCALATED]
        return items[:limit]

    def _matching(self, filters: VerdictFilter | None) -> list[VerdictResult]:
        return [v for v in self.verdicts.values() if filters is None or filters.matches(v)]

    def verdict_agents(self) -> list[str]:
        return list(dict.fromkeys(v.source.agent for v in self.verdicts.values() if v.source.agent))

    def resolve_escalation(self, verdict_id: str, resolution: EscalationResolution) -> VerdictResult:
        source = f"ADR-resolution-{verdict_id[:8]}.md"
        verdict = self.verdicts[verdict_id].model_copy(
            update={"resolution": resolution, "adr_source": source}
        )
        self.verdicts[verdict_id] = verdict
        self.documents[source] = resolution.note
        return verdict

    def record_feedback(self, verdict_id: str, feedback: VerdictFeedback) -> VerdictResult:
        verdict = self.verdicts[verdict_id]
        recorded = RecordedFeedback(
            **feedback.model_dump(), chosen_option=verdict.option_at(feedback.chosen_option_index)
        )
        self.verdicts[verdict_id] = verdict.model_copy(update={"feedback": recorded})
        return self.verdicts[verdict_id]

    def verdict_summary(self, window: int = 1_000, filters: VerdictFilter | None = None) -> VerdictSummary:
        recent = self._matching(filters)[-window:]
        return VerdictSummary.from_rows(
            (
                (
                    v.decision,
                    v.latency_ms,
                    v.usage.cost_usd,
                    v.usage.provider,
                    v.usage.model,
                    v.usage.fallback_reason is not None,
                )
                for v in recent
            ),
            window=window,
        )

    def feedback_stats(self, filters: VerdictFilter | None = None) -> FeedbackStats:
        return FeedbackStats.from_counts(
            (v.decision, v.risk_level, v.basis, v.feedback.outcome if v.feedback else None, 1)
            for v in self._matching(filters)
        )

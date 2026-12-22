"""Engine contract. API, UI, CLI and evals depend only on this protocol, never on graph internals."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.schemas import (
    Citation,
    DocumentStats,
    EscalationResolution,
    FeedbackStats,
    IngestReport,
    VerdictFeedback,
    VerdictFilter,
    VerdictResult,
    VerdictSummary,
    WorkItemContext,
)


class VerdictEngine(Protocol):
    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        """Run the full workflow. Never raises on model/tool failures: returns an ESCALATED verdict."""
        ...

    def ingest_markdown(self, files: dict[str, str]) -> IngestReport:
        """Index Markdown documents ({relative_path: content}). Content is PII-redacted before storage.

        A document whose content hash is already stored is reported `unchanged` and not embedded again.
        """
        ...

    def reindex(self, prune: bool = False) -> IngestReport:
        """Incrementally re-index the server's KNOWLEDGE_DIR; `prune` drops its documents whose file is gone.

        Uploaded documents and human rulings are never pruned. Raises FileNotFoundError without the folder.
        """
        ...

    def search(self, query: str, k: int = 5, scopes: Sequence[str] = ()) -> list[Citation]:
        """Retrieval inspector: what the agent would see for this query (within `scopes`, if given)."""
        ...

    def list_documents(self) -> list[str]: ...

    def document_stats(self) -> list[DocumentStats]:
        """Per-document title, kind, scope and section/chunk/word counts, sorted by source."""
        ...

    def get_verdict(self, verdict_id: str) -> VerdictResult | None: ...

    def list_verdicts(
        self, *, escalated_only: bool = False, limit: int = 50, filters: VerdictFilter | None = None
    ) -> list[VerdictResult]:
        """Newest first; `filters` narrows by agent, scope, mode, provider and time."""
        ...

    def verdict_agents(self) -> list[str]:
        """Distinct `source.agent` values of stored verdicts, most recently seen first."""
        ...

    def resolve_escalation(self, verdict_id: str, resolution: EscalationResolution) -> VerdictResult:
        """Record a human ruling; with ADR_WRITEBACK (default) also write and index it as an ADR."""
        ...

    def record_feedback(self, verdict_id: str, feedback: VerdictFeedback) -> VerdictResult:
        """Store whether the human agreed (any decision; latest wins). Never writes to the knowledge base.

        Raises KeyError for an unknown id, ValueError for an option index outside the request's options.
        """
        ...

    def feedback_stats(self, filters: VerdictFilter | None = None) -> FeedbackStats:
        """Agreement rate overall, per decision and per risk level, and how many verdicts lack feedback."""
        ...

    def verdict_summary(self, window: int = 1_000, filters: VerdictFilter | None = None) -> VerdictSummary:
        """Decisions, latency p50/p95, cost, models and fallbacks over the `window` most recent verdicts."""
        ...


def get_engine(seed: bool | None = None) -> VerdictEngine:
    """Process-wide engine singleton, built from settings. Implemented in app.graph.service.

    `seed` overrides SEED_ON_STARTUP when this call builds the engine (`verdict reindex` reports its own run).
    """
    from app.graph.service import get_default_engine

    return get_default_engine(seed)

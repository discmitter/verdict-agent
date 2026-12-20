"""Engine contract. API, UI, CLI and evals depend only on this protocol, never on graph internals."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.schemas import (
    Citation,
    DocumentStats,
    EscalationResolution,
    IngestReport,
    VerdictResult,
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

    def list_verdicts(self, *, escalated_only: bool = False, limit: int = 50) -> list[VerdictResult]: ...

    def resolve_escalation(self, verdict_id: str, resolution: EscalationResolution) -> VerdictResult:
        """Record a human ruling and feed it back into the knowledge base as an ADR (learning loop)."""
        ...


def get_engine(seed: bool | None = None) -> VerdictEngine:
    """Process-wide engine singleton, built from settings. Implemented in app.graph.service.

    `seed` overrides SEED_ON_STARTUP when this call builds the engine (`verdict reindex` reports its own run).
    """
    from app.graph.service import get_default_engine

    return get_default_engine(seed)

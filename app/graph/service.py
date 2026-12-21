"""`GraphVerdictEngine`: the VerdictEngine implementation behind API, UI, CLI and evals."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from string import Template
from time import perf_counter
from typing import Any
from uuid import uuid4

import structlog

from app.core import telemetry
from app.core.budget import BudgetGuard
from app.core.config import Settings, get_settings
from app.core.llm import DecisionModel, UnavailableModel, add_usage, build_decision_model
from app.core.logging import configure_logging, get_logger
from app.core.redaction import PIIRedactor
from app.core.store import VerdictStore
from app.core.telemetry import enforce_telemetry_policy
from app.graph.markdown import load_adr_template, render_human_adr
from app.graph.nodes import GraphState, VerdictNodes
from app.graph.workflow import build_graph
from app.rag.embeddings import make_embedder
from app.rag.store import ORIGIN_KNOWLEDGE, ORIGIN_RULING, KnowledgeStore, make_qdrant_client
from app.schemas import (
    MAX_EXCLUDED_LISTED,
    Citation,
    Decision,
    DocumentStats,
    EscalationResolution,
    FeedbackStats,
    IngestReport,
    LimitHit,
    RecordedFeedback,
    RiskLevel,
    SourceRef,
    TraceStep,
    Usage,
    VerdictFeedback,
    VerdictFilter,
    VerdictResult,
    VerdictSummary,
    WorkItemContext,
    merge_limits,
)

log = get_logger(__name__)
# Providers that never spend per-token API money: the USD budget neither counts nor limits them.
UNMETERED_PROVIDERS = frozenset({"heuristic", "cli"})


class GraphVerdictEngine:
    def __init__(
        self,
        settings: Settings,
        store: KnowledgeStore,
        verdicts: VerdictStore,
        model: DecisionModel,
        budget: BudgetGuard,
        *,
        fallback_model: DecisionModel | None = None,
        model_notes: list[str] | None = None,
        redactor: PIIRedactor | None = None,
        adr_template: Template | None = None,
    ) -> None:
        from app.core.heuristic import HeuristicDecisionModel

        self.settings = settings
        self.store = store
        self.verdicts = verdicts
        self.budget = budget
        self.redactor = redactor or PIIRedactor()
        self._model = model
        self._fallback = fallback_model or HeuristicDecisionModel()
        self._model_notes = model_notes or []
        self._adr_template = adr_template
        self._budget_spent = UnavailableModel(
            f"daily budget of ${settings.daily_budget_usd:.2f} exceeded and the request disallows fallback"
        )
        self._graphs: dict[int, Any] = {}
        self._graph_lock = threading.Lock()

    # ---- evaluation ------------------------------------------------------------------------------
    def _select_model(self, ctx: WorkItemContext) -> tuple[DecisionModel, list[str]]:
        notes = list(self._model_notes)
        if ctx.allowed_engines and self._model.provider != "cli":
            notes.append("allowed_engines ignored: not a cli provider")
        if self._model.provider not in UNMETERED_PROVIDERS and self.budget.exceeded():
            model = self._fallback if ctx.allow_fallback else self._budget_spent
            return model, [*notes, "budget_exceeded"]
        return self._model, notes

    def _budget_limit(self) -> LimitHit:
        """The spent daily budget as data: the metered model is skipped until the UTC day ends."""
        now = datetime.now(UTC)
        midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        who = f"{self._model.provider}/{self._model.model}"
        return LimitHit(
            provider=self._model.provider,
            model=self._model.model,
            kind="budget",
            resets_at=midnight,
            message=f"daily budget of ${self.settings.daily_budget_usd:.2f} reached: {who} is not used "
            "until the UTC day ends",
        )

    def _graph_for(self, model: DecisionModel) -> Any:
        with self._graph_lock:
            key = id(model)
            if key not in self._graphs:
                self._graphs[key] = build_graph(VerdictNodes(self.settings, self.store, model, self.redactor))
            return self._graphs[key]

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        verdict_id = uuid4().hex
        if ctx.language is None and self.settings.default_response_language:
            ctx = ctx.model_copy(update={"language": self.settings.default_response_language})
        start = perf_counter()
        structlog.contextvars.bind_contextvars(verdict_id=verdict_id)
        try:
            with telemetry.verdict_span(verdict_id, ctx.mode.value) as span:
                verdict, question = await self._run(verdict_id, ctx, start)
                telemetry.finish_verdict(span, verdict, question)
            return verdict
        finally:
            structlog.contextvars.unbind_contextvars("verdict_id")

    async def _run(
        self, verdict_id: str, ctx: WorkItemContext, start: float
    ) -> tuple[VerdictResult, str | None]:
        """One verdict; also returns the redacted question, the only request text a trace may carry."""
        model, notes = self._select_model(ctx)
        pre = [
            TraceStep(
                node="select_model",
                detail=f"{model.provider}/{model.model}" + "".join(f"; {n}" for n in notes),
            )
        ]
        limits = [self._budget_limit()] if "budget_exceeded" in notes else []
        try:
            state: GraphState = await self._graph_for(model).ainvoke(
                {"ctx": ctx, "trace": pre, "limit_reached": limits}
            )
        except Exception as exc:  # defensive: the graph itself already converts node errors
            log.error("graph_failed", error=type(exc).__name__)
            state = {
                "trace": [*pre, TraceStep(node="graph", status="error", detail=type(exc).__name__)],
                "error": f"graph failed: {type(exc).__name__}",
                "limit_reached": limits,
            }
        verdict = self._assemble(verdict_id, ctx, state, model, start)
        await asyncio.to_thread(self._record, verdict)  # sqlite + budget file IO: off the event loop
        log.info(
            "verdict_completed",
            decision=verdict.decision.value,
            risk=verdict.risk_level.value,
            confidence=verdict.confidence,
            latency_ms=verdict.latency_ms,
            cost_usd=verdict.usage.cost_usd,
            billing=verdict.usage.billing,
            provider=verdict.usage.provider,
            engine=verdict.usage.engine,
            injection=verdict.injection_detected,
        )
        return verdict, state.get("question")

    def _record(self, verdict: VerdictResult) -> None:
        if verdict.usage.billing == "api":  # a subscription's price is the plan, not the USD budget
            self.budget.add(verdict.usage.cost_usd)
        self.verdicts.save(verdict)

    def _assemble(
        self, verdict_id: str, ctx: WorkItemContext, state: GraphState, model: DecisionModel, start: float
    ) -> VerdictResult:
        usage = Usage(provider=model.provider, model=model.model)
        for u in state.get("usage", []):
            usage = add_usage(usage, u)
        limits = merge_limits(usage.limit_reached, state.get("limit_reached", []))
        usage = usage.model_copy(update={"limit_reached": limits})
        outcome = state.get("outcome") or self._fallback_outcome(state)
        title = state.get("title") or self.redactor.redact(ctx.title).text
        options = state.get("options") or [self.redactor.redact(o).text for o in ctx.options]
        return VerdictResult(
            id=verdict_id,
            mode=ctx.mode,
            title=title,
            injection_detected=bool(state.get("injection_markers")),
            redactions=state.get("redactions", {}),
            tool_calls=state.get("tool_calls", []),
            trace=state.get("trace", []),
            usage=usage,
            latency_ms=round((perf_counter() - start) * 1000, 2),
            scopes=ctx.scopes,
            language=ctx.language,
            options=options,
            source=self._redacted_source(ctx.source),
            context_used=state.get("background", []),
            context_truncated_at=state.get("context_truncated_at"),
            excluded_sources=state.get("excluded_sources", [])[:MAX_EXCLUDED_LISTED],
            warnings=state.get("warnings", []),
            **outcome,
        )

    def _redacted_source(self, source: SourceRef) -> SourceRef:
        """The caller's free-form `source`, redacted like every other input before it is stored."""
        fields = source.model_dump()
        return SourceRef(**{k: self.redactor.redact(v).text if v else v for k, v in fields.items()})

    @staticmethod
    def _fallback_outcome(state: GraphState) -> dict[str, Any]:
        reason = f"internal error: {state.get('error') or 'workflow produced no outcome'}"
        return {
            "decision": Decision.ESCALATED,
            "chosen_option": None,
            "chosen_option_index": None,
            "confidence": 0.0,
            "risk_level": RiskLevel.HIGH,
            "reasoning": f"No automated decision was made: {reason}.",
            "recommended_actions": ["A human reviewer must decide."],
            "citations": state.get("citations", [])[:5],
            "pr_comment_markdown": f"### verdict-agent: ESCALATED — human decision required\n\n{reason}\n",
            "adr_markdown": None,
            "escalation_reason": reason,
        }

    # ---- knowledge base --------------------------------------------------------------------------
    def ingest_markdown(self, files: dict[str, str]) -> IngestReport:
        return self.store.ingest(files)

    def reindex(self, prune: bool = False) -> IngestReport:
        """Incrementally re-index KNOWLEDGE_DIR. Raises FileNotFoundError when it is not a directory."""
        return self.store.ingest_directory(self.settings.knowledge_dir, origin=ORIGIN_KNOWLEDGE, prune=prune)

    def search(self, query: str, k: int = 5, scopes: Sequence[str] = ()) -> list[Citation]:
        return self.store.search(query, k=max(1, min(k, 20)), scopes=scopes)

    def list_documents(self) -> list[str]:
        return self.store.list_documents()

    def document_stats(self) -> list[DocumentStats]:
        return self.store.document_stats()

    # ---- verdict history & learning loop ---------------------------------------------------------
    def get_verdict(self, verdict_id: str) -> VerdictResult | None:
        return self.verdicts.get(verdict_id)

    def list_verdicts(
        self, *, escalated_only: bool = False, limit: int = 50, filters: VerdictFilter | None = None
    ) -> list[VerdictResult]:
        return self.verdicts.list(escalated_only=escalated_only, limit=limit, filters=filters)

    def verdict_agents(self) -> list[str]:
        return self.verdicts.agents()

    def resolve_escalation(self, verdict_id: str, resolution: EscalationResolution) -> VerdictResult:
        """Raises KeyError for an unknown id and ValueError if the verdict was not escalated."""
        verdict = self.verdicts.get(verdict_id)
        if verdict is None:
            raise KeyError(verdict_id)
        if verdict.decision != Decision.ESCALATED:
            raise ValueError(f"verdict {verdict_id} is {verdict.decision.value}, not ESCALATED")
        resolution = resolution.model_copy(
            update={
                "chosen_option": self.redactor.redact(resolution.chosen_option).text,
                "note": self.redactor.redact(resolution.note).text,
                "resolved_by": self.redactor.redact(resolution.resolved_by).text,
            }
        )
        adr_id = f"ADR-HUMAN-{verdict.id[:8]}"
        adr = render_human_adr(verdict, resolution, adr_id, self._adr_template)
        source, path = self._write_back(verdict, adr_id, adr) if self.settings.adr_writeback else (None, None)
        updated = verdict.model_copy(
            update={"resolution": resolution, "adr_markdown": adr, "adr_source": source, "adr_path": path}
        )
        self.verdicts.save(updated)
        log.info("escalation_resolved", verdict_id=verdict.id, adr=source)
        return updated

    def record_feedback(self, verdict_id: str, feedback: VerdictFeedback) -> VerdictResult:
        """Raises KeyError for an unknown id, ValueError for an option index outside the request's options."""
        verdict = self.verdicts.get(verdict_id)
        if verdict is None:
            raise KeyError(verdict_id)
        recorded = RecordedFeedback(
            outcome=feedback.outcome,
            chosen_option_index=feedback.chosen_option_index,
            chosen_option=verdict.option_at(feedback.chosen_option_index),  # stored options are redacted
            note=self.redactor.redact(feedback.note).text,
            given_by=self.redactor.redact(feedback.given_by).text,
        )
        self.verdicts.save_feedback(verdict.id, recorded)
        log.info("feedback_recorded", verdict_id=verdict.id, outcome=recorded.outcome)
        return verdict.model_copy(update={"feedback": recorded})

    def feedback_stats(self, filters: VerdictFilter | None = None) -> FeedbackStats:
        return self.verdicts.feedback_stats(filters)

    def verdict_summary(self, window: int = 1_000, filters: VerdictFilter | None = None) -> VerdictSummary:
        return self.verdicts.summary(window, filters)

    def _write_back(self, verdict: VerdictResult, adr_id: str, adr: str) -> tuple[str | None, str | None]:
        """Index the ruling (a rule document, ADR-A12) and persist it. Returns (indexed source, file path)."""
        # The ruling lands in the scope the question was asked in (the first one), else company-wide.
        rel_path = "/".join(["decisions", *verdict.scopes[:1], f"{adr_id}.md"])
        report = self.store.ingest({rel_path: adr}, origin=ORIGIN_RULING)  # redacted, chunked, never pruned
        source = report.documents[0].source if report.documents else None
        return source, self._write_decision_file(rel_path, adr)

    def _write_decision_file(self, rel_path: str, content: str) -> str | None:
        if self.settings.in_memory:
            return None
        target = self.settings.data_path / rel_path
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            log.warning("decision_file_write_failed", error=type(exc).__name__)
            return None
        return target.as_posix()


def build_engine(
    settings: Settings | None = None, *, model: DecisionModel | None = None, seed: bool | None = None
) -> GraphVerdictEngine:
    """Build a fully wired engine. Tests pass offline settings (hashing embedder, `:memory:` stores)."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    enforce_telemetry_policy(settings)  # before any model exists, so a stray tracing env var cannot win
    template = load_adr_template(settings.adr_template_path) if settings.adr_template_path else None
    redactor = PIIRedactor()
    embedder = make_embedder(
        settings.embedding_backend, settings.embedding_model, settings.embedding_min_score
    )
    store = KnowledgeStore(
        make_qdrant_client(settings),
        embedder,
        redactor,
        context_scopes=settings.knowledge_context_scopes,
        snippet_chars=settings.snippet_chars,
        section_chars=settings.section_chars,
        retrieval_mode=settings.retrieval_mode,
        lexical_weight=settings.hybrid_lexical_weight,
    )
    in_memory = settings.in_memory
    verdicts = VerdictStore(settings.verdicts_db)
    budget = BudgetGuard(settings.daily_budget_usd, None if in_memory else settings.data_path / "budget.json")
    notes: list[str] = []
    if model is None:
        model, notes = build_decision_model(settings)
    engine = GraphVerdictEngine(
        settings, store, verdicts, model, budget, model_notes=notes, redactor=redactor, adr_template=template
    )
    if settings.seed_on_startup if seed is None else seed:
        _seed(engine)
    return engine


def _seed(engine: GraphVerdictEngine) -> None:
    """Incremental re-index of KNOWLEDGE_DIR (pruned when SEED_PRUNE), then the persisted human rulings."""
    settings = engine.settings
    try:
        engine.reindex(prune=settings.seed_prune)  # logs `knowledge_reindexed` with the counts
    except FileNotFoundError:
        log.warning("knowledge_dir_missing", knowledge_dir=settings.knowledge_dir)
    decisions = settings.data_path / "decisions"
    if not settings.in_memory and decisions.is_dir():  # re-index human rulings persisted by earlier runs
        files = {
            f"decisions/{p.relative_to(decisions).as_posix()}": p.read_text(encoding="utf-8")
            for p in sorted(decisions.rglob("*.md"))
        }
        engine.store.ingest(files, origin=ORIGIN_RULING)


_default_engine: GraphVerdictEngine | None = None
_default_lock = threading.Lock()


def get_default_engine(seed: bool | None = None) -> GraphVerdictEngine:
    """`seed` overrides SEED_ON_STARTUP for the first build only (the singleton is built once)."""
    global _default_engine
    with _default_lock:
        if _default_engine is None:
            _default_engine = build_engine(get_settings(), seed=seed)
        return _default_engine

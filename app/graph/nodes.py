"""Graph state and node implementations. Dependencies are injected, so nodes run offline in tests."""

from __future__ import annotations

import asyncio
import json
import operator
import textwrap
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Annotated, Any, TypedDict

from app.core import telemetry
from app.core.config import Settings
from app.core.diff import agent_tooling_paths
from app.core.heuristic import tool_plan
from app.core.injection import detect_injection
from app.core.llm import (
    DecisionModel,
    DecisionRequest,
    MalformedOutputError,
    ModelUnavailableError,
    ToolResult,
    VerdictDraft,
)
from app.core.logging import get_logger
from app.core.options import normalise_choice
from app.core.redaction import PIIRedactor, merge_counts
from app.graph import markdown, prompts
from app.graph.tools import KnowledgeToolKit, diff_files, path_query
from app.rag.store import KnowledgeStore, cap_per_source
from app.schemas import (
    Citation,
    Decision,
    LimitHit,
    Mode,
    QueryKind,
    RiskLevel,
    ToolCallRecord,
    TraceStep,
    Usage,
    WorkItemContext,
)

log = get_logger(__name__)
MAX_CITATIONS = 6
MAX_BACKGROUND = 4  # context-layer passages: own search, own limit, so they never displace rules
# Models that cannot call tools (CLI engines) get the evidence upfront: more queries, more passages.
MAX_CITATIONS_UPFRONT = 8
MAX_PATH_QUERIES = 3
MAX_UPFRONT_TOOLS = 6
QUERY_ORDER: tuple[QueryKind, ...] = ("question", "options", "tool", "path", "context")


class GraphState(TypedDict, total=False):
    ctx: WorkItemContext  # raw input: only `mode` is read from it after redaction
    mode: Mode
    title: str
    question: str
    context: str
    context_truncated_at: int | None  # set when the prompt gets only a prefix of the context
    options: list[str]
    scopes: list[str]  # knowledge scopes to answer from; empty = whole knowledge base
    unknown_scopes: list[str]  # only when no requested scope exists: a typo must not answer from elsewhere
    warnings: list[str]  # request problems that did not stop the verdict, returned to the caller
    excluded_sources: list[str]  # documents matching the request's exclude_sources: never cited
    redactions: dict[str, int]
    injection_markers: list[str]
    agent_tooling: list[str]  # agent instruction/tooling files a diff touches: always a human decision
    citations: list[Citation]  # rule layer: the basis for the decision and the grounding gate
    background: list[Citation]  # context layer from context_scopes: shown to the model, never cited
    tool_results: list[ToolResult]
    draft: VerdictDraft | None
    usage: Annotated[list[Usage], operator.add]
    # Limits behind a model that could not answer (the error path carries no Usage); merged into usage.
    limit_reached: Annotated[list[LimitHit], operator.add]
    trace: Annotated[list[TraceStep], operator.add]
    tool_calls: Annotated[list[ToolCallRecord], operator.add]
    error: str | None
    escalation_reason: str | None
    outcome: dict[str, Any]


NodeFn = Callable[[GraphState], Awaitable[dict[str, Any]]]


def _handover_note(usage: Usage) -> str:
    """`; handed over to copilot after cli/claude: exited with code 1` when an engine failed (ADR-A30)."""
    if not usage.engine_failures or usage.fallback_reason:  # a fallback reason already names each failure
        return ""
    return f"; handed over to {usage.engine} after {'; '.join(usage.engine_failures)}"


def traced(name: str, fn: NodeFn, redactor: PIIRedactor) -> NodeFn:
    """Time the node, append a TraceStep, and turn any exception into an `error` that routes to escalate."""

    async def wrapper(state: GraphState) -> dict[str, Any]:
        with telemetry.node_span(name) as span:
            update = await run(state)
            telemetry.finish_node(span, update["trace"][0])
            return update

    async def run(state: GraphState) -> dict[str, Any]:
        start = perf_counter()
        try:
            update = await fn(state)
        except ModelUnavailableError as exc:  # our own message: safe to show, and it is the escalation reason
            step = TraceStep(node=name, status="error", duration_ms=_ms(start), detail=str(exc))
            return {
                "error": f"{name}: model unavailable",
                "escalation_reason": str(exc),
                "limit_reached": exc.limits,
                "trace": [step],
            }
        except MalformedOutputError as exc:  # our own message, never model output: a readable reason
            reason = f"malformed model output: {exc}"
            step = TraceStep(node=name, status="error", duration_ms=_ms(start), detail=reason)
            return {"error": f"{name}: malformed model output", "escalation_reason": reason, "trace": [step]}
        except Exception as exc:
            # The verdict (API/UI/PR comment) only gets node + exception type: str(exc) can carry hostnames,
            # file paths, provider request ids or echoed model output. Full detail stays in the server log.
            message = f"{name} failed: {type(exc).__name__}"
            detail = redactor.redact(str(exc)).text[:500]
            log.warning("graph_node_error", node=name, error=type(exc).__name__, detail=detail)
            step = TraceStep(node=name, status="error", duration_ms=_ms(start), detail=message)
            return {"error": message, "trace": [step]}
        status = update.pop("_status", "ok")
        detail = update.pop("_detail", "")
        update["trace"] = [TraceStep(node=name, status=status, duration_ms=_ms(start), detail=detail)]
        return update

    return wrapper


def _heuristic_usage(state: GraphState) -> Usage | None:
    """Usage of the decide step when the offline heuristic made the decision (primary, fallback or budget)."""
    usage = state.get("usage", [])
    return usage[-1] if usage and usage[-1].provider == "heuristic" else None


def _shorten_list(items: list[str], limit: int = 5) -> str:
    more = f" (+{len(items) - limit} more)" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


def _tool_calls_json(results: list[ToolResult]) -> str:
    """What the model asked for in `investigate`: tool names and arguments (built from redacted prompts)."""
    return json.dumps([{"tool": r.name, "args": r.args} for r in results], ensure_ascii=False, default=str)


def _ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


def _record(result: ToolResult) -> ToolCallRecord:
    return ToolCallRecord(name=result.name, args=result.args, result_summary=result.text[:200])


def _tool_names(results: list[ToolResult]) -> str:
    return ", ".join(r.name for r in results) or "no tools"


def tag(citations: list[Citation], kind: QueryKind) -> list[Citation]:
    """Record which query found these citations (ADR-A24)."""
    return [c.model_copy(update={"matched_by": _kinds({*c.matched_by, kind})}) for c in citations]


def _kinds(kinds: set[QueryKind]) -> list[QueryKind]:
    return [k for k in QUERY_ORDER if k in kinds]


def _rank(c: Citation) -> tuple[bool, float]:
    # What the question matched first, then score. Scores of different queries are not comparable (a
    # long context query scores higher than a short question), so they only order citations of one tier.
    return (not c.answers_question(), -c.score)


def merge_provenance(citations: list[Citation]) -> list[Citation]:
    """One citation per passage, carrying every query that found it, ranked by `_rank`. A passage found by
    the question keeps the question's score, so the shown score says how well it answers the question."""
    merged: dict[tuple[str, str], Citation] = {}
    for c in citations:
        key = (c.source, c.heading)
        # A short rule is cited whole (ADR-A21): the same document under two headings is one passage.
        if c.snippet:
            key = next((k for k, m in merged.items() if (m.source, m.snippet) == (c.source, c.snippet)), key)
        old = merged.get(key)
        if old is None:
            merged[key] = c
            continue
        best = min(old, c, key=_rank)
        merged[key] = best.model_copy(update={"matched_by": _kinds({*old.matched_by, *c.matched_by})})
    return sorted(merged.values(), key=_rank)


def merge_citations(
    *groups: list[Citation], limit: int = MAX_CITATIONS, per_source: int | None = None
) -> list[Citation]:
    """What the question matched first, then the best scores; at most `per_source` from one document, so
    one long file with many headings cannot take every slot from the other documents that matched."""
    return cap_per_source(merge_provenance([c for group in groups for c in group]), per_source)[:limit]


def _file_name(source: str) -> str:
    return source.strip().split("/")[-1].lower()


def select_citations(citations: list[Citation], cited_sources: list[str]) -> list[Citation]:
    """The rules the model cited; when it named none, the ones that answer the question."""
    wanted = {_file_name(s) for s in cited_sources}
    chosen = [c for c in citations if _file_name(c.source) in wanted]
    answering = [c for c in citations if c.answers_question()]
    return (chosen or answering or citations)[:5]


def context_only_sources(citations: list[Citation]) -> list[str]:
    """Rule documents that only the request's context (not the question) led to."""
    answering = {c.source for c in citations if c.answers_question()}
    return sorted({c.source for c in citations if c.source not in answering})


def context_only_basis(cited_sources: list[str], citations: list[Citation]) -> list[str]:
    """Rules the model named as its basis that only the context led to, when it named no rule the question
    matched: the shared context, not the question, would ground the decision."""
    wanted = {_file_name(s) for s in cited_sources}
    if wanted & {_file_name(c.source) for c in citations if c.answers_question()}:
        return []
    return [s for s in context_only_sources(citations) if _file_name(s) in wanted]


def truncation_note(state: GraphState) -> str:
    """A line for the PR comment: its human reader must know the model saw only part of a long diff or log."""
    shown = state.get("context_truncated_at")
    if not shown:
        return ""
    return f"\n\n> Only the first {shown:,} characters of the context were reviewed (PROMPT_CONTEXT_CHARS).\n"


def background_only_basis(
    cited_sources: list[str], citations: list[Citation], background: list[Citation]
) -> list[str]:
    """Context-layer documents the model named as its basis, when it named no rule document at all."""
    wanted = {_file_name(s) for s in cited_sources}
    if not wanted or wanted & {_file_name(c.source) for c in citations}:
        return []
    return sorted({c.source for c in background if _file_name(c.source) in wanted})


class VerdictNodes:
    def __init__(
        self, settings: Settings, store: KnowledgeStore, model: DecisionModel, redactor: PIIRedactor
    ) -> None:
        self.settings = settings
        self.store = store
        self.model = model
        self.redactor = redactor

    @property
    def _per_source(self) -> int:
        return self.settings.max_citations_per_source

    def _request(self, state: GraphState) -> DecisionRequest:
        return DecisionRequest(
            mode=state["mode"],
            title=state["title"],
            question=state["question"],
            context=state["context"],
            options=state["options"],
            citations=state.get("citations", []),
            injection_markers=state.get("injection_markers", []),
            background=state.get("background", []),
            system_prompt=prompts.system_prompt(state["ctx"].language),
            tool_results=state.get("tool_results", []),
            allow_fallback=state["ctx"].allow_fallback,
            allowed_engines=state["ctx"].allowed_engines,
        )

    def _untrusted(self, state: GraphState) -> str:
        return prompts.render_untrusted(
            state["mode"],
            state["title"],
            state["question"],
            state["context"],
            state["options"],
            self.settings.prompt_context_chars,
        )

    def _truncation(self, context: str) -> tuple[int | None, str]:
        """(`context_truncated_at`, trace note) for a redacted context longer than PROMPT_CONTEXT_CHARS."""
        limit = self.settings.prompt_context_chars
        if len(context) <= limit:
            return None, ""
        log.info("context_truncated", shown_chars=limit, total_chars=len(context))
        return limit, f"; context truncated for the prompt: first {limit} of {len(context)} chars"

    async def redact_input(self, state: GraphState) -> dict[str, Any]:
        ctx = state["ctx"]
        texts = (ctx.title, ctx.question, ctx.context, *ctx.options)
        parts = await asyncio.to_thread(lambda: [self.redactor.redact(t) for t in texts])  # CPU-bound regex
        counts = merge_counts(*(p.counts for p in parts))
        truncated_at, note = self._truncation(parts[2].text)
        return {
            "mode": ctx.mode,
            "scopes": ctx.scopes,
            "title": parts[0].text,
            "question": parts[1].text,
            "context": parts[2].text,
            "context_truncated_at": truncated_at,
            "options": [p.text for p in parts[3:]],
            "redactions": counts,
            "_detail": f"redacted {sum(counts.values())} item(s)" + (f": {counts}" if counts else "") + note,
        }

    async def detect_injection(self, state: GraphState) -> dict[str, Any]:
        texts = (state["title"], state["question"], state["context"], *state["options"])
        markers = detect_injection(*texts)
        tooling = agent_tooling_paths(*texts)
        detail = f"markers: {', '.join(markers)}" if markers else "no injection markers"
        return {
            "injection_markers": markers,
            "agent_tooling": tooling,
            "_status": "escalated" if markers else "ok",
            "_detail": detail + (f"; agent tooling changed: {', '.join(tooling)}" if tooling else ""),
        }

    async def retrieve_context(self, state: GraphState) -> dict[str, Any]:
        upfront = not self.model.supports_tools  # no investigate step will follow: gather everything now
        paths = [path_query(f) for f in diff_files(state["context"])[:MAX_PATH_QUERIES]] if upfront else []
        queries: list[tuple[QueryKind, str]] = [
            ("question", f"{state['title']}. {state['question']}"),
            ("options", " ".join(state["options"])),
            ("context", state["context"][: self.settings.retrieval_query_chars]),
        ]
        queries += [("path", q) for q in paths]
        queries = [(kind, q) for kind, q in queries if q.strip()]
        scopes = state.get("scopes", [])
        context_scopes = state["ctx"].context_scopes
        # Embedding (ONNX) + Qdrant are blocking: keep them off the event loop.
        missing = [s for s in scopes if not await asyncio.to_thread(self.store.scope_exists, s)]
        known = [s for s in scopes if s not in missing]
        warnings = await self._context_scope_warnings(context_scopes)
        # Only a request where no scope exists escalates; otherwise decide from the scopes that exist.
        unknown = missing if not known else []
        if unknown:
            warnings.insert(0, f"unknown knowledge scope(s): {', '.join(unknown)} (the verdict escalates)")
        elif missing:
            warnings.insert(
                0, f"unknown knowledge scope(s): {', '.join(missing)} (decided from {', '.join(known)} only)"
            )
            scopes = known
        excluded = await asyncio.to_thread(self.store.matching_sources, state["ctx"].exclude_sources)
        warnings += await self._flagged_warning(queries[0][1], scopes, context_scopes, excluded)
        # Two searches with their own limits: a large context layer cannot push the rules out of the top-k.
        rules = [
            tag(
                await asyncio.to_thread(
                    self.store.search,
                    q,
                    k=self.settings.retrieval_k,
                    scopes=scopes,
                    exclude=excluded,
                    layer="rule",
                    per_source=self._per_source,
                ),
                kind,
            )
            for kind, q in queries
        ]
        background = [
            tag(
                await asyncio.to_thread(
                    self.store.search,
                    q,
                    k=3,
                    scopes=context_scopes,
                    exclude=excluded,
                    layer="context",
                    per_source=self._per_source,
                ),
                kind,
            )
            for kind, q in (queries if context_scopes else [])
        ]
        citations = merge_citations(
            *rules, limit=MAX_CITATIONS_UPFRONT if upfront else MAX_CITATIONS, per_source=self._per_source
        )
        context_used = merge_citations(*background, limit=MAX_BACKGROUND, per_source=self._per_source)
        tools: dict[str, Any] = {}
        if upfront:
            tools = await self._upfront_tools({**state, "citations": citations, "excluded_sources": excluded})
            citations = tools.pop("citations")
        top = f"top: {citations[0].source} ({citations[0].score:.2f})" if citations else "no grounding"
        where = f"scopes: {', '.join(scopes)}" if scopes else "whole knowledge base"
        answering = sum(c.answers_question() for c in citations)
        context_only = context_only_sources(citations)
        return {
            "citations": citations,
            "unknown_scopes": unknown,
            "scopes": scopes,  # without the missing ones, so the investigate tools search the same scopes
            "warnings": warnings,
            "excluded_sources": excluded,
            "background": context_used,
            **tools,
            "_detail": f"{len(citations)} citation(s), {answering} for the question; {top}; {where}"
            + (f"; only via the context: {_shorten_list(context_only)}" if context_only else "")
            + (f"; unknown scope(s): {', '.join(unknown)}" if unknown else "")
            + (f"; {len(context_used)} context passage(s)" if context_scopes else "")
            + (f"; excluded {len(excluded)} document(s): {_shorten_list(excluded)}" if excluded else "")
            + "".join(f"; warning: {w}" for w in warnings[1 if unknown else 0 :])
            + (f"; upfront: {_tool_names(tools['tool_results'])}" if upfront else ""),
        }

    async def _flagged_warning(
        self, query: str, scopes: list[str], context_scopes: list[str], excluded: list[str]
    ) -> list[str]:
        """Documents flagged for injection markers at ingest that match the question (ADR-A38).

        They are never retrieved, so they neither ground the verdict nor reach the model; the warning tells
        the caller that the knowledge base holds such a document. A signal, not an escalation.
        """
        visible = [*scopes, *context_scopes] if scopes else []  # no scopes: the whole knowledge base
        found = await asyncio.to_thread(self.store.flagged_matches, query, scopes=visible, exclude=excluded)
        if not found:
            return []
        log.warning("flagged_documents_matched", sources=found)
        return [
            f"knowledge-base document(s) with prompt-injection markers matched and were left out: "
            f"{_shorten_list(found)} (flagged at ingest, never a basis; fix or remove them)"
        ]

    async def _context_scope_warnings(self, context_scopes: list[str]) -> list[str]:
        """Context scopes that cannot give background: a typo would otherwise leave it silently empty."""
        missing: list[str] = []
        no_context: list[str] = []
        for scope in context_scopes:
            if not await asyncio.to_thread(self.store.scope_exists, scope):
                missing.append(scope)
            elif not await asyncio.to_thread(self.store.scope_exists, scope, "context"):
                no_context.append(scope)
        warnings = []
        if missing:
            warnings.append(f"unknown context scope(s): {', '.join(missing)} (no background from them)")
        if no_context:
            warnings.append(
                f"context scope(s) without context documents: {', '.join(no_context)} (their documents are "
                "rules; background comes only from the context layer)"
            )
        if missing or no_context:
            log.warning("context_scopes_without_background", missing=missing, no_context=no_context)
        return warnings

    def _toolkit(self, state: GraphState) -> KnowledgeToolKit:
        return KnowledgeToolKit(
            self.store,
            context=state["context"],
            scopes=state.get("scopes", []),
            exclude=state.get("excluded_sources", []),
            per_source=self._per_source,
            k=self.settings.retrieval_k,
            dependency_policy=self.settings.dependency_policy_source,
        )

    def _tool_citations(self, results: list[ToolResult]) -> list[Citation]:
        """Tool evidence that may ground a verdict: rule layer only, above the retrieval threshold."""
        found = [
            c
            for r in results
            for c in r.citations
            if c.score >= self.store.min_score and c.authority == "rule"
        ]
        return tag(found, "tool")

    async def _upfront_tools(self, state: GraphState) -> dict[str, Any]:
        """The deterministic tool plan plus a local diff_stats, for a model that cannot call tools."""
        plan = tool_plan(self._request(state))[:MAX_UPFRONT_TOOLS]
        if state["context"].strip() and all(name != "diff_stats" for name, _ in plan):
            plan.append(("diff_stats", {}))
        toolkit = self._toolkit(state)
        results = [await asyncio.to_thread(toolkit.run, name, args) for name, args in plan]
        return {
            "tool_results": results,
            "tool_calls": [_record(r) for r in results],
            "citations": merge_citations(
                state.get("citations", []),
                self._tool_citations(results),
                limit=MAX_CITATIONS_UPFRONT,
                per_source=self._per_source,
            ),
        }

    async def investigate(self, state: GraphState) -> dict[str, Any]:
        if not self.model.supports_tools:
            return {
                "_status": "skipped",
                "_detail": f"{self.model.provider}/{self.model.model} runs in its own process and cannot "
                "call verdict-agent tools; retrieve_context gathered the evidence upfront",
            }
        req = self._request(state)
        req.investigate_prompt = prompts.investigate_prompt(
            self._untrusted(state), req.citations, self.settings.max_tool_iterations, req.background
        )
        toolkit = self._toolkit(state)
        with telemetry.llm_span(
            "investigate", self.model.provider, self.model.model, req.system_prompt, req.investigate_prompt
        ) as span:
            results, usage = await self.model.investigate(req, toolkit, self.settings.max_tool_iterations)
            telemetry.finish_llm(span, usage, _tool_calls_json(results))
        results = results[: self.settings.max_tool_iterations * 4]  # hard bound regardless of the model
        tool_citations = self._tool_citations(results)
        records = [_record(r) for r in results]
        return {
            "tool_results": results,
            "tool_calls": records,
            "citations": merge_citations(
                state.get("citations", []), tool_citations, per_source=self._per_source
            ),
            "usage": [usage],
            "_detail": f"{len(results)} tool call(s): {', '.join(r.name for r in results) or 'none'}"
            + (f"; fallback to offline model ({usage.fallback_reason})" if usage.fallback_reason else ""),
            **({"_status": "fallback"} if usage.fallback_reason else {}),
        }

    async def decide(self, state: GraphState) -> dict[str, Any]:
        req = self._request(state)
        req.decide_prompt = prompts.decide_prompt(
            self._untrusted(state), req.citations, req.tool_results, req.background
        )
        with telemetry.llm_span(
            "decide", self.model.provider, self.model.model, req.system_prompt, req.decide_prompt
        ) as span:
            draft, usage = await self.model.decide(req)
            telemetry.finish_llm(span, usage, draft.model_dump_json())
        choice = normalise_choice(
            draft.decision,
            draft.chosen_option_index,
            draft.chosen_option,
            draft.rejected_option_index,
            req.options,
        )
        draft = draft.model_copy(
            update={
                "chosen_option_index": choice.chosen_index,
                "chosen_option": choice.chosen,
                "rejected_option_index": choice.rejected_index,
            }
        )
        return {
            "draft": draft,
            "usage": [usage],
            "_detail": f"{draft.decision.value} risk={draft.risk_level.value} conf={draft.confidence:.2f} "
            f"via {usage.provider}/{usage.model}"
            + (f"; fallback to offline model ({usage.fallback_reason})" if usage.fallback_reason else "")
            + _handover_note(usage)
            + ("; asked again after a malformed reply" if usage.output_retries else "")
            + "".join(f"; {note}" for note in choice.notes),
            **({"_status": "fallback"} if usage.fallback_reason else {}),
        }

    async def confidence_gate(self, state: GraphState) -> dict[str, Any]:
        draft = state.get("draft")
        reasons: list[str] = []
        if draft is None:
            reasons.append("malformed model output")
        if state.get("injection_markers"):
            reasons.append(f"prompt-injection markers detected: {', '.join(state['injection_markers'])}")
        if tooling := state.get("agent_tooling"):
            reasons.append(f"changes agent instructions or tooling: {_shorten_list(tooling)}")
        if state.get("unknown_scopes"):
            reasons.append(f"unknown knowledge scope(s): {', '.join(state['unknown_scopes'])}")
        citations = state.get("citations", [])
        if not citations:
            reasons.append(
                "insufficient grounding: no rule document above the score threshold"
                + (
                    "; only additional context matched, which is never a basis"
                    if state.get("background")
                    else ""
                )
            )
        elif not any(c.answers_question() for c in citations):
            reasons.append(
                "insufficient grounding: rules matched only through the context "
                f"({_shorten_list(context_only_sources(citations))}), none for the question"
            )
        if draft is not None:
            if draft.decision == Decision.ESCALATED:
                summary = textwrap.shorten(draft.reasoning, 200, placeholder="…").rstrip(".")
                reasons.insert(0, f"model requested escalation: {summary}")
            elif not self.settings.heuristic_may_resolve and (heuristic := _heuristic_usage(state)):
                why = f" after {heuristic.fallback_reason}" if heuristic.fallback_reason else ""
                reasons.insert(
                    0,
                    f"decided by the offline heuristic model{why}, which may only escalate "
                    f"(HEURISTIC_MAY_RESOLVE=false); its recommendation: {draft.decision.value}",
                )
            elif basis := background_only_basis(draft.cited_sources, citations, state.get("background", [])):
                reasons.append(
                    f"no basis in rules: the model cited only additional context ({', '.join(basis)})"
                )
            elif basis := context_only_basis(draft.cited_sources, citations):
                reasons.append(
                    "no basis for the question: the model cited only rules matched through the context "
                    f"({', '.join(basis)})"
                )
            if draft.risk_level == RiskLevel.HIGH:
                reasons.append("risk level HIGH")
            if draft.confidence < self.settings.min_confidence:
                reasons.append(f"confidence {draft.confidence:.2f} below {self.settings.min_confidence:.2f}")
        reason = "; ".join(reasons) or None
        return {
            "escalation_reason": reason,
            "_status": "escalated" if reason else "ok",
            "_detail": reason or "passed",
        }

    async def finalize(self, state: GraphState) -> dict[str, Any]:
        draft = state["draft"]
        assert draft is not None  # the gate routes drafts-less states to escalate
        citations = select_citations(state.get("citations", []), draft.cited_sources)
        rejected_index = draft.rejected_option_index
        rejected = state["options"][rejected_index] if rejected_index is not None else None
        comment = draft.pr_comment_markdown or markdown.pr_comment(
            decision=draft.decision.value,
            chosen=draft.chosen_option,
            rejected=rejected,
            basis=draft.basis,
            risk=draft.risk_level.value,
            confidence=draft.confidence,
            reasoning=draft.reasoning,
            actions=draft.recommended_actions,
            citations=citations,
        )
        adr = None
        if draft.decision == Decision.APPROVED:
            adr = draft.adr_markdown or markdown.adr_draft(
                title=state["title"],
                question=state["question"],
                options=state["options"],
                chosen=draft.chosen_option,
                reasoning=draft.reasoning,
                actions=draft.recommended_actions,
                citations=citations,
            )
        outcome = {
            "decision": draft.decision,
            "chosen_option": draft.chosen_option,
            "chosen_option_index": draft.chosen_option_index,
            "rejected_option_index": rejected_index,
            "rejected_option": rejected,
            "basis": draft.basis,
            "confidence": draft.confidence,
            "risk_level": draft.risk_level,
            "reasoning": draft.reasoning,
            "recommended_actions": draft.recommended_actions,
            "citations": citations,
            "pr_comment_markdown": comment + truncation_note(state),
            "adr_markdown": adr,
            "escalation_reason": None,
        }
        return {"outcome": outcome, "_detail": draft.decision.value}

    async def escalate(self, state: GraphState) -> dict[str, Any]:
        draft = state.get("draft")
        error = state.get("error")
        reason = state.get("escalation_reason") or (f"internal error: {error}" if error else None)
        if reason is None and state.get("injection_markers"):
            reason = f"prompt-injection markers detected: {', '.join(state['injection_markers'])}"
        reason = reason or "escalated by policy"
        injected = bool(state.get("injection_markers"))
        tooling = bool(state.get("agent_tooling"))
        risk = RiskLevel.HIGH if (injected or error or tooling or draft is None) else draft.risk_level
        confidence = 0.0 if draft is None or error else min(draft.confidence, 1.0)
        if injected:
            confidence = min(confidence, 0.2)
        cited = draft.cited_sources if draft else []
        citations = select_citations(state.get("citations", []), cited)
        recommendation = draft.chosen_option if draft else None
        reasoning = draft.reasoning if draft else f"No automated decision was made: {reason}."
        actions = (draft.recommended_actions if draft else []) or ["A human reviewer must decide."]
        comment = markdown.escalation_comment(
            reason=reason,
            options=state.get("options", []),
            recommendation=recommendation,
            risk=risk.value,
            confidence=confidence,
            reasoning=reasoning,
            actions=actions,
            citations=citations,
            adr_writeback=self.settings.adr_writeback,
            basis=draft.basis if draft else None,
        )
        outcome = {
            "decision": Decision.ESCALATED,
            "chosen_option": recommendation,
            "chosen_option_index": draft.chosen_option_index if draft else None,
            "basis": draft.basis if draft else None,  # reported as given: the gate never reads it
            "confidence": confidence,
            "risk_level": risk,
            "reasoning": reasoning,
            "recommended_actions": actions,
            "citations": citations,
            "pr_comment_markdown": comment + truncation_note(state),
            "adr_markdown": None,
            "escalation_reason": reason,
        }
        return {"outcome": outcome, "_status": "escalated", "_detail": reason[:300]}

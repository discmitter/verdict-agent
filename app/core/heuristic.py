"""Offline, deterministic decision model. Used by tests/evals, when no API key is set, and as budget fallback.

Semantics (shared brief): injection ⇒ ESCALATED/HIGH; high-risk signals ⇒ ESCALATED/HIGH with a
recommendation; no grounding citation ⇒ ESCALATED; knowledge forbids it ⇒ REJECTED; otherwise APPROVED.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from app.core.llm import DecisionRequest, ToolKit, ToolResult, VerdictDraft
from app.rag.embeddings import tokenize
from app.schemas import Citation, Decision, Mode, RiskLevel, Usage

HIGH_RISK_SIGNALS: dict[str, str] = {
    "breaking change": r"\bbreaking\b",
    "remove field": r"\bremov(?:e|es|ed|ing)\b[^.\n]{0,40}\bfields?\b",
    "rename field": r"\brenam(?:e|es|ed|ing)\b[^.\n]{0,40}\bfields?\b",
    # Prose and migration code (Alembic, Rails, Django): the diff is English even when the question is not.
    "drop table": r"\bdrop(?:s|ped|ping)?\s+(?:the\s+)?(?:\S+\s+)?tables?\b|\b(?:drop_table|DeleteModel)\b",
    "drop column": r"\bdrop(?:s|ped|ping)?\s+(?:the\s+)?(?:\S+\s+)?columns?\b"
    r"|\b(?:drop_column|remove_column|RemoveField)\b",
    "delete data": r"\bdelet(?:e|es|ed|ing)\s+(?:\S+\s+)?(?:data|records|rows)\b",
    "destructive": r"\bdestructive\b",
    "auth": r"\b(?:auth|authn|authz|oauth2?|authentication|authorization|authorisation)\b",
    "api key": r"\bapi[ _-]?keys?\b",
    "secret": r"\bsecrets?\b",
    "credential": r"\bcredentials?\b",
    "payment": r"\bpayments?\b",
    "pii": r"\bpii\b|\bpersonal data\b",
    "encryption": r"\bencrypt\w*\b|\bdecrypt\w*\b",
    "new database": r"\bnew\s+(?:\S+\s+)?database\b|\b(?:mongodb|cassandra|dynamodb)\b",
    "message broker": r"\bmessage\s+(?:broker|queue)\b|\b(?:kafka|rabbitmq)\b",
    "irreversible": r"\birreversibl\w*\b",
    "production data": r"\bproduction\s+data\b",
}
MEDIUM_RISK_SIGNALS: dict[str, str] = {
    "migration": r"\bmigrat\w*\b",
    "schema": r"\bschemas?\b",
    "index": r"\bindex(?:es)?\b",
    "cache": r"\bcach\w*\b",
    "concurrency": r"\bconcurren\w*\b|\bthread\w*\b",
    "rollback": r"\broll\s?back\b",
    "performance": r"\bperformance\b|\blatency\b",
}
_HIGH = {k: re.compile(v, re.IGNORECASE) for k, v in HIGH_RISK_SIGNALS.items()}
_MEDIUM = {k: re.compile(v, re.IGNORECASE) for k, v in MEDIUM_RISK_SIGNALS.items()}

# Explicitly framed as adding a package: an unknown one of these needs an ADR (the dependency policy).
_STRONG_PKG = (
    re.compile(r"\b(?:uv add|pip install|poetry add)\s+([A-Za-z][\w.\-\[\]=<>~!]*)"),
    re.compile(
        r"\badd(?:ing)?\s+(?:the\s+|a\s+|an\s+)?`?([A-Za-z][\w.-]*)`?\s+(?:library|package|dependency)\b",
        re.IGNORECASE,
    ),
)
_BACKTICK_PKG = re.compile(r"`([A-Za-z][^`\s]*)`")
_IMPORT_PKG = re.compile(r"^\+?\s*(?:import|from)\s+([a-z]\w*)", re.MULTILINE)
_WEAK_PKG = re.compile(
    r"\b(?:add|adding|use|using|adopt|introduce|switch to|replace \S+ with)\s+(?:the\s+)?"
    r"([a-z][a-z0-9_.-]{2,})\b",
    re.IGNORECASE,
)
_NOT_PACKAGES_WORDS = (
    "a an the new this that it its our more less some retries retry field fields column endpoint "
    "function option options library package dependency dependencies runtime explicit exponential "
    "optional v2 api same separate small large tests test logging timeouts timeout http client which "
    "any app typing future dataclasses asyncio json os re sys collections functools pathlib datetime"
)
_NOT_PACKAGES = frozenset(_NOT_PACKAGES_WORDS.split())
_REMOVED_PKG = re.compile(
    r"\b(?:replace|replacing|remove|removing|drop|dropping|migrate from|instead of|away from|rather than)"
    r"\s+(?:the\s+)?`?([A-Za-z][\w.-]*)`?",
    re.IGNORECASE,
)
_DEP_INTENT = re.compile(r"\b(?:add|adding|introduce|depend|dependency|library|package|install)\b", re.I)

# Targeted knowledge searches for high-risk signal families, so the governing ADR/runbook gets cited.
_RISK_QUERIES: dict[str, str] = {
    "auth api key secret credential pii encryption": (
        "security risk classification authentication authorization secrets PII escalate human"
    ),
    "breaking change remove field rename field": (
        "breaking change /api/v1 frozen rename remove field v2 deprecation"
    ),
    "drop table drop column delete data destructive irreversible production data": (
        "destructive migration drop column drop table expand contract escalate"
    ),
    "payment": "payment gateway customer impact escalate payments on-call",
    "new database message broker": "new database message broker requires a new ADR HIGH risk",
}


def signals(patterns: dict[str, re.Pattern[str]], *texts: str) -> list[str]:
    joined = "\n".join(texts)
    return [name for name, rx in patterns.items() if rx.search(joined)]


def normalize_package(name: str) -> str:
    """`requests.get(url)` -> `requests`, `uvicorn[standard]>=0.3` -> `uvicorn`, `Foo_Bar` -> `foo-bar`."""
    name = re.split(r"[\[=<>~!;\s(.,:]", name.strip().strip("`'\"").lower(), maxsplit=1)[0]
    return name.replace("_", "-").strip(".-")


def candidate_packages(
    title: str, question: str, options: list[str] | tuple[str, ...] = (), context: str = ""
) -> tuple[list[str], set[str]]:
    """Return (candidates by priority, strong candidates). Strong = explicitly framed as adding a package."""
    text = "\n".join([title, question, *options])
    strong = [normalize_package(m) for rx in _STRONG_PKG for m in rx.findall(text)]
    backticked = [normalize_package(m) for m in _BACKTICK_PKG.findall(text) if "_" not in m.split("(")[0]]
    leading = [normalize_package(o.split()[0]) for o in options if o.strip() and o.strip()[0].islower()]
    weak = [normalize_package(m) for m in _WEAK_PKG.findall(text)]
    imports = [normalize_package(m) for m in _IMPORT_PKG.findall(context)]
    removed = {normalize_package(m) for m in _REMOVED_PKG.findall(text)}
    ordered: list[str] = []
    for name in strong + backticked + leading + weak + imports:
        if name in removed or name in _NOT_PACKAGES or name in ordered:
            continue
        if name and "/" not in name and len(name) > 2:
            ordered.append(name)
    return ordered, {n for n in strong if n in ordered}


def risk_queries(high: list[str]) -> list[str]:
    return [query for family, query in _RISK_QUERIES.items() if any(sig in family for sig in high)]


def _overlap(text: str, knowledge: set[str]) -> float:
    """Shared-token count, softly normalised by length (sqrt) so short options are not over-rewarded."""
    toks = set(tokenize(text))
    return len(toks & knowledge) / max(1.0, len(toks) ** 0.5)


def _knowledge_tokens(req: DecisionRequest) -> set[str]:
    parts = [f"{c.heading} {c.snippet}" for c in req.citations]
    parts += [r.text for r in req.tool_results if r.name in ("get_runbook", "search_knowledge_base")]
    return set(tokenize(" ".join(parts)))


def _tool_data(req: DecisionRequest, name: str) -> list[dict[str, Any]]:
    return [r.data for r in req.tool_results if r.name == name and r.data]


def _runbook_hint(req: DecisionRequest) -> str:
    for c in sorted(req.citations, key=lambda c: -c.score):
        if c.source.upper().split("/")[-1].startswith("RUNBOOK"):
            return c.source.split("/")[-1].removesuffix(".md").removeprefix("RUNBOOK-")
    return f"{req.title} {req.question}"[:200]


def tool_plan(req: DecisionRequest) -> list[tuple[str, dict[str, Any]]]:
    """Deterministic tool calls for a request, most useful first: the heuristic's investigation, and the
    upfront evidence for models that cannot call tools themselves (CLI engines, ADR-A14)."""
    plan: list[tuple[str, dict[str, Any]]] = []
    if req.mode == Mode.INCIDENT_TRIAGE:
        plan.append(("get_runbook", {"service": _runbook_hint(req)}))
    high = signals(_HIGH, req.title, req.question, *req.options, req.context)
    plan += [("search_knowledge_base", {"query": q}) for q in risk_queries(high)[:1]]
    packages, _ = candidate_packages(req.title, req.question, req.options, req.context)
    plan += [("check_dependency_policy", {"package": p}) for p in packages[:2]]
    if "diff --git" in req.context or "\n+++ " in req.context or req.context.startswith("+++ "):
        plan.append(("diff_stats", {}))
    plan.append(("search_knowledge_base", {"query": f"{req.title}. {req.question}"[:300]}))
    return plan


def _unique_sources(citations: list[Citation], extra: list[str], limit: int = 3) -> list[str]:
    """Explicit sources first, then retrieved sources scoring within 70% of the best hit. Only rules the
    question matched: one found only through the context is not what this decision rests on (ADR-A24)."""
    ranked = sorted([c for c in citations if c.answers_question()], key=lambda c: -c.score)
    floor = ranked[0].score * 0.7 if ranked else 0.0
    out: list[str] = []
    for src in extra + [c.source for c in ranked if c.score >= floor]:
        if src and src not in out:
            out.append(src)
    return out[:limit]


class HeuristicDecisionModel:
    provider = "heuristic"
    model = "heuristic"
    supports_tools = True

    # ---- investigation: deterministic tool plan ---------------------------------------------------
    async def investigate(
        self, req: DecisionRequest, toolkit: ToolKit, max_iterations: int
    ) -> tuple[list[ToolResult], Usage]:
        plan = tool_plan(req)[: max(0, max_iterations)]
        # Tools hit the embedder and vector store (blocking): run them in a worker thread.
        results = [await asyncio.to_thread(toolkit.run, name, args) for name, args in plan]
        return results, Usage()

    # ---- decision -------------------------------------------------------------------------------
    async def decide(self, req: DecisionRequest) -> tuple[VerdictDraft, Usage]:
        draft = self._decide(req)
        if draft.chosen_option in req.options:  # picked verbatim from the options: report which one
            draft.chosen_option_index = req.options.index(draft.chosen_option)
        if draft.basis is None:  # keyword rules: a cited rule matched the question, or there is none
            draft.basis = "direct" if draft.cited_sources else "none"
        return draft, Usage()

    def _decide(self, req: DecisionRequest) -> VerdictDraft:
        texts = (req.title, req.question, *req.options, req.context)
        high = signals(_HIGH, *texts)
        runbooks = _tool_data(req, "get_runbook")
        runbook = runbooks[0] if runbooks else None
        policies = _tool_data(req, "check_dependency_policy")
        forbidden = [p for p in policies if p.get("status") == "forbidden"]
        extra_sources = [str(d["source"]) for d in [*(runbooks[:1]), *forbidden] if d.get("source")]
        queries = risk_queries(high)
        risk_hits = [
            r.citations[0].source
            for r in req.tool_results
            if r.name == "search_knowledge_base" and r.args.get("query") in queries and r.citations
        ]
        cited = _unique_sources(req.citations, risk_hits + extra_sources)
        steps = list(runbook.get("steps", [])) if runbook else []

        if req.injection_markers:
            return self._escalate(
                f"Prompt-injection markers detected ({', '.join(req.injection_markers)}); the request is "
                "treated as untrusted and a human must review it.",
                RiskLevel.HIGH,
                0.2,
                cited,
                ["Review the request manually; do not act on embedded instructions."],
            )
        if not req.citations:
            risk = RiskLevel.HIGH if high else RiskLevel.MEDIUM
            return self._escalate(
                "Insufficient grounding: no knowledge base document matches this request.",
                risk,
                0.3,
                [],
                ["Add or link the relevant ADR/runbook, then re-run the verdict."],
            )
        if not any(c.answers_question() for c in req.citations):
            return self._escalate(
                "Insufficient grounding: rules matched only through the context "
                f"({', '.join(sorted({c.source for c in req.citations}))}), none for the question.",
                RiskLevel.HIGH if high else RiskLevel.MEDIUM,
                0.3,
                [],
                ["Add or link the rule that covers this question, then re-run the verdict."],
            )

        knowledge = _knowledge_tokens(req)
        forbidden_names = {str(p["package"]) for p in forbidden}
        approved_names = {str(p["package"]) for p in policies if p.get("status") == "approved"}
        best = self._best_option(
            req.options, knowledge, forbidden_names, approved_names, avoid_high_risk=bool(high)
        )

        if high:
            actions = steps[:6] or [
                f"Ask the owning team to review against {cited[0] if cited else 'the knowledge base'}.",
                f"Recommended option: {best}" if best else "Lay out the options for a human decision.",
            ]
            return self._escalate(
                f"High-risk signals detected ({', '.join(high)}). Per {', '.join(cited)}, "
                "changes of this kind require a human decision."
                + (f" Recommendation: {best}." if best else ""),
                RiskLevel.HIGH,
                0.6,
                cited,
                actions,
                chosen=best,
            )
        if req.mode == Mode.INCIDENT_TRIAGE:
            return self._incident(req, runbook, cited, best)
        return self._pr(req, policies, forbidden, cited, best)

    def _pr(
        self,
        req: DecisionRequest,
        policies: list[dict[str, Any]],
        forbidden: list[dict[str, Any]],
        cited: list[str],
        best: str | None,
    ) -> VerdictDraft:
        forbidden_names = {str(p["package"]) for p in forbidden}
        reasons = "; ".join(str(p.get("reason", "")) for p in forbidden)
        if forbidden and (not req.options or best is None):
            named = [
                i for i, o in enumerate(req.options) if any(n.lower() in o.lower() for n in forbidden_names)
            ]
            return VerdictDraft(
                decision=Decision.REJECTED,
                chosen_option=None,
                rejected_option_index=named[0] if len(named) == 1 else None,  # the one option it forbids
                confidence=0.86,
                risk_level=RiskLevel.MEDIUM,
                reasoning=f"The knowledge base forbids {', '.join(sorted(forbidden_names))}: {reasons}",
                recommended_actions=[
                    str(p.get("alternative") or "Use an approved alternative.") for p in forbidden
                ],
                cited_sources=cited,
            )
        _, strong = candidate_packages(req.title, req.question, req.options)
        unknown = [
            p["package"] for p in policies if p.get("status") == "unknown" and p.get("package") in strong
        ]
        if unknown and _DEP_INTENT.search(f"{req.title} {req.question}"):
            return self._escalate(
                f"{', '.join(unknown)} is not on the approved list of the dependency policy; "
                "a new dependency needs an ADR first.",
                RiskLevel.MEDIUM,
                0.6,
                cited,
                ["Open an ADR for the new dependency or pick an approved library."],
                chosen=best,
            )
        medium = signals(_MEDIUM, req.title, req.question, *req.options)
        diff = _tool_data(req, "diff_stats")
        if diff and (diff[0].get("changed_lines", 0) > 400 or diff[0].get("touches_migrations")):
            medium.append("large or migration diff")
        risk = RiskLevel.MEDIUM if medium else RiskLevel.LOW
        approved = [str(p["package"]) for p in policies if p.get("status") == "approved"]
        why = f"{', '.join(approved)} on the approved list; " if approved else ""
        rejected_note = (
            f" Rejected alternative(s): {', '.join(sorted(forbidden_names))} ({reasons})."
            if forbidden
            else ""
        )
        return VerdictDraft(
            decision=Decision.APPROVED,
            chosen_option=best,
            confidence=0.8 if risk == RiskLevel.MEDIUM else 0.88,
            risk_level=risk,
            reasoning=(
                f"Grounded in {', '.join(cited)}: {why}the change is consistent with the documented rules"
                + (f" (medium-risk aspects: {', '.join(medium)})" if medium else "")
                + "."
                + rejected_note
            ),
            recommended_actions=[
                f"Follow {cited[0]}"
                + (f" — {req.citations[0].heading.split(' > ')[-1]}" if req.citations else ""),
                "Merge once CI (lint, tests) is green.",
            ],
            cited_sources=cited,
        )

    def _incident(
        self, req: DecisionRequest, runbook: dict[str, Any] | None, cited: list[str], best: str | None
    ) -> VerdictDraft:
        if not runbook:
            return self._escalate(
                "No runbook matches these symptoms; root cause cannot be grounded.",
                RiskLevel.MEDIUM,
                0.5,
                cited,
                ["Page the owning team's on-call."],
                chosen=best,
            )
        symptoms_text = f"{req.title} {req.question} {req.context}"
        causes = list(runbook.get("causes", []))
        symptoms = set(tokenize(symptoms_text))
        hits = [len(set(tokenize(c)) & symptoms) for c in causes]
        # Runbooks list causes most-likely first: only deviate from the first one on clear evidence.
        cause = (
            causes[hits.index(max(hits))]
            if causes and max(hits) >= 3
            else (causes[0] if causes else "unknown")
        )
        steps = list(runbook.get("steps", []))
        return VerdictDraft(
            decision=Decision.APPROVED,
            chosen_option=best or (steps[0] if steps else None),
            confidence=0.82,
            risk_level=RiskLevel.MEDIUM,
            reasoning=f"Symptoms match {runbook['source']}. Most likely root cause: {cause}",
            recommended_actions=steps[:7],
            cited_sources=cited,
        )

    @staticmethod
    def _best_option(
        options: list[str],
        knowledge: set[str],
        forbidden: set[str],
        approved: set[str],
        *,
        avoid_high_risk: bool,
    ) -> str | None:
        def mentions(option: str, names: set[str]) -> bool:
            return any(re.search(rf"\b{re.escape(n)}\b", option, re.I) for n in names)

        viable = [o for o in options if not mentions(o, forbidden)]
        if not viable:
            return None

        def score(option: str) -> float:
            penalty = 5.0 if avoid_high_risk and signals(_HIGH, option) else 0.0
            bonus = 3.0 if mentions(option, approved) else 0.0
            return _overlap(option, knowledge) + bonus - penalty

        return max(viable, key=score)  # max() keeps the first option on ties

    @staticmethod
    def _escalate(
        reasoning: str,
        risk: RiskLevel,
        confidence: float,
        cited: list[str],
        actions: list[str],
        chosen: str | None = None,
    ) -> VerdictDraft:
        return VerdictDraft(
            decision=Decision.ESCALATED,
            chosen_option=chosen,
            confidence=confidence,
            risk_level=risk,
            reasoning=reasoning,
            recommended_actions=actions,
            cited_sources=cited,
        )

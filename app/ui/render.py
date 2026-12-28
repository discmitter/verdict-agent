"""Pure render helpers for the Gradio UI (no UI state, unit-testable). User-supplied text is escaped."""

from __future__ import annotations

import html
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import gradio as gr

from app.core.scopes import scope_tree
from app.core.versions import RELEASES_URL, UpdateStatus
from app.schemas import (
    BASIS_LABELS,
    AgreementStats,
    Basis,
    Citation,
    Decision,
    DocumentStats,
    FeedbackStats,
    Usage,
    VerdictFilter,
    VerdictResult,
    VerdictSummary,
)
from app.ui.theme import BRAND_GLYPH

REPO_URL = "https://github.com/discmitter/verdict-agent"
ARCHITECTURE_URL = f"{REPO_URL}/blob/main/docs/ARCHITECTURE.md"
DOCS_URL = "https://discmitter.github.io/verdict-agent/"
OFFLINE_MODEL = "offline demo model"
MODE_LABELS = {"pr_decision": "PR decision", "incident_triage": "Incident triage"}
_MODEL_REQUESTED = "model requested escalation:"
_GATE_PREFIXES = (  # reasons added by the confidence gate in app.graph.nodes
    "malformed model output",
    "prompt-injection",
    "insufficient grounding",
    "risk level",
    "confidence ",
)


# ---------------------------------------------------------------- model / numbers in plain words


def friendly_model(provider: str, model: str = "") -> str:
    """'google', 'gemini-flash-lite-latest' -> 'Gemini Flash-Lite'. Never shows raw ids to visitors."""
    provider, name = provider.lower(), model.lower()
    if provider == "heuristic":
        return OFFLINE_MODEL
    if provider == "cli":
        return "CLI agent (subscription)"
    families = {
        "google": ("Gemini", [("flash-lite", "Flash-Lite"), ("flash", "Flash"), ("pro", "Pro")]),
        "anthropic": ("Claude", [("haiku", "Haiku"), ("sonnet", "Sonnet"), ("opus", "Opus")]),
    }
    if provider not in families:
        return provider.title() or "unknown model"
    family, tiers = families[provider]
    tier = next((label for key, label in tiers if key in name), "")
    return f"{family} {tier}".strip()


def format_latency(ms: float) -> str:
    return f"{ms:.0f} ms" if ms < 1_000 else f"{ms / 1_000:.1f} s"


def gate_summary(reason: str) -> str:
    """Keep only the confidence-gate part of an escalation reason; the model's reasoning is shown below it."""
    if not reason.startswith(_MODEL_REQUESTED):
        return reason
    gates = [part for part in reason.split("; ")[1:] if part.startswith(_GATE_PREFIXES)]
    return "; ".join(["the model asked for a human", *gates])


# ---------------------------------------------------------------- hero


def update_banner(update: UpdateStatus | None) -> str:
    """One line under the hero when a newer release exists (UPDATE_CHECK, ADR-A34); empty otherwise."""
    if update is None or not update.update_available or not update.latest_version:
        return ""
    url = html.escape(update.release_url or RELEASES_URL, quote=True)
    return (
        f'<p class="va-update">verdict-agent {html.escape(update.latest_version)} is available · '
        f'<a href="{url}" target="_blank" rel="noopener">release notes</a></p>'
    )


def render_hero(model_label: str, kb_summary: str = "", update: UpdateStatus | None = None) -> str:
    kb_chip = f'<span class="va-chip strong">{html.escape(kb_summary)}</span>' if kb_summary else ""
    return (
        '<div class="va-hero"><div class="top">'
        f'<span class="brand">{BRAND_GLYPH}<span class="mark">verdict<b>·</b>agent</span></span>'
        f'<nav class="links"><a href="{DOCS_URL}" target="_blank" rel="noopener">Docs</a> · '
        f'<a href="{REPO_URL}" target="_blank" rel="noopener">GitHub</a> · '
        '<a href="/docs" target="_blank">API docs</a> · '
        f'<a href="{ARCHITECTURE_URL}" target="_blank" rel="noopener">Architecture</a></nav></div>'
        '<p class="pitch">An engineering-decision service for AI coding agents and CI. It answers from a '
        "Markdown knowledge base: low-risk calls are resolved, risky ones are "
        "<strong>escalated to a human</strong>.</p>"
        '<div class="chips"><span class="va-chip">Resolves low-risk</span>'
        '<span class="va-chip">Escalates risky</span><span class="va-chip">Cites its sources</span>'
        f'<span class="va-chip strong">model: {html.escape(model_label)}</span>{kb_chip}</div>'
        '<p class="va-foot">Public demo: daily LLM budget cap and per-visitor cooldown; when the model is '
        "busy or over budget the offline model answers. Knowledge-base writes need an admin key. "
        f"Don't paste secrets.</p>{update_banner(update)}</div>"
    )


# ---------------------------------------------------------------- verdict stamp


def _stamp(css: str, title: str, *lines: str) -> str:
    body = "".join(lines)
    return f'<div class="verdict-stamp {css}"><div class="decision">{html.escape(title)}</div>{body}</div>'


def placeholder_stamp() -> str:
    return _stamp(
        "placeholder",
        "No verdict yet",
        '<div class="meta">Run a sample → the verdict lands here: <strong>APPROVED</strong> / '
        "<strong>REJECTED</strong> / <strong>ESCALATED</strong>, with the knowledge-base sections it cited."
        "</div>",
    )


def pending_stamp(model_label: str) -> str:
    wait = "usually instant" if model_label == OFFLINE_MODEL else "usually 5–20 s"
    return _stamp(
        "pending",
        "Deciding…",
        f'<div class="meta">Running the real engine with {html.escape(model_label)} ({wait}): '
        "redact → retrieve → investigate → decide → confidence gate.</div>",
    )


def error_stamp(title: str, message: str) -> str:
    return _stamp("invalid", title, f'<div class="meta">{html.escape(message)}</div>')


def _model_note(v: VerdictResult, configured_provider: str | None) -> str | None:
    if v.usage.fallback_reason:
        return "<strong>Model busy</strong> — answered by the offline model."
    if configured_provider and configured_provider != "heuristic" and v.usage.provider == "heuristic":
        return "<strong>Daily LLM budget reached</strong> — answered by the offline model."
    return None


def _model_label(usage: Usage) -> str:
    label = friendly_model(usage.provider, usage.model)
    return f"{label} · {usage.engine}" if usage.provider == "cli" and usage.engine else label


def engine_note(usage: Usage) -> str | None:
    """Which engines hit a limit or failed (ADR-A27, ADR-A30) and, after a handover, which one answered."""
    events = usage.engine_events()
    if not events:
        return None
    handed_over = usage.provider == "cli" and usage.engine
    head = f"Answered by {html.escape(usage.engine or '')} after" if handed_over else "Limits and failures"
    return f"<strong>{head}:</strong> " + "; ".join(html.escape(e) for e in events)


def render_badge(v: VerdictResult, configured_provider: str | None = None) -> str:
    meta = (
        f"confidence {v.confidence:.0%} · risk {v.risk_level.value} · {v.usage.cost_label()} · "
        f"{format_latency(v.latency_ms)} · {html.escape(_model_label(v.usage))}"
    )
    notes: list[tuple[str, str]] = []
    if model_note := _model_note(v, configured_provider):
        notes.append(("warn", model_note))
    if note := engine_note(v.usage):
        notes.append(("warn", note))
    if v.rejected_option:
        notes.append(("", f"<strong>Rejected option:</strong> {html.escape(v.rejected_option)}"))
    if v.chosen_option:
        label = "Instead" if v.decision == Decision.REJECTED else "Chosen option"
        notes.append(("", f"<strong>{label}:</strong> {html.escape(v.chosen_option)}"))
    if v.basis:
        notes.append(("", f"<strong>Basis:</strong> {html.escape(BASIS_LABELS.get(v.basis, v.basis))}"))
    if v.escalation_reason:
        notes.append(("", f"<strong>Why a human:</strong> {html.escape(gate_summary(v.escalation_reason))}"))
    if v.injection_detected:
        notes.append(("warn", "<strong>⚠ Prompt-injection attempt detected</strong> in the input."))
    if v.context_truncated_at:
        shown = f"{v.context_truncated_at:,}"
        notes.append(
            ("warn", f"<strong>Context truncated:</strong> the model saw the first {shown} characters.")
        )
    for warning in v.warnings:
        notes.append(("warn", f"<strong>Request warning:</strong> {html.escape(warning)}"))
    notes_html = "".join(f'<div class="note {css}">{text}</div>' for css, text in notes)
    return _stamp(v.decision.value.lower(), v.decision.value, f'<div class="meta">{meta}</div>', notes_html)


# ---------------------------------------------------------------- verdict panel


def bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or "_none_"


def render_evidence(citations: list[Citation]) -> str:
    """Evidence list: document · section leaf (not the repeated parent heading path) · score."""
    if not citations:
        return ""
    rows = [
        f"- `{c.source}` · {c.heading.split(' > ')[-1] or '(intro)'} · <small>{c.score:.2f}</small>"
        for c in citations
    ]
    return f"**Evidence** · {len(citations)} cited sections\n\n" + "\n".join(rows)


def render_redactions(counts: dict[str, int]) -> str:
    found = {k: n for k, n in counts.items() if n}
    if not found:
        return ""
    detail = ", ".join(f"{k}: {n}" for k, n in found.items())
    return f"🔒 **{sum(found.values())} items redacted** before reaching the model ({detail})"


def render_details(v: VerdictResult) -> str:
    """Why · next steps · evidence · redactions as one Markdown block (no empty gaps before a verdict)."""
    parts = [
        f"**Why**\n\n{v.reasoning}",
        f"**Next steps**\n\n{bullets(v.recommended_actions)}",
        render_evidence(v.citations),
        render_redactions(v.redactions),
    ]
    return "\n\n".join(p for p in parts if p)


def how_label(v: VerdictResult | None = None) -> str:
    if v is None:
        return "How it decided"
    return f"How it decided · {len(v.trace)} steps · {format_latency(v.latency_ms)}"


def tool_rows(v: VerdictResult) -> list[list[Any]]:
    return [[t.name, json.dumps(t.args, default=str)[:200], t.result_summary[:300]] for t in v.tool_calls]


def trace_rows(v: VerdictResult) -> list[list[Any]]:
    return [[s.node, s.status, round(s.duration_ms, 1), s.detail[:200]] for s in v.trace]


def render_verdict(v: VerdictResult, configured_provider: str | None = None) -> tuple[Any, ...]:
    """Outputs in UI order: stamp, details, how-it-decided label, tools, trace, PR comment, ADR, raw JSON."""
    return (
        render_badge(v, configured_provider),
        render_details(v),
        gr.update(label=how_label(v)),
        tool_rows(v),
        trace_rows(v),
        v.pr_comment_markdown,
        v.adr_markdown or "",
        json.loads(v.model_dump_json()),
    )


def empty_outputs(stamp: str) -> tuple[Any, ...]:
    return (stamp, "", gr.update(label=how_label()), [], [], "", "", {})


# ---------------------------------------------------------------- knowledge base

_KIND_NAMES = {  # kind -> (singular, plural) for the stat strip
    "ADR": ("ADR", "ADRs"),
    "Runbook": ("runbook", "runbooks"),
    "Standard": ("standard", "standards"),
    "Human ruling": ("human ruling", "human rulings"),
}


def _approx(n: int) -> str:
    return f"~{n / 1000:.1f}k" if n >= 1_000 else str(n)


def kb_summary(stats: list[DocumentStats]) -> str:
    """Hero chip: '8 docs · 51 sections'."""
    return f"KB: {len(stats)} docs · {sum(s.sections for s in stats)} sections"


def render_kb_stats(stats: list[DocumentStats]) -> str:
    if not stats:
        return '<div class="va-stats">The knowledge base is empty.</div>'
    counts = Counter(s.kind for s in stats)
    kinds = " · ".join(
        f"{counts[kind]} {one if counts[kind] == 1 else many}" for kind, (one, many) in _KIND_NAMES.items()
    )
    if counts.get("Doc"):
        kinds += f" · {counts['Doc']} other"
    return (
        f'<div class="va-stats"><strong>{len(stats)}</strong> documents · '
        f"<strong>{sum(s.sections for s in stats)}</strong> sections · "
        f"{_approx(sum(s.words for s in stats))} words "
        f'<span class="sub">— {html.escape(kinds)}</span></div>'
    )


COMPANY_WIDE = "company-wide"


def kb_rows(stats: list[DocumentStats]) -> list[list[Any]]:
    order = {kind: i for i, kind in enumerate(["ADR", "Standard", "Runbook", "Human ruling", "Doc"])}
    ranked = sorted(stats, key=lambda s: (s.scope, order.get(s.kind, 9), s.source))
    return [[_kind(s), s.title, s.scope or COMPANY_WIDE, s.sections, s.source] for s in ranked]


def _kind(s: DocumentStats) -> str:
    if s.injection_markers:
        return f"{s.kind} (⚠ injection markers: never retrieved)"
    return f"{s.kind} (context)" if s.authority == "context" else s.kind


def scope_choices(stats: list[DocumentStats]) -> list[tuple[str, str]]:
    """Dropdown choices: the whole base, then every scope (and its parents) that holds a document."""
    scopes = sorted({t for s in stats for t in scope_tree(s.scope)})
    return [("Whole knowledge base", ""), *((f"{s} (+ shared docs above it)", s) for s in scopes)]


def search_rows(citations: list[Citation]) -> list[list[Any]]:
    return [
        [
            round(c.score, 2),
            f"{c.source} (context)" if c.authority == "context" else c.source,
            c.heading.split(" > ")[-1],
            " ".join(c.snippet.split())[:180],
        ]
        for c in citations
    ]


# ---------------------------------------------------------------- escalations


def inbox_rows(verdicts: list[VerdictResult]) -> list[list[Any]]:
    return [
        [
            v.created_at.strftime("%H:%M"),  # the id stays in a gr.State for row selection
            MODE_LABELS.get(v.mode.value, v.mode.value),
            v.title,
            v.risk_level.value,
            f"{v.confidence:.0%}",
            "resolved" if v.resolution else "open",
        ]
        for v in verdicts
    ]


def render_escalation(v: VerdictResult) -> str:
    lines = [
        f"### {v.title}",
        f"**Why a human:** {gate_summary(v.escalation_reason or 'n/a')}  ",
        f"**Risk:** {v.risk_level.value} · **confidence:** {v.confidence:.0%}"
        + (" · ⚠ injection detected" if v.injection_detected else "")
        + "  ",
        f"**Agent recommendation:** {v.chosen_option or '_no single option recommended_'}",
        "",
        v.reasoning,
        "",
        "**Recommended actions**",
        bullets(v.recommended_actions),
    ]
    if v.resolution:
        lines += ["", f"**Resolved:** {v.resolution.chosen_option} by {v.resolution.resolved_by}"]
    return "\n".join(lines)


# ---------------------------------------------------------------- stats tab


def _pct(rate: float | None) -> str:
    return "—" if rate is None else f"{rate:.0%}"


def _usd(amount: float | None) -> str:
    return "—" if amount is None else f"${amount:.4f}"


def _card(label: str, value: str, sub: str = "", css: str = "") -> str:
    sub_html = f'<div class="sub">{html.escape(sub)}</div>' if sub else ""
    return (
        f'<div class="va-card {css}"><div class="label">{html.escape(label)}</div>'
        f'<div class="value">{html.escape(value)}</div>{sub_html}</div>'
    )


def model_mix(models: dict[str, int]) -> str:
    """{'google/gemini-…': 12, 'heuristic/heuristic': 3} -> 'Gemini Flash-Lite 12 · offline demo model 3'."""
    named: dict[str, int] = {}
    for key, count in models.items():
        provider, _, model = key.partition("/")
        label = friendly_model(provider, model)
        named[label] = named.get(label, 0) + count
    return " · ".join(f"{label} {count}" for label, count in sorted(named.items(), key=lambda kv: -kv[1]))


EMPTY_STATS = (
    '<div class="va-stats">No verdicts yet — run a sample on <strong>Try it</strong>, then refresh.</div>'
)
EMPTY_FILTERED_STATS = '<div class="va-stats">No verdicts match these filters.</div>'
ALL_AGENTS = "All agents"
PERIODS: dict[str, timedelta | None] = {
    "All time": None,
    "Last 24 hours": timedelta(days=1),
    "Last 7 days": timedelta(days=7),
    "Last 30 days": timedelta(days=30),
}


ANY_BASIS = "Any basis"
BASIS_CHOICES: dict[str, Basis | None] = {
    ANY_BASIS: None,
    "Rule applies directly": "direct",
    "By analogy to a rule": "analogy",
    "No rule": "none",
}


def agent_choices(agents: list[str]) -> list[str]:
    """The Stats tab's agent dropdown: everything first, then each stored `source.agent`."""
    return [ALL_AGENTS, *agents]


def stats_filter(
    agent: str | None, period: str | None, now: datetime | None = None, basis: str | None = None
) -> VerdictFilter:
    """The Stats tab's dropdowns as a filter; unknown values mean no filter (never an error)."""
    window = PERIODS.get(period or "")
    since = (now or datetime.now(UTC)) - window if window else None
    return VerdictFilter(
        agent=agent if agent and agent != ALL_AGENTS else None,
        since=since,
        basis=BASIS_CHOICES.get(basis or ""),
    )


def render_stats_summary(summary: VerdictSummary, *, filtered: bool = False) -> str:
    """Summary cards: volume, decisions, latency, metered cost, models and fallbacks."""
    if not summary.verdicts:
        return EMPTY_FILTERED_STATS if filtered else EMPTY_STATS
    d = summary.decisions
    scope = f"the most recent {summary.window:,}" if summary.verdicts >= summary.window else "all stored"
    p50 = "—" if summary.latency_p50_ms is None else format_latency(summary.latency_p50_ms)
    p95 = "—" if summary.latency_p95_ms is None else format_latency(summary.latency_p95_ms)
    escalated = f"{_pct(summary.escalation_rate)} to a human"
    cards = [
        _card("Verdicts", f"{summary.verdicts:,}", scope),
        _card("Approved", f"{d[Decision.APPROVED]:,}", css="approved"),
        _card("Rejected", f"{d[Decision.REJECTED]:,}", css="rejected"),
        _card("Escalated", f"{d[Decision.ESCALATED]:,}", escalated, css="escalated"),
        _card("Latency p50", p50, f"p95 {p95}"),
        _card("Metered cost", _usd(summary.cost_total_usd), f"avg {_usd(summary.cost_avg_usd)} per verdict"),
        _card("Fallbacks", f"{summary.fallbacks:,}", "answered by the offline model"),
    ]
    models = html.escape(model_mix(summary.models))
    return (
        f'<div class="va-cards">{"".join(cards)}</div>'
        f'<div class="va-stats"><span class="sub">Models: {models}</span></div>'
    )


FEEDBACK_HOWTO = (
    "<strong>No feedback yet.</strong> Record whether the human agreed with a verdict: "
    "<code>POST /api/v1/verdicts/{id}/feedback</code>, <code>verdict feedback &lt;id&gt; agree</code> "
    "(or <code>override</code>), or the MCP tool <code>record_feedback</code>."
)


def _agreement_table(title: str, groups: list[tuple[str, AgreementStats]]) -> str:
    cells = "".join(
        f"<tr><td>{html.escape(name)}</td><td>{_pct(a.agreement_rate)}</td>"
        f"<td>{a.agree} / {a.agree + a.override}</td></tr>"
        for name, a in groups
        if a.verdicts
    )
    return (
        f'<table class="va-agree"><thead><tr><th>{html.escape(title)}</th><th>agreement</th>'
        f"<th>agree / rated</th></tr></thead><tbody>{cells}</tbody></table>"
    )


def render_agreement(stats: FeedbackStats) -> str:
    """Agreement rate overall, per decision, per risk level and per basis; an empty state explains how to
    record it."""
    overall = stats.overall
    rated = overall.agree + overall.override
    if not rated:
        return f'<div class="va-stats va-empty">{FEEDBACK_HOWTO}</div>'
    cards = [
        _card("Agreement", _pct(overall.agreement_rate), "humans agreed with the verdict"),
        _card("Rated", f"{rated:,}", f"{overall.without_feedback:,} without feedback"),
        _card("Overridden", f"{overall.override:,}", "humans decided otherwise"),
    ]
    by_decision = [(d.value, a) for d, a in stats.by_decision.items()]
    by_risk = [(r.value, a) for r, a in stats.by_risk_level.items()]
    by_basis = list(stats.by_basis.items())
    return (
        f'<div class="va-cards">{"".join(cards)}</div><div class="va-agree-grid">'
        f"{_agreement_table('decision', by_decision)}{_agreement_table('risk', by_risk)}"
        f"{_agreement_table('basis', by_basis)}</div>"
    )


def stats_rows(verdicts: list[VerdictResult]) -> list[list[Any]]:
    """Recent verdicts table. Plain-text cells: the Dataframe shows them as text, never as HTML."""
    return [
        [
            v.created_at.strftime("%m-%d %H:%M"),  # the id stays in a gr.State for row selection
            MODE_LABELS.get(v.mode.value, v.mode.value),
            v.title,
            v.decision.value,
            v.risk_level.value,
            f"{v.confidence:.0%}",
            friendly_model(v.usage.provider, v.usage.model),
            format_latency(v.latency_ms),
            v.usage.cost_label(),
            v.basis or "—",
            v.feedback.outcome if v.feedback else "—",
        ]
        for v in verdicts
    ]

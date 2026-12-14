"""Markdown renderers: PR comments, auto ADR drafts and human-resolution ADRs."""

from __future__ import annotations

from datetime import UTC, datetime

from app.schemas import Citation, EscalationResolution, VerdictResult


def _sources(citations: list[Citation]) -> str:
    lines = [f"- `{c.source}` § {c.heading.split(' > ')[-1] or '-'} (score {c.score:.2f})" for c in citations]
    return "\n".join(lines) or "- (none)"


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) or "- (none)"


def pr_comment(
    *,
    decision: str,
    chosen: str | None,
    risk: str,
    confidence: float,
    reasoning: str,
    actions: list[str],
    citations: list[Citation],
) -> str:
    option = f" · **Option:** {chosen}" if chosen else ""
    return (
        f"### verdict-agent: {decision}\n\n"
        f"**Risk:** {risk} · **Confidence:** {confidence:.2f}{option}\n\n"
        f"{reasoning}\n\n"
        f"#### Recommended actions\n{_bullets(actions)}\n\n"
        f"#### Sources\n{_sources(citations)}\n"
    )


def escalation_comment(
    *,
    reason: str,
    options: list[str],
    recommendation: str | None,
    risk: str,
    confidence: float,
    reasoning: str,
    actions: list[str],
    citations: list[Citation],
) -> str:
    if options:
        opts = "\n".join(
            f"{i}. {o}{' **(recommended)**' if o == recommendation else ''}" for i, o in enumerate(options, 1)
        )
    else:
        opts = "_No options were provided; the agent's recommendation is below._"
    rec = recommendation or "No safe recommendation: needs a human ruling."
    return (
        "### verdict-agent: ESCALATED — human decision required\n\n"
        f"**Why escalated:** {reason}\n\n"
        f"**Risk:** {risk} · **Confidence:** {confidence:.2f}\n\n"
        f"#### Options\n{opts}\n\n"
        f"#### Recommendation\n{rec}\n\n{reasoning}\n\n"
        f"#### Suggested next steps\n{_bullets(actions)}\n\n"
        f"#### Evidence\n{_sources(citations)}\n\n"
        "_Resolve this escalation in the verdict-agent control plane; the ruling is stored as an ADR._\n"
    )


def adr_draft(
    *,
    title: str,
    question: str,
    options: list[str],
    chosen: str | None,
    reasoning: str,
    actions: list[str],
    citations: list[Citation],
) -> str:
    today = datetime.now(UTC).date().isoformat()
    considered = _bullets(options) if options else "- Proceed as proposed"
    return (
        f"# ADR-DRAFT: {title}\n\n"
        "- Status: Proposed (auto-approved by verdict-agent, pending human acknowledgement)\n"
        f"- Date: {today}\n\n"
        f"## Context\n\n{question}\n\n"
        f"## Options considered\n\n{considered}\n\n"
        f"## Decision\n\n{chosen or 'Proceed as proposed.'}\n\n"
        f"## Rationale\n\n{reasoning}\n\n{_sources(citations)}\n\n"
        f"## Consequences\n\n{_bullets(actions)}\n"
    )


def human_adr(verdict: VerdictResult, resolution: EscalationResolution, adr_id: str) -> str:
    return (
        f"# {adr_id}: {verdict.title}\n\n"
        f"- Status: Accepted (human ruling on an escalated verdict)\n"
        f"- Date: {resolution.resolved_at.date().isoformat()}\n"
        f"- Decided by: {resolution.resolved_by}\n"
        f"- Source verdict: {verdict.id} ({verdict.mode.value})\n\n"
        f"## Context\n\n{verdict.title}. The agent escalated: {verdict.escalation_reason or 'n/a'}\n\n"
        f"Agent reasoning: {verdict.reasoning}\n\n"
        f"## Decision\n\n{resolution.chosen_option}\n\n"
        f"## Rationale\n\n{resolution.note or 'No note provided.'}\n\n"
        f"## Agent recommendation\n\n{verdict.chosen_option or 'none'}\n\n"
        f"## Sources\n\n{_sources(verdict.citations)}\n"
    )

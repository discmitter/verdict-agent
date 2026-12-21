"""Markdown renderers: PR comments, auto ADR drafts and human-resolution ADRs."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from string import Template

from app.rag.chunker import front_matter
from app.schemas import BASIS_LABELS, Citation, EscalationResolution, VerdictResult

ADR_TEMPLATE_MAX_BYTES = 64_000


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
    rejected: str | None = None,
    basis: str | None = None,
) -> str:
    option = ""
    if rejected:
        option += f" · **Rejected:** {rejected}"
    if chosen:
        option += f" · **{'Instead' if decision == 'REJECTED' else 'Option'}:** {chosen}"
    option += f" · **Basis:** {BASIS_LABELS.get(basis, basis)}" if basis else ""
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
    adr_writeback: bool = True,
    basis: str | None = None,
) -> str:
    if options:
        opts = "\n".join(
            f"{i}. {o}{' **(recommended)**' if o == recommendation else ''}" for i, o in enumerate(options, 1)
        )
    else:
        opts = "_No options were provided; the agent's recommendation is below._"
    rec = recommendation or "No safe recommendation: needs a human ruling."
    stored = "stored as an ADR" if adr_writeback else "recorded on the verdict"
    basis_note = f" · **Basis:** {BASIS_LABELS.get(basis, basis)}" if basis else ""
    return (
        "### verdict-agent: ESCALATED — human decision required\n\n"
        f"**Why escalated:** {reason}\n\n"
        f"**Risk:** {risk} · **Confidence:** {confidence:.2f}{basis_note}\n\n"
        f"#### Options\n{opts}\n\n"
        f"#### Recommendation\n{rec}\n\n{reasoning}\n\n"
        f"#### Suggested next steps\n{_bullets(actions)}\n\n"
        f"#### Evidence\n{_sources(citations)}\n\n"
        f"_Resolve this escalation in the verdict-agent control plane; the ruling is {stored}._\n"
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


def human_adr_fields(verdict: VerdictResult, resolution: EscalationResolution, adr_id: str) -> dict[str, str]:
    """Placeholders of an ADR_TEMPLATE_PATH template. Values are PII-redacted, like the verdict itself."""
    return {
        "adr_id": adr_id,
        "verdict_id": verdict.id,
        "title": verdict.title,
        "mode": verdict.mode.value,
        "decision": resolution.chosen_option,
        "chosen_option": resolution.chosen_option,
        "note": resolution.note,
        "resolver": resolution.resolved_by,
        "date": resolution.resolved_at.date().isoformat(),
        "scope": verdict.scopes[0] if verdict.scopes else "",
        "scopes": ", ".join(verdict.scopes),
        "reasoning": verdict.reasoning,
        "recommendation": verdict.chosen_option or "",
        "escalation_reason": verdict.escalation_reason or "",
        "sources": _sources(verdict.citations),
    }


def render_human_adr(
    verdict: VerdictResult, resolution: EscalationResolution, adr_id: str, template: Template | None = None
) -> str:
    """The built-in ADR, or `template` filled in. Unknown placeholders stay as they are (safe_substitute)."""
    if template is None:
        return human_adr(verdict, resolution, adr_id)
    return template.safe_substitute(human_adr_fields(verdict, resolution, adr_id))


def load_adr_template(path: str | Path) -> Template:
    """Read ADR_TEMPLATE_PATH at startup, so a bad path or template fails fast instead of on a resolve."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValueError(f"ADR_TEMPLATE_PATH {path} cannot be read: {exc.strerror}") from None
    if len(raw) > ADR_TEMPLATE_MAX_BYTES:
        raise ValueError(f"ADR_TEMPLATE_PATH {path} exceeds {ADR_TEMPLATE_MAX_BYTES} bytes")
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n")  # a template saved on Windows
    except UnicodeDecodeError:
        raise ValueError(f"ADR_TEMPLATE_PATH {path} is not valid UTF-8") from None
    if not text.strip():
        raise ValueError(f"ADR_TEMPLATE_PATH {path} is empty")
    declared = front_matter(text).get("authority", "rule").strip().lower()
    if declared != "rule":  # human rulings are rules (ADR-A12); a template must not demote them
        raise ValueError(f"ADR_TEMPLATE_PATH {path} declares authority '{declared[:40]}'; rulings are rules")
    return Template(text)

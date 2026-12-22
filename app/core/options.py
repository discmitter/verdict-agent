"""Which of the request's options a verdict chose: a validated 0-based index plus the option's exact text.

Models paraphrase options or copy the list numbering into the answer ("1. Add tenacity", "Option A: ...").
The index is the source of truth when it is valid; free text is matched back to an option only when the
model gave no usable index, and only when exactly one option matches.

Meaning (ADR-A18 amended): `chosen_option_index` is always the option to PURSUE - the one approved, the one
recommended when escalated, or the alternative to pursue instead when rejected. `rejected_option_index`
names the option a REJECTED verdict rejects, and is set on REJECTED only.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.schemas import Decision

# "1. x", "2) x", "[0] x", "(b) x", "Option 2: x", "option A - x". A bare letter needs punctuation after it,
# so "A new client" keeps its first word.
_LABEL = re.compile(
    r"^\s*(?:"
    r"option\s+(?:\d{1,2}|[a-z])\b\s*[.):\-–—]?"
    r"|[\[(]\s*(?:\d{1,2}|[a-z])\s*[\])]\s*[.:\-–—]?"
    r"|(?:\d{1,2}|[a-z])\s*[.):]"
    r")\s*",
    re.IGNORECASE,
)


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text).casefold()
    text = re.sub(r"[`*_\"'“”‘’]", "", text)  # Markdown emphasis and quotes the model may add
    return re.sub(r"\s+", " ", text).strip().rstrip(".!;:").strip()


def _forms(text: str) -> set[str]:
    forms = {_normalise(text), _normalise(_LABEL.sub("", text, count=1))}
    forms.discard("")
    return forms


def match_option(text: str | None, options: list[str]) -> int | None:
    """Index of the one option `text` names (list labels, case and spacing ignored); else None."""
    if not text or not options:
        return None
    wanted = _forms(text)
    hits = [i for i, option in enumerate(options) if _forms(option) & wanted]
    return hits[0] if len(hits) == 1 else None


def resolve_choice(index: int | None, text: str | None, options: list[str]) -> tuple[int | None, str | None]:
    """(chosen_option_index, chosen_option): a valid index wins and yields the exact option text.

    An out-of-range index (or any index when no options were given) is dropped, then the text is matched.
    Text that matches no option is kept as is: with no options, or in incident triage, the model's own
    recommendation is still useful to the human.
    """
    if index is not None and 0 <= index < len(options):
        return index, options[index]
    found = match_option(text, options)
    if found is not None:
        return found, options[found]
    return None, text


@dataclass(frozen=True)
class Choice:
    """A draft's option fields after validation; `notes` say what was corrected (for the trace)."""

    chosen_index: int | None
    chosen: str | None
    rejected_index: int | None
    rejected: str | None
    notes: tuple[str, ...] = ()


def normalise_choice(
    decision: Decision,
    chosen_index: int | None,
    chosen_text: str | None,
    rejected_index: int | None,
    options: list[str],
) -> Choice:
    """Validate a draft's option fields against the request's options and the decision.

    - The chosen option is resolved as by `resolve_choice` (index first, then the one matching text).
    - A rejected index outside the options is dropped, and so is one on any decision but REJECTED.
    - On REJECTED, a chosen index equal to the rejected one is a contradiction: the rejection stands and the
      chosen option (the alternative to pursue) becomes none. A REJECTED verdict on a single option that
      names it only as chosen is read as rejecting it, as the older meaning of the field had it.
    """
    notes: list[str] = []
    index, chosen = resolve_choice(chosen_index, chosen_text, options)
    rejected = rejected_index
    if rejected is not None and not 0 <= rejected < len(options):
        notes.append(f"rejected_option_index {rejected} outside the {len(options)} option(s): dropped")
        rejected = None
    if rejected is not None and decision != Decision.REJECTED:
        notes.append(f"rejected_option_index is set only on REJECTED, not {decision.value}: dropped")
        rejected = None
    if decision == Decision.REJECTED:
        if rejected is not None and index == rejected:
            notes.append(
                f"option [{rejected}] was both chosen and rejected: kept as rejected, no alternative"
            )
            index, chosen = None, None
        elif rejected is None and index is not None and len(options) == 1:
            notes.append("REJECTED with its only option chosen: read as the rejected option")
            rejected, index, chosen = index, None, None
    return Choice(
        chosen_index=index,
        chosen=chosen,
        rejected_index=rejected,
        rejected=options[rejected] if rejected is not None else None,
        notes=tuple(notes),
    )

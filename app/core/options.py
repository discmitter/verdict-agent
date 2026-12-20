"""Which of the request's options a verdict chose: a validated 0-based index plus the option's exact text.

Models paraphrase options or copy the list numbering into the answer ("1. Add tenacity", "Option A: ...").
The index is the source of truth when it is valid; free text is matched back to an option only when the
model gave no usable index, and only when exactly one option matches.
"""

from __future__ import annotations

import re
import unicodedata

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

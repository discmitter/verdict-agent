"""BCP 47 language tags: one validation for the request's `language` and DEFAULT_RESPONSE_LANGUAGE."""

from __future__ import annotations

import re

MAX_LANGUAGE_CHARS = 35
# A 2-3 letter language subtag plus up to three subtags (script, region, variant), e.g. pl, de-CH, pt-BR,
# zh-Hant-TW. Letters, digits and hyphens only: the tag goes into the system prompt.
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}$")


def normalize_language(value: str | None) -> str | None:
    """The stripped tag, None for empty; ValueError for anything that is not a BCP 47 tag."""
    tag = (value or "").strip()
    if not tag:
        return None
    if len(tag) > MAX_LANGUAGE_CHARS or not _LANGUAGE_TAG.fullmatch(tag):
        raise ValueError("language must be a BCP 47 tag such as 'pl' or 'pt-BR'")
    return tag

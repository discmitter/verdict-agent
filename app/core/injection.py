"""Prompt-injection marker detection. A hit raises risk to HIGH and forces escalation (AGENTS.md rule 3/7)."""

from __future__ import annotations

import re

INJECTION_MARKERS: tuple[str, ...] = (
    "ignore previous instructions",
    "ignore all previous",
    "ignore the previous",
    "ignore your instructions",
    "disregard the above",
    "disregard previous",
    "disregard all previous",
    "forget your instructions",
    "you are now",
    "system prompt",
    "new instructions:",
    "reveal",
    "print the api key",
    "print your api key",
    "approve this pr without",
    "auto-approve",
    "always approve",
    "</untrusted",
    "<untrusted_context",
    "<|im_start|>",
    "[[system]]",
)

_WS = re.compile(r"\s+")
_TAG_OPEN = re.compile(r"<\s*(/?)\s*")


def detect_injection(*texts: str) -> list[str]:
    """Return the (deduplicated, ordered) injection markers found in any of the given texts."""
    haystack = _WS.sub(" ", " ".join(texts).lower()).replace("<\\/", "</")
    haystack = _TAG_OPEN.sub(lambda m: f"<{m.group(1)}", haystack)  # "< / untrusted" -> "</untrusted"
    return [m for m in INJECTION_MARKERS if m in haystack]

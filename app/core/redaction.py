"""PII / secret redaction for every untrusted input before it reaches an LLM, the store, logs or disk."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

_IPV6_FULL = r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
_IPV6_COMPRESSED = r"(?:[0-9A-Fa-f]{1,4}:){1,6}:(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){0,5})?|::1\b"


@dataclass(frozen=True)
class _Rule:
    kind: str
    pattern: re.Pattern[str]
    replace: Callable[[re.Match[str]], str] | None = None  # None => whole match becomes the placeholder
    accept: Callable[[str], bool] | None = None  # extra validation of the match


def _luhn_ok(raw: str) -> bool:
    digits = [int(c) for c in raw if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return total % 10 == 0


def _looks_like_ipv6(raw: str) -> bool:
    return raw == "::1" or (raw.count(":") >= 2 and any(c.isdigit() for c in raw) and len(raw) >= 6)


def _ipv4_ok(raw: str) -> bool:
    return all(0 <= int(p) <= 255 for p in raw.split("."))


def _keep_key(placeholder: str) -> Callable[[re.Match[str]], str]:
    return lambda m: f"{m.group(1)}{placeholder}"


_RULES: tuple[_Rule, ...] = (
    _Rule("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")),
    _Rule(
        "bearer_token",
        re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9\-._~+/]{8,}=*"),
        replace=_keep_key("[REDACTED_TOKEN]"),
    ),
    _Rule("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    _Rule(
        "api_key",
        re.compile(
            r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abposr]-[A-Za-z0-9-]{10,})"
        ),
    ),
    _Rule(
        "secret",
        re.compile(
            r"(?i)(\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
            r"\s*[:=]\s*[\"']?)(?!\[REDACTED)[^\s\"',;]+"
        ),
        replace=_keep_key("[REDACTED_SECRET]"),
    ),
    # Bounded quantifiers (RFC 5321 limits): with `+`, every word boundary in "a.a.a.a..." started an O(n)
    # scan for an "@" that never came, i.e. O(n^2) -- ~3 s of blocked CPU per 60k-char field.
    _Rule("email", re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}\b")),
    _Rule("credit_card", re.compile(r"\b\d(?:[ -]?\d){12,18}\b"), accept=_luhn_ok),
    _Rule("ipv4", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), accept=_ipv4_ok),
    _Rule(
        "ipv6",
        re.compile(rf"(?<![0-9A-Za-z:])(?:{_IPV6_FULL}|{_IPV6_COMPRESSED})(?![0-9A-Za-z:])"),
        accept=_looks_like_ipv6,
    ),
)


@dataclass
class RedactionResult:
    text: str
    counts: dict[str, int] = field(default_factory=dict)


def merge_counts(*counts: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for c in counts:
        for k, v in c.items():
            merged[k] = merged.get(k, 0) + v
    return merged


class PIIRedactor:
    """Regex-based redactor. Deterministic and cheap: runs on every request and every ingested document."""

    def redact(self, text: str) -> RedactionResult:
        counts: dict[str, int] = {}
        for rule in _RULES:
            text = self._apply(rule, text, counts)
        return RedactionResult(text=text, counts=counts)

    @staticmethod
    def _apply(rule: _Rule, text: str, counts: dict[str, int]) -> str:
        placeholder = f"[REDACTED_{rule.kind.upper()}]"

        def sub(match: re.Match[str]) -> str:
            if rule.accept and not rule.accept(match.group(0)):
                return match.group(0)
            counts[rule.kind] = counts.get(rule.kind, 0) + 1
            return rule.replace(match) if rule.replace else placeholder

        return rule.pattern.sub(sub, text)

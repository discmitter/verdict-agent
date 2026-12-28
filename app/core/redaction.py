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
    accept: Callable[[re.Match[str]], bool] | None = None  # extra validation, sees the surrounding text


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


# A bare 13-19 digit run is a card number only with evidence: ~10% of millisecond timestamps, snowflake ids
# and offsets pass Luhn by chance. Evidence = printed in card groups, a card keyword just before it, or a
# 15/16-digit run with a card-network prefix (timestamps start with 1, snowflake ids are longer).
_CARD_GROUPS = re.compile(r"\d{4}([ -])\d{4}\1\d{4}\1\d{4}(?:\1\d{3})?|\d{4}([ -])\d{6}\2\d{4,5}")
_CARD_KEYWORD = re.compile(
    r"(?i)(?:\w*card\w*|\bcc(?:n|_?num\w*)?|\bpan|\bvisa|\bmaster\s?card|\bamex|\bamerican express"
    r"|\bdiscover|\bmaestro|\bjcb|\bcredit|\bdebit|\bkart[aeyąę]\w*|\btarjeta|\bcarte|\w*karte)\W{0,3}"
    r"(?:\w+\W{1,3}){0,2}$"
)
_CARD_NETWORK = {15: re.compile(r"3[47]"), 16: re.compile(r"4|5[1-5]|2[2-7]|6011|65|64[4-9]")}
_KEYWORD_WINDOW = 40


def _card_ok(m: re.Match[str]) -> bool:
    raw = m.group(0)
    if not _luhn_ok(raw):
        return False
    if _CARD_GROUPS.fullmatch(raw):
        return True
    before = m.string[max(0, m.start() - _KEYWORD_WINDOW) : m.start()]
    if _CARD_KEYWORD.search(before):
        return True
    network = _CARD_NETWORK.get(len(raw)) if raw.isdigit() else None
    return bool(network and network.match(raw))


def _looks_like_ipv6(m: re.Match[str]) -> bool:
    raw = m.group(0)
    return raw == "::1" or (raw.count(":") >= 2 and any(c.isdigit() for c in raw) and len(raw) >= 6)


# Dotted quads that are versions: "version 1.2.3.4", AssemblyVersion("1.0.0.0"), "pkg==1.2.3.4",
# "1.2.3.4-beta", "aspnet:8.0.1.0-alpine", or a quad inside a longer dotted number ("1.2.3.4.5").
_VERSION_BEFORE = re.compile(
    r"(?i)(?:\w*version|\bver|\bbuild|\brev(?:ision)?|\bv)[\s\"':=(>]*$|[=<>~!]=\s*$|[~^]$"
)
_VERSION_AFTER = re.compile(r"\.\d|[-+][A-Za-z]")


def _ipv4_ok(m: re.Match[str]) -> bool:
    if not all(0 <= int(p) <= 255 for p in m.group(0).split(".")):
        return False
    before = m.string[max(0, m.start() - 24) : m.start()]
    if before.endswith(".") and before[-2:-1].isdigit():
        return False
    return not (_VERSION_BEFORE.search(before) or _VERSION_AFTER.match(m.string, m.end()))


def _keep_key(placeholder: str) -> Callable[[re.Match[str]], str]:
    return lambda m: f"{m.group(1)}{placeholder}"


# PEM and PGP private key blocks (RSA, EC, DSA, OPENSSH, ENCRYPTED, ...), also with literal "\n" escapes as
# in a service-account JSON pasted into a log. The body cannot contain "-----", so a header without its footer
# scans only up to the next run of dashes: linear on any input, and bounded (an 8192-bit RSA key is ~6.5k).
_PEM_LABEL = r"(?:[A-Z0-9]{1,16} ){0,3}PRIVATE KEY(?: BLOCK)?-----"
_PRIVATE_KEY = rf"-----BEGIN {_PEM_LABEL}(?:[A-Za-z0-9+/=\\\s:,.]|-(?!----)){{1,16384}}-----END {_PEM_LABEL}"

# Documented GitLab token prefixes (docs.gitlab.com/security/tokens/#token-prefixes).
_GITLAB_PREFIX = r"gl(?:pat|oas|dt|rtr?|cbt|jsrt|ptt|ft|imt|agent|wt|soat|ffct|hcat)-"


_RULES: tuple[_Rule, ...] = (
    _Rule("private_key", re.compile(_PRIVATE_KEY)),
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
            r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abposr]-[A-Za-z0-9-]{10,}"
            rf"|AIza[0-9A-Za-z_-]{{35}}(?![0-9A-Za-z_-])|{_GITLAB_PREFIX}[A-Za-z0-9_-]{{20,}})"
        ),
    ),
    # A password in a URL ("postgres://app:s3cret@db:5432"): only the password goes; scheme, user and host
    # stay so the log line keeps its meaning. Runs before "email", which would eat "s3cret@db.example.com"
    # whole. The password runs to the last "@" before a delimiter, so a raw "@" in it does not leak the rest.
    _Rule(
        "secret",
        re.compile(
            r"(\b[A-Za-z][A-Za-z0-9+.-]{1,31}://[^\s:/?#@\"'<>]{0,256}:)(?!\[REDACTED)[^\s/?#\"'<>]{1,256}(?=@)"
        ),
        replace=_keep_key("[REDACTED_SECRET]"),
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
    _Rule("credit_card", re.compile(r"\b\d(?:[ -]?\d){12,18}\b"), accept=_card_ok),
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
            if rule.accept and not rule.accept(match):
                return match.group(0)
            counts[rule.kind] = counts.get(rule.kind, 0) + 1
            return rule.replace(match) if rule.replace else placeholder

        return rule.pattern.sub(sub, text)

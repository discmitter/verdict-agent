"""Knowledge scopes: one knowledge base, partitioned by folder into teams, domains or projects.

A document's scope is its folder: `payments/checkout/ADR-7.md` is in `payments/checkout`; a file at the root
is company-wide (scope ""). `decisions/` folders hold human rulings and belong to their parent scope.

A request for scope S sees S and everything below it, plus every folder above it up to the company-wide root,
so team-specific rules sit on top of shared standards. No scope means the whole knowledge base.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from fnmatch import fnmatchcase

MAX_SCOPES = 10
MAX_SCOPE_CHARS = 200
DECISIONS_DIR = "decisions"
MAX_EXCLUDES = 20
MAX_EXCLUDE_CHARS = 300
MAX_SEGMENT_CHARS = 64
_INNER_PUNCTUATION = frozenset("_.- ")


def fold(text: str) -> str:
    """NFC, lower-cased: one spelling per name, so NFD input (macOS file names) matches NFC input."""
    return unicodedata.normalize("NFC", text.lower())


def is_safe_name(name: str, max_chars: int) -> bool:
    """A file or folder name: Unicode letters, digits and '_' first, then also '._- ' and combining marks.

    Expects NFC input. Rejects path separators, control and format characters and a leading dot.
    """
    if not name or len(name) > max_chars or not (name[0].isalnum() or name[0] == "_"):
        return False
    return all(
        c.isalnum() or c in _INNER_PUNCTUATION or unicodedata.category(c).startswith("M") for c in name[1:]
    )


def normalize_scope(raw: str) -> str:
    """Folded `team/project` path. Raises ValueError for traversal, empty or malformed segments."""
    text = fold(raw.replace("\\", "/").strip().strip("/"))
    if not text or len(text) > MAX_SCOPE_CHARS:
        raise ValueError(f"scope must be 1-{MAX_SCOPE_CHARS} characters")
    segments = [s.strip() for s in text.split("/")]
    for segment in segments:
        if segment in ("", ".", "..") or not is_safe_name(segment, MAX_SEGMENT_CHARS):
            raise ValueError(f"invalid scope segment {segment!r}: use letters, digits, '_' and '.- '")
    kept = [s for s in segments if s != DECISIONS_DIR]
    if not kept:
        raise ValueError(f"{DECISIONS_DIR!r} is not a scope")
    return "/".join(kept)


def normalize_scopes(raw: Sequence[str]) -> list[str]:
    """Normalized, de-duplicated, order-preserving. Raises ValueError (pydantic reports it as a 422)."""
    if len(raw) > MAX_SCOPES:
        raise ValueError(f"at most {MAX_SCOPES} scopes")
    return list(dict.fromkeys(normalize_scope(s) for s in raw))


def normalize_excludes(raw: Sequence[str]) -> list[str]:
    """Document paths or glob patterns (`prs/pr-121-*`), relative to the knowledge base root, folded."""
    if len(raw) > MAX_EXCLUDES:
        raise ValueError(f"at most {MAX_EXCLUDES} exclude patterns")
    patterns: list[str] = []
    for item in raw:
        text = fold(item.replace("\\", "/").strip().lstrip("/"))
        if not text or len(text) > MAX_EXCLUDE_CHARS:
            raise ValueError(f"exclude patterns must be 1-{MAX_EXCLUDE_CHARS} characters")
        if ".." in text.split("/"):
            raise ValueError(f"invalid exclude pattern {item!r}")
        patterns.append(text)
    return list(dict.fromkeys(patterns))


def is_excluded(source: str, patterns: Sequence[str]) -> bool:
    """Shell-style match on the whole path, case-insensitive; `*` also crosses folders."""
    path = fold(source)
    return any(fnmatchcase(path, p) for p in patterns)


def scope_of(source: str) -> str:
    """Scope of a normalized document path: its folded folder without `decisions` segments."""
    folders = fold(source).split("/")[:-1]
    return "/".join(f for f in folders if f != DECISIONS_DIR)


def scope_tree(scope: str) -> list[str]:
    """The scope and its ancestors, e.g. 'a/b' -> ['a', 'a/b']; empty for company-wide documents."""
    parts = scope.split("/") if scope else []
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]

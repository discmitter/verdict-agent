"""Helpers shared by the REST clients (`verdict evaluate --url`, `verdict mcp --url`). Stdlib only."""

from __future__ import annotations

from collections.abc import Mapping


def retry_hint(headers: Mapping[str, str]) -> str:
    """' (retry after N s)' when a response says when to come back (429, 503 while the engine starts)."""
    retry_after = str(headers.get("Retry-After", "")).strip()
    return f" (retry after {retry_after} s)" if retry_after.isdigit() else ""

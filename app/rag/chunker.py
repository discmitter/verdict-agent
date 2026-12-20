"""Markdown chunking by heading, keeping the file and heading path as metadata."""

from __future__ import annotations

import re
from dataclasses import dataclass

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_META = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$")


@dataclass(frozen=True)
class Chunk:
    source: str
    heading: str  # heading path, e.g. "ADR-001: Tech stack > Approved runtime libraries"
    text: str  # body text of the section (without the heading line)
    index: int

    @property
    def embedding_text(self) -> str:
        return f"{self.source}\n{self.heading}\n{self.text}"


def _strip_front_matter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            return text[end + 4 :].lstrip("\n")
    return text


def front_matter(text: str) -> dict[str, str]:
    """Flat `key: value` pairs of a leading `---` block (keys lower-cased); nested YAML is ignored."""
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end == -1:
        return {}
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if match := _META.match(line):
            meta[match.group(1).lower()] = match.group(2).strip("'\"")
    return meta


def _sections(text: str) -> list[tuple[str, str]]:
    """Split into (heading_path, body) pairs; headings inside code fences are ignored."""
    stack: list[tuple[int, str]] = []
    sections: list[tuple[str, str]] = []
    body: list[str] = []
    in_fence = False

    def flush() -> None:
        content = "\n".join(body).strip()
        if content:
            sections.append((" > ".join(t for _, t in stack), content))
        body.clear()

    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        match = None if in_fence else _HEADING.match(line)
        if match:
            flush()
            level = len(match.group(1))
            stack = [(lvl, t) for lvl, t in stack if lvl < level]
            stack.append((level, match.group(2).strip()))
        else:
            body.append(line)
    flush()
    return sections


def _split_long(body: str, max_chars: int) -> list[str]:
    if len(body) <= max_chars:
        return [body]
    parts: list[str] = []
    current = ""
    for para in re.split(r"\n\s*\n", body):
        pieces = [para[i : i + max_chars] for i in range(0, len(para), max_chars)] or [""]
        for piece in pieces:
            if current and len(current) + len(piece) + 2 > max_chars:
                parts.append(current)
                current = piece
            else:
                current = f"{current}\n\n{piece}" if current else piece
    if current.strip():
        parts.append(current)
    return parts


def chunk_markdown(source: str, text: str, max_chars: int = 800) -> list[Chunk]:
    chunks: list[Chunk] = []
    for heading, body in _sections(_strip_front_matter(text.replace("\r\n", "\n"))):
        for part in _split_long(body, max_chars):
            chunks.append(Chunk(source=source, heading=heading, text=part.strip(), index=len(chunks)))
    return chunks

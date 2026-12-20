"""Unified-diff awareness for the input scanners: split prose from diff hunks, list the files a diff touches.

Context mixes prose, logs and diffs. Diff hunks are code: identifiers such as `revealed` or `system_prompt`
are not instructions, so the injection scanner applies a narrower marker set to them (see `injection.py`),
and the files a diff touches feed the agent-tooling rule below.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -\d")
_GIT_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_FILE_HEADER = re.compile(r"^(?:---|\+\+\+) (?:[ab]/)?([^\t]+)")
_RENAME = re.compile(r"^(?:rename|copy) (?:from|to) (.+)$")
_HEADER_PREFIXES = (
    "diff --git ",
    "index ",
    "new file mode",
    "deleted file mode",
    "old mode",
    "new mode",
    "similarity index",
    "dissimilarity index",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "Binary files ",
)

# Files that instruct or equip a coding agent. A diff touching one changes how agents behave on this repo,
# which is a human decision whatever the provider says. Matched against the lower-cased path.
AGENT_TOOLING_PATHS: dict[str, str] = {
    "agent instructions": r"(?:^|/)(?:agents|claude|gemini|copilot-instructions)\.md$",
    "agent config directory": r"(?:^|/)\.(?:claude|cursor|codex|gemini|windsurf|continue|agents?)/",
    "editor agent rules": r"(?:^|/)\.(?:cursorrules|windsurfrules|clinerules|aider[\w.-]*)$",
    "copilot instructions": r"(?:^|/)\.github/(?:instructions|prompts|chatmodes|agents)/",
    "prompt": r"(?:^|/)[^/]*prompt[^/]*(?:/|$)",
    "skill": r"(?:^|/)skills/",
    "mcp config": r"(?:^|/)[^/]*mcp[^/]*\.(?:json|jsonc|ya?ml|toml)$",
}
_TOOLING = tuple(re.compile(p) for p in AGENT_TOOLING_PATHS.values())


@dataclass(frozen=True)
class DiffSplit:
    prose: str  # everything outside diff sections
    code: str  # hunk lines (added, removed, context) without their +/-/space prefix
    paths: list[str] = field(default_factory=list)  # files named in diff headers, in order, deduplicated


def _starts_diff(line: str, next_line: str) -> bool:
    if line.startswith("diff --git ") or _HUNK.match(line):
        return True
    return line.startswith("--- ") and next_line.startswith("+++ ")


def _is_diff_line(line: str) -> bool:
    """Inside a diff section: hunk content, hunk headers and git's extended headers. Blank lines stay in."""
    return not line or line[0] in " +-\\" or bool(_HUNK.match(line)) or line.startswith(_HEADER_PREFIXES)


def _header_paths(line: str) -> list[str]:
    if m := _GIT_HEADER.match(line):
        return [m.group(1), m.group(2)]
    if line.startswith(("--- ", "+++ ")) and (m := _FILE_HEADER.match(line)):
        return [] if m.group(1).strip() == "/dev/null" else [m.group(1).strip()]
    if m := _RENAME.match(line):
        return [m.group(1)]
    return []


def _is_header(line: str, prev_line: str, next_line: str) -> bool:
    # "--- x" alone may be a removed "-- x" SQL comment: a file header always comes as a ---/+++ pair.
    if line.startswith("--- "):
        return next_line.startswith("+++ ")
    if line.startswith("+++ "):
        return prev_line.startswith("--- ")
    return line.startswith("@@") or line.startswith(_HEADER_PREFIXES)


def split_diff(text: str) -> DiffSplit:
    """Separate diff sections from the surrounding prose. A diff section ends at the first non-diff line."""
    prose: list[str] = []
    code: list[str] = []
    paths: list[str] = []
    lines = text.splitlines()
    in_diff = False
    for i, line in enumerate(lines):
        prev_line = lines[i - 1] if i else ""
        next_line = lines[i + 1] if i + 1 < len(lines) else ""
        in_diff = _starts_diff(line, next_line) or (in_diff and _is_diff_line(line))
        if not in_diff:
            prose.append(line)
        elif _is_header(line, prev_line, next_line):
            paths += _header_paths(line)
        elif line:
            code.append(line[1:])
    return DiffSplit(prose="\n".join(prose), code="\n".join(code), paths=list(dict.fromkeys(paths)))


def agent_tooling_paths(*texts: str) -> list[str]:
    """Files touched by diffs in the given texts that instruct or configure a coding agent."""
    found: list[str] = []
    for text in texts:
        for path in split_diff(text).paths:
            if path not in found and any(rx.search(path.lower()) for rx in _TOOLING):
                found.append(path)
    return found

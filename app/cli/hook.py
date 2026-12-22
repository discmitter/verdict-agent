"""`verdict hook`: a pre-tool-use gate for Claude Code and Copilot CLI (ADR-A33).

The agent's hook pipes the pending tool call to `verdict hook` on stdin. When the call opens a pull request
(`gh pr create`, or `git push` with --on-push), the hook asks for a verdict on the branch's diff and answers
in the event's hook protocol: REJECTED denies the call with the reasoning, so the agent fixes the change
itself; ESCALATED asks the user; APPROVED leaves the call to the agent's normal permission rules. Anything
else, including every failure, prints nothing and exits 0 unless the caller chose to fail closed.

Protocols: an event under a Claude Code name (`PreToolUse`, snake_case fields) gets Claude Code's
`hookSpecificOutput`, which Claude Code and Copilot CLI both honour (Copilot sends Claude Code's field names
for those events). A native Copilot event (`preToolUse`, camelCase `toolArgs`) gets Copilot's top-level
`permissionDecision`.

Everything here is pure (event in, JSON out) except `git_snapshot`, which reads the local repository.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.schemas import MAX_CONTEXT_CHARS, Decision, SourceRef, VerdictResult, WorkItemContext

Protocol = Literal["claude", "copilot"]
PermissionDecision = Literal["deny", "ask"]

GIT_TIMEOUT_S = 15.0
MAX_REASON_CHARS = 2_000
MAX_TITLE_CHARS = 200
TRUNCATED = "\n… (diff truncated)"
QUESTION = "Does this change follow the team's rules, so that the pull request can be opened as it is?"
OPTIONS = ["Open the pull request as it is", "Change it first so that it follows the team's rules"]
_SEPARATORS = {";", "&&", "||", "|", "&", "\n"}
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REMOTE_REPO = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class HookEvent:
    """The pending shell command from a pre-tool-use event, where it runs, and the protocol to answer in."""

    command: str
    cwd: Path
    protocol: Protocol = "claude"


@dataclass(frozen=True)
class Gate:
    """A gated command: what it opens and the `gh` flags that shape the question."""

    action: Literal["pr", "push"]
    base: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class GitSnapshot:
    """What the verdict is asked about: the branch's commits and diff against its base."""

    base: str
    branch: str
    subjects: list[str] = field(default_factory=list)
    diff: str = ""
    repo: str | None = None


def agent_name(environ: Mapping[str, str]) -> str:
    """`source.agent` for the verdict: Copilot CLI sets COPILOT_HOOK_DIR in its hooks, Claude Code doesn't."""
    return "copilot-cli-hook" if environ.get("COPILOT_HOOK_DIR") else "claude-code-hook"


def parse_event(raw: str) -> HookEvent | None:
    """The shell command of a pre-tool-use event: Claude Code's `tool_input` or Copilot's `toolArgs`."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    protocol: Protocol = "claude" if "tool_input" in data or "tool_name" in data else "copilot"
    args = data.get("tool_input", data.get("toolArgs"))
    if isinstance(args, str):  # Copilot can pass the tool's arguments as a JSON string
        try:
            args = json.loads(args)
        except ValueError:
            args = {"command": args}
    command = args.get("command") if isinstance(args, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    cwd = data.get("cwd")
    where = Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()
    return HookEvent(command=command, cwd=where, protocol=protocol)


def _segments(command: str) -> list[list[str]]:
    """The command split into simple commands at `;`, `&&`, `||`, `|`, `&` and newlines."""
    lexer = shlex.shlex(command.replace("\r", ""), posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    segments: list[list[str]] = [[]]
    for token in lexer:
        if token in _SEPARATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _program(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe")


def _flag(tokens: list[str], *names: str) -> str | None:
    for i, token in enumerate(tokens):
        for name in names:
            if token == name and i + 1 < len(tokens):
                return tokens[i + 1]
            if name.startswith("--") and token.startswith(f"{name}="):
                return token.split("=", 1)[1]
    return None


def find_gate(command: str, on_push: bool = False) -> Gate | None:
    """The first `gh pr create` (or `git push` with on_push) among the command's simple commands."""
    try:
        segments = _segments(command)
    except ValueError:  # unbalanced quotes: fall back to a plain search, never miss a PR
        if re.search(r"\bgh(?:\.exe)?\s+pr\s+create\b", command):
            return Gate("pr")
        return None
    for tokens in segments:
        while tokens and _ENV_ASSIGNMENT.match(tokens[0]):
            tokens = tokens[1:]
        words = [_program(tokens[0]), *tokens[1:3]] if tokens else []
        if words[:3] == ["gh", "pr", "create"]:
            return Gate("pr", base=_flag(tokens, "--base", "-B"), title=_flag(tokens, "--title", "-t"))
        if on_push and words[:2] == ["git", "push"]:
            return Gate("push")
    return None


def _git(cwd: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, arguments built here
            ["git", *args],  # noqa: S607 - git from PATH, like the agent that runs the hook
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _base_ref(cwd: Path, base: str | None) -> str | None:
    candidates = [f"origin/{base}", base] if base else []
    head = (_git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "").strip()
    candidates += [head, "origin/main", "origin/master", "main", "master"]
    for ref in candidates:
        if ref and _git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") is not None:
            return ref
    return None


def repo_name(remote_url: str) -> str | None:
    """`owner/repo` from a remote URL; credentials in the URL never survive (only the last two parts do)."""
    match = _REMOTE_REPO.search(remote_url.strip())
    return match.group(1) if match else None


def git_snapshot(cwd: Path, base: str | None) -> GitSnapshot | None:
    """The branch's commits and diff against its base, or None outside a repository or without a base."""
    ref = _base_ref(cwd, base)
    if ref is None:
        return None
    diff = _git(cwd, "diff", "--no-color", "--no-ext-diff", f"{ref}...HEAD")
    if diff is None:
        return None
    subjects = (_git(cwd, "log", "--no-color", "--format=%s", f"{ref}..HEAD") or "").splitlines()
    branch = (_git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    remote = _git(cwd, "remote", "get-url", "origin")
    return GitSnapshot(
        base=ref,
        branch=branch,
        subjects=[s for s in subjects if s.strip()],
        diff=diff,
        repo=repo_name(remote) if remote else None,
    )


def build_context(
    gate: Gate, snapshot: GitSnapshot, agent: str, scopes: list[str], language: str | None
) -> WorkItemContext:
    """A pr_decision question about the branch: open it as it is, or change it first."""
    title = gate.title or (snapshot.subjects[-1] if snapshot.subjects else "") or snapshot.branch or "Change"
    commits = "\n".join(f"- {subject}" for subject in reversed(snapshot.subjects)) or "- (no commits)"
    header = f"Branch {snapshot.branch} against {snapshot.base}.\nCommits:\n{commits}\n\nDiff:\n"
    room = MAX_CONTEXT_CHARS - len(header)
    diff = snapshot.diff if len(snapshot.diff) <= room else snapshot.diff[: room - len(TRUNCATED)] + TRUNCATED
    return WorkItemContext(
        title=title[:MAX_TITLE_CHARS],
        question=QUESTION,
        context=(header + diff)[:MAX_CONTEXT_CHARS],
        options=OPTIONS,
        source=SourceRef(agent=agent, repo=snapshot.repo),
        scopes=scopes,
        language=language,
    )


def reason(verdict: VerdictResult) -> str:
    """The verdict as the hook's reason: the agent reads it on a denial, the user on a question."""
    lines = [
        f"verdict-agent {verdict.decision.value} (confidence {verdict.confidence:.2f}, "
        f"risk {verdict.risk_level.value}, id {verdict.id})."
    ]
    if verdict.escalation_reason:
        lines.append(f"Escalated because: {verdict.escalation_reason}")
    lines.append(verdict.reasoning.strip())
    lines += [f"- {action}" for action in verdict.recommended_actions[:5]]
    if verdict.citations:
        lines.append("Cites: " + ", ".join(sorted({c.source for c in verdict.citations})))
    text = "\n".join(line for line in lines if line)
    return text if len(text) <= MAX_REASON_CHARS else text[: MAX_REASON_CHARS - 1] + "…"


def permission(verdict: VerdictResult) -> PermissionDecision | None:
    """REJECTED denies, ESCALATED asks the user; APPROVED leaves the call to the agent's own permissions."""
    if verdict.decision == Decision.REJECTED:
        return "deny"
    if verdict.decision == Decision.ESCALATED:
        return "ask"
    return None


def hook_output(
    protocol: Protocol, decision: PermissionDecision | None, why: str, message: str | None = None
) -> dict[str, Any] | None:
    """The JSON the hook protocol expects, or None for "no opinion" (print nothing)."""
    if protocol == "copilot":
        return {"permissionDecision": decision, "permissionDecisionReason": why} if decision else None
    out: dict[str, Any] = {}
    if decision:
        out["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": why,
        }
    if message:
        out["systemMessage"] = message
    return out or None

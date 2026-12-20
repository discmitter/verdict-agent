"""Coding-agent CLIs as decision engines (LLM_PROVIDER=cli, ADR-A14).

An engine knows how to call one CLI non-interactively: its argv (no tools, no permission prompts, no session
kept), how to read its reply (a JSON envelope or plain text) and what an exhausted plan looks like. The prompt
always goes over stdin, never argv, so request data never shows in process listings. Adding an engine is a
small subclass plus an entry in `ENGINES`; the graph does not change.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Protocol

from app.core.config import CliEngineSettings, Settings

# verdict-agent's own secrets never reach a CLI process.
SERVICE_SECRETS = (
    "VERDICT_API_KEYS",
    "QDRANT_API_KEY",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
)
# Short, fixed and free of shell metacharacters: on Windows the npm shims run through cmd.exe.
INSTRUCTION = "Answer the request on standard input with the JSON object only."
_LIMIT = re.compile(
    r"usage limit|rate limit|limit reached|hit your (?:\w+ )?limit|quota|too many requests|"
    r"resource[_ ]exhausted|\b429\b|credits? (?:exhausted|exceeded)|(?:weekly|session|daily) limit",
    re.IGNORECASE,
)
_RESET_TEXT = re.compile(r"\bresets?\s+((?:at|in|on)\s+)?([0-9][^\n.;|]{0,30})", re.IGNORECASE)
_RESET_EPOCH = re.compile(r"\|(\d{10})\b")  # Claude Code: "Claude AI usage limit reached|1767225600"


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str


class ProcessRunner(Protocol):
    """Runs one CLI process. Raises TimeoutError after `timeout_s`, having killed the process tree."""

    async def __call__(
        self, argv: Sequence[str], stdin: str, timeout_s: float, cwd: str, env: Mapping[str, str]
    ) -> ProcessResult: ...


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the CLI and its children (npm shims start node under cmd.exe or sh)."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(OSError, TimeoutError):
        if sys.platform == "win32":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), 10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), 5)


async def run_process(
    argv: Sequence[str], stdin: str, timeout_s: float, cwd: str, env: Mapping[str, str]
) -> ProcessResult:
    """Default runner: stdin in, stdout/stderr out, the whole process tree killed on timeout or cancel."""
    extra: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=dict(env),
        **extra,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode("utf-8")), timeout_s)
    except BaseException:  # timeout, deadline cancellation, anything: never leave a CLI running
        await _kill_tree(proc)
        raise
    code = proc.returncode if proc.returncode is not None else -1
    return ProcessResult(code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


@dataclass(frozen=True)
class EngineReply:
    text: str  # the model's answer, unwrapped from the engine's envelope
    error: str | None = None  # the CLI reported a failure (its own message), e.g. an exhausted plan
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0


def is_limit_error(message: str) -> bool:
    return bool(_LIMIT.search(message))


def reset_hint(message: str) -> str:
    """`resets 3pm (Europe/Warsaw)` or `resets at 2026-01-01T00:00Z` when the CLI says, else ``."""
    if m := _RESET_EPOCH.search(message):
        when = datetime.fromtimestamp(int(m.group(1)), UTC).strftime("%Y-%m-%dT%H:%MZ")
        return f"resets at {when}"
    if m := _RESET_TEXT.search(message):
        return f"resets {m.group(1) or ''}{m.group(2).strip()}"
    return ""


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline `$defs` and drop titles, descriptions and defaults: a small schema for a CLI flag."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
            drop = {"title", "description", "default", "$defs"}
            return {k: walk(v) for k, v in node.items() if k not in drop}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    result: dict[str, Any] = walk(schema)
    return result


class CliEngine:
    """One coding-agent CLI. Subclasses set the class attributes and override what differs."""

    name: ClassVar[str]
    default_command: ClassVar[str]
    default_args: ClassVar[tuple[str, ...]] = ()
    # Variables the child must not see: API keys that would switch the CLI from the subscription to metered
    # billing, and markers that make the CLI think it is nested inside another session.
    drop_env: ClassVar[tuple[str, ...]] = ()

    def __init__(self, settings: CliEngineSettings | None = None) -> None:
        s = settings or CliEngineSettings()
        self.command = s.command or self.default_command
        self.model = s.model or None
        self.effort = s.effort or None
        self.args = list(s.args) if s.args is not None else list(self.default_args)

    def executable(self) -> str | None:
        """Full path of the CLI, or None when it is not installed (resolves .cmd shims on Windows)."""
        return shutil.which(self.command)

    def argv(self, executable: str, schema: dict[str, Any]) -> list[str]:
        return [executable, *self.args, *self.model_args(), *self.schema_args(schema), *self.trailing_args()]

    def model_args(self) -> list[str]:
        return ["--model", self.model] if self.model else []

    def schema_args(self, schema: dict[str, Any]) -> list[str]:
        """Native structured-output flag, where the CLI has one. Parsing stays the safety net."""
        return []

    def trailing_args(self) -> list[str]:
        return []

    def env(self, base: Mapping[str, str]) -> dict[str, str]:
        hidden = {*SERVICE_SECRETS, *self.drop_env}
        return {k: v for k, v in base.items() if k.upper() not in hidden}

    def parse(self, result: ProcessResult) -> EngineReply:
        """Plain-text engines: stdout is the answer; a non-zero exit is a failure."""
        if result.returncode != 0:
            return EngineReply(text=result.stdout, error=_failure_text(result))
        return EngineReply(text=result.stdout)


def _failure_text(result: ProcessResult) -> str:
    return (result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}")[-2000:]


class ClaudeCodeEngine(CliEngine):
    """Claude Code (`claude -p`). Flags verified with `claude --help` (2.1.x)."""

    name = "claude"
    default_command = "claude"
    default_args = (
        "--print",
        "--output-format", "json",
        "--tools", "",  # no built-in tools
        "--strict-mcp-config",  # no MCP servers (none are passed)
        "--permission-mode", "dontAsk",  # anything that would prompt is denied
        "--no-session-persistence",
        "--disable-slash-commands",
        "--system-prompt", INSTRUCTION,  # replaces the coding-agent prompt; our rules come over stdin
    )  # fmt: skip
    drop_env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE")

    def model_args(self) -> list[str]:
        return [*super().model_args(), *(["--effort", self.effort] if self.effort else [])]

    def schema_args(self, schema: dict[str, Any]) -> list[str]:
        return ["--json-schema", json.dumps(compact_schema(schema), separators=(",", ":"))]

    def parse(self, result: ProcessResult) -> EngineReply:
        data = _json_object(result.stdout)
        if data is None:
            return super().parse(result)
        usage = _dict(data.get("usage"))
        keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        tokens_in = sum(int(usage.get(k) or 0) for k in keys)
        model = next(iter(_dict(data.get("modelUsage"))), None)
        structured = data.get("structured_output")
        text = json.dumps(structured) if isinstance(structured, dict) else str(data.get("result") or "")
        failed = bool(data.get("is_error")) or result.returncode != 0
        return EngineReply(
            text=text,
            error=(str(data.get("result") or data.get("subtype") or "error"))[-2000:] if failed else None,
            model=model,
            input_tokens=tokens_in,
            output_tokens=int(usage.get("output_tokens") or 0),
        )


class GeminiCliEngine(CliEngine):
    """Gemini CLI (`gemini`). Flags verified with `gemini --help` (0.64): `--prompt` is appended to stdin."""

    name = "gemini"
    default_command = "gemini"
    default_args = ("--output-format", "json", "--approval-mode", "plan", "--prompt", INSTRUCTION)
    drop_env = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI")

    def parse(self, result: ProcessResult) -> EngineReply:
        data = _json_object(result.stdout) or _json_object(result.stderr)
        if data is None:
            return super().parse(result)
        error = data.get("error")
        message = str(error.get("message") or error) if isinstance(error, dict) else error
        models = _dict(_dict(data.get("stats")).get("models"))
        tokens = [_dict(_dict(m).get("tokens")) for m in models.values()]
        failed = bool(message) or result.returncode != 0
        return EngineReply(
            text=str(data.get("response") or ""),
            error=(str(message) if message else _failure_text(result)) if failed else None,
            model=next(iter(models), None),
            input_tokens=sum(int(t.get("prompt") or 0) for t in tokens),
            output_tokens=sum(int(t.get("candidates") or 0) for t in tokens),
        )


class CopilotCliEngine(CliEngine):
    """GitHub Copilot CLI (`copilot`). Flags verified with `copilot --help` (1.0.x); plain-text reply."""

    name = "copilot"
    default_command = "copilot"
    default_args = (
        "--prompt", INSTRUCTION,
        "--silent",
        "--no-color",
        "--no-custom-instructions",
        "--disable-builtin-mcps",
        "--no-ask-user",
        "--no-auto-update",
        "--deny-tool=shell",
        "--deny-tool=write",  # prompt mode denies anything else that would ask for approval
    )  # fmt: skip

    def model_args(self) -> list[str]:
        return [*super().model_args(), *(["--reasoning-effort", self.effort] if self.effort else [])]


class CodexCliEngine(CliEngine):
    """OpenAI Codex CLI (`codex exec -`, prompt from stdin). Not installed here: flags from its docs."""

    name = "codex"
    default_command = "codex"
    default_args = ("exec", "--sandbox", "read-only", "--skip-git-repo-check", "--color", "never")
    drop_env = ("OPENAI_API_KEY", "CODEX_API_KEY")

    def model_args(self) -> list[str]:
        effort = ["-c", f"model_reasoning_effort={self.effort}"] if self.effort else []
        return [*super().model_args(), *effort]

    def trailing_args(self) -> list[str]:
        return ["-"]  # read the prompt from stdin


ENGINES: dict[str, type[CliEngine]] = {
    e.name: e for e in (ClaudeCodeEngine, GeminiCliEngine, CopilotCliEngine, CodexCliEngine)
}


def make_engines(settings: Settings) -> tuple[list[CliEngine], list[str]]:
    """Configured engines in preference order, plus notes for names no engine class implements."""
    engines: list[CliEngine] = []
    notes: list[str] = []
    for name in settings.cli_engines:
        cls = ENGINES.get(name)
        if cls is None:
            notes.append(f"unknown_cli_engine:{name}")
            continue
        engines.append(cls(settings.cli_engine_settings.get(name)))
    return engines, notes

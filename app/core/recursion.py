"""Recursion guard: a CLI engine run by verdict-agent never asks verdict-agent again (ADR-A32).

With LLM_PROVIDER=cli a verdict runs a coding-agent CLI (`claude`, `copilot` …). That CLI can load the user's
own configuration: hooks, skills, MCP servers. If one of them calls verdict-agent, each verdict would start
another verdict. The engine flags keep most of that configuration out; this marker covers the rest. The CLI
provider sets it in every engine process, child processes inherit it (hook commands, stdio MCP servers, shell
commands), and every entry point that would start a verdict or record feedback refuses when it is set.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

ENGINE_CALL_ENV = "VERDICT_ENGINE_CALL"
REFUSAL = (
    f"refused: called from inside a verdict-agent CLI engine ({ENGINE_CALL_ENV} is set); "
    "a verdict cannot ask for another verdict"
)


def inside_engine(environ: Mapping[str, str] | None = None) -> bool:
    """True when this process runs under a CLI engine that verdict-agent started."""
    env = os.environ if environ is None else environ
    return bool(env.get(ENGINE_CALL_ENV, "").strip())

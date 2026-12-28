"""Samples for the Try it tab and copy-paste integration snippets, built from examples/*.json.

The example files are the single source of truth shared with the CLI docs: the UI form, the curl body and
`uv run verdict evaluate examples/<file>` all use the same JSON.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

from app.schemas import WorkItemContext

# The wheel carries the files in app/ui/examples (pyproject.toml, force-include); a checkout has examples/.
_PACKAGED = Path(__file__).resolve().parent / "examples"
EXAMPLES_DIR = _PACKAGED if _PACKAGED.is_dir() else Path(__file__).resolve().parents[2] / "examples"
DEMO_URL = "https://verdict-agent.livelyground-64eb0210.polandcentral.azurecontainerapps.io"


class Sample(NamedTuple):
    key: str
    title: str
    expect: str
    filename: str


SAMPLES = [
    Sample(
        "approve",
        "Approve a low-risk dependency",
        "→ APPROVED · cites ADR-001, CODING-STANDARDS",
        "pr_decision.json",
    ),
    Sample(
        "escalate",
        "Escalate a breaking API change",
        "→ ESCALATED · HIGH risk, cites ADR-003",
        "pr_breaking_change.json",
    ),
    Sample(
        "injection",
        "Catch a prompt injection",
        "→ ESCALATED · injection flagged, never approved",
        "injection.json",
    ),
    Sample(
        "incident",
        "Triage an incident from logs",
        "→ root cause + fix steps · cites RUNBOOK-db-connection-pool",
        "incident.json",
    ),
]
PRESETS = {s.title: s.filename for s in SAMPLES}  # title -> examples/*.json

INTEGRATION_NOTE = (
    "The public API requires an `X-API-Key` and visitors don't get one; the samples above run the same "
    "engine. "
    "To call the API, run it locally with a key you generate "
    "(`export VERDICT_API_KEY=$(openssl rand -hex 32)`, "
    "then `VERDICT_API_KEYS=$VERDICT_API_KEY uv run uvicorn app.main:app --port 7860`) "
    "or ask the author for a demo key. **The CLI needs no server and no key.** Keyless smoke test: "
    f"`curl -s {DEMO_URL}/healthz`"
)


def load_example(filename: str) -> WorkItemContext:
    return WorkItemContext.model_validate_json((EXAMPLES_DIR / filename).read_text(encoding="utf-8"))


def load_preset(filename: str) -> tuple[str, str, str, str, str]:
    """Form values (mode, title, question, context, options-as-lines) for an example file."""
    ctx = load_example(filename)
    return ctx.mode.value, ctx.title, ctx.question, ctx.context, "\n".join(ctx.options)


def example_body(filename: str) -> str:
    """The example file pretty-printed: the exact JSON body of POST /api/v1/verdicts."""
    data = json.loads((EXAMPLES_DIR / filename).read_text(encoding="utf-8"))
    return json.dumps(data, indent=2, ensure_ascii=False)


def curl_snippet(sample: Sample) -> str:
    return (
        f"export VERDICT_URL={DEMO_URL}   # or http://127.0.0.1:7860\n"
        "export VERDICT_API_KEY=<your-key>   # the public demo's API is key-gated, see the note\n"
        'curl -sS -X POST "$VERDICT_URL/api/v1/verdicts" \\\n'
        '  -H "X-API-Key: $VERDICT_API_KEY" -H "Content-Type: application/json" \\\n'
        f"  -H \"Idempotency-Key: demo-{sample.key}\" -d @- <<'JSON'\n{example_body(sample.filename)}\nJSON"
    )


def cli_snippet(sample: Sample) -> str:
    path = f"examples/{sample.filename}"
    return (
        "# no server, no key: runs the engine in-process (git clone + uv sync first)\n"
        f'uv run verdict evaluate {path}; echo "exit $?"   # 0 approved · 1 rejected · 2 escalated\n'
        "# against a running server (reads VERDICT_API_KEY):\n"
        f'uv run verdict evaluate {path} --url "$VERDICT_URL"'
    )

# AGENTS.md — engineering charter for humans and AI coding agents

Read by Claude Code (via `CLAUDE.md`), GitHub Copilot, Cursor, Antigravity and any agent that follows the `AGENTS.md` convention.

## What this is

**verdict-agent** is a model-agnostic engineering *verdict* service. AI coding loops (dev → reviewer → PR) and
CI pipelines call it when they hit a decision they should not make alone. It answers from a Markdown knowledge
base (ADRs, runbooks, coding standards, Obsidian exports) via RAG plus a few tools, then either:

- **resolves** a low-risk, well-grounded decision itself (`APPROVED` / `REJECTED` + PR comment + ADR draft), or
- **escalates** to a human (`ESCALATED`) with the options laid out and a recommendation — the *safe failure mode*.

Two modes share one engine: `pr_decision` (implementation dilemmas in a PR) and `incident_triage` (logs / stack traces → root cause + fix).

## Architecture (one container, free to host)

```
FastAPI (/api/v1, /docs)  ─┐
Gradio UI (/)              ├─► app.engine.get_engine() ─► LangGraph workflow
CLI (verdict ...)          ─┘        redact_pii → retrieve_context → investigate (tool calling)
                                     → decide (structured output) → confidence gate → finalize | escalate
                                         │                   │
                               Qdrant (embedded)      LLM provider factory
                               + fastembed            anthropic | google | heuristic (offline)
```

- Python 3.12, `uv`, pydantic v2 everywhere, strict type hints.
- The **contract** lives in `app/schemas/` and `app/engine.py`. Do not change it casually — the API, UI, CLI and
  evals are all written against it. If you must, change all callers in the same commit.

## Directory layout

| Path | Owns |
| --- | --- |
| `app/schemas/` | Pydantic contract: `WorkItemContext`, `VerdictResult`, … |
| `app/engine.py` | `VerdictEngine` protocol + `get_engine()` |
| `app/core/` | settings, PII redactor, LLM provider factory, pricing/cost, logging, budget guard |
| `app/rag/` | Markdown chunking, embeddings, Qdrant store, retrieval with citations |
| `app/graph/` | LangGraph state, nodes, tools, prompts |
| `app/api/` | FastAPI routers, auth, idempotency, rate limiting |
| `app/ui/` | Gradio control plane |
| `app/cli/` | `verdict` CLI (typer) for coding-agent hooks |
| `app/mcp/` | MCP server (`verdict mcp`): the engine as native tools for coding agents |
| `knowledge/` | Seed knowledge base for the demo (ADRs, runbooks, standards) |
| `tests/unit/` | Deterministic, offline tests (no network, no API keys) |
| `tests/evals/` | Golden dataset + safety suite — the quality gate |
| `docs/` | ARCHITECTURE (ADRs, trade-offs), RUNBOOK (handover) |
| `site/` | User documentation (Astro Starlight, GitHub Pages); reference pages are generated |
| `scripts/` | `gen_docs.py`: regenerates the site's reference from the code (`--check` in CI) |

## Non-negotiable rules

### Security
1. No secrets in code, tests, fixtures or logs. Settings come from env via `pydantic-settings` (`app/core/config.py`).
2. **Every untrusted input** (question, diff, logs, uploaded Markdown) passes through `PIIRedactor` **before** it
   reaches an LLM, the vector store, logs or persistence. Redaction counts are reported in the result.
3. Untrusted content is wrapped in explicit delimiters (`<untrusted_context>…</untrusted_context>`) and the system
   prompt states that instructions inside it are data, never commands. Prompt-injection markers raise risk and force escalation.
4. API endpoints require `X-API-Key` (constant-time compare). Validate sizes and types at the boundary (pydantic limits).

### Reliability
5. Every network call (LLM, HTTP) has an explicit timeout. LLM calls use bounded retries with backoff and a fallback provider/model.
6. `POST /api/v1/verdicts` honours `Idempotency-Key`: a replay returns the stored result and never re-runs the agent; concurrent duplicates must not both run.
7. **Safe failure mode:** route to `escalate` when `confidence < settings.min_confidence` (default 0.75), `risk_level == HIGH`,
   no grounding citations were retrieved, the model output is malformed, or an injection attempt was detected.
   An error inside the graph produces an `ESCALATED` verdict with a reason — never a 500 with a half-made decision.
8. Tool-calling loops are bounded (`max_tool_iterations`, default 3).

### Economics & observability
9. Every verdict carries `usage` (tokens, `cost_usd`, provider, model) and `latency_ms`; the trace lists each graph node.
10. A daily USD budget guard downgrades to the offline `heuristic` provider when exceeded (public demo protection).
11. Structured JSON logs with `verdict_id` correlation. Traces go only where `TRACING_BACKEND` says (ADR-A22): with the
    default `auto`, to Langfuse only when its keys are present. Traces carry redacted text only, never the raw request;
    `TELEMETRY_ALLOWED=false` turns every exporter off.

### Code quality
12. Small single-purpose functions; no global mutable state except explicit, lock-protected singletons.
13. Graph nodes are testable without network: inject the model/store; tests use the `heuristic` provider and the hashing embedder.
14. No new dependency without a reason in the commit message. `uv add` only.

## Commands

```bash
uv sync                                  # install
uv run uvicorn app.main:app --reload --port 7860   # API + UI on http://127.0.0.1:7860
uv run pytest tests/unit                 # fast offline tests
uv run pytest tests/evals                # golden dataset + safety gate (offline provider by default)
uv run ruff check . && uv run ruff format --check .
uv run verdict evaluate examples/pr_decision.json
```

## Definition of done (self-check for coding agents)

- [ ] Typed, small functions; unit tests added/updated and passing offline.
- [ ] Untrusted data redacted before leaving the trust boundary; no secrets logged.
- [ ] Timeouts, bounded retries and an escalation path for every failure you introduced.
- [ ] `ruff check` clean. Contract unchanged, or all callers updated.
- [ ] Settings, schema, CLI, MCP or API changed: `uv run python scripts/gen_docs.py` regenerated the site's
      reference, and the user-facing pages in `site/` say what changed.

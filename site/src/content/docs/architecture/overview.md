---
title: Architecture overview
description: One container, three front doors, one engine; the verdict graph and the deployment pipeline.
---

All callers depend on one contract: the request and verdict schemas (`app/schemas`) and the engine
protocol (`app/engine.py`). The API, the UI, the CLI and the MCP server are thin adapters over it.

```mermaid
flowchart LR
    subgraph Callers
        A[Coding agent<br/>Claude Code, Copilot, Cursor...]
        CI[CI pipeline]
        H[Human reviewer]
    end
    subgraph Container["One container, port 7860"]
        API[FastAPI /api/v1<br/>API keys, Idempotency-Key, rate limit]
        UI[Gradio UI /]
        CLI[verdict CLI and MCP server]
        ENG[Verdict engine<br/>LangGraph workflow]
        Q[(Qdrant embedded<br/>+ fastembed)]
        DB[(SQLite<br/>verdicts, keys, feedback)]
        BUD[Budget guard]
    end
    LLM[Model providers<br/>Anthropic, Gemini, CLI agents, heuristic]
    TR[Tracing backend<br/>optional]
    A -- MCP or shell --> CLI
    A -- REST --> API
    CI -- REST or CLI --> API
    H --> UI
    API --> ENG
    UI --> ENG
    CLI -- "in-process or --url" --> ENG
    ENG --> Q
    ENG --> DB
    ENG --> LLM
    ENG --> BUD
    ENG -. if configured .-> TR
```

## The engine

A [LangGraph](https://langchain-ai.github.io/langgraph/) workflow with fixed steps: redact, detect
injection, retrieve, investigate with bounded tool calls, decide with structured output, then a confidence
gate that either finalizes or escalates. See [Verdicts and escalation](/verdict-agent/concepts/verdicts/)
for the steps and the gate.

- **Retrieval:** embedded Qdrant with fastembed (multilingual, INT8), hybrid by default: dense vectors plus
  a lexical match on words and code identifiers. No managed vector database is needed; `QDRANT_URL` points
  at Qdrant Cloud for persistence.
- **Models:** a provider factory with retries, a fallback model and a fallback provider. A malformed reply
  is asked for once more, and a CLI engine that fails or has a spent plan hands over to the next allowed
  one. The offline heuristic is the last resort and only escalates by default.
- **Storage:** SQLite for verdicts, idempotency keys and feedback; a file ledger for the daily budget.
- **Everything has a bound:** timeouts on every call, deadlines per stage, a bounded tool loop, size limits
  on every field.

## Deployment pipeline

```mermaid
flowchart LR
    DEV[git push / PR] --> GH[CI<br/>ruff, unit tests,<br/>offline eval gate]
    GH -- success on main --> DEP[deploy workflow]
    DEP --> GHCR[GHCR image<br/>sha tag]
    DEP --> LIVE[live evals<br/>real model, EN + PL]
    LIVE -- gates green --> APPR[human approval<br/>production environment]
    APPR -- OIDC, blue/green --> ACA[Azure Container Apps<br/>scale 0..1]
    GHCR --> ACA
    SCHED[weekly] --> LIVE
```

See [Deploy](/verdict-agent/guides/deploy/) and [Quality gate](/verdict-agent/architecture/quality-gate/).

## Where the decisions are recorded

Every significant choice, with its context, alternatives and trade-offs, is an ADR in
[`docs/ARCHITECTURE.md`](https://github.com/discmitter/verdict-agent/blob/main/docs/ARCHITECTURE.md). The
[decision index](/verdict-agent/architecture/decisions/) lists them all.

## Roadmap

What would come next for a production rollout at scale:

1. Postgres with pgvector in place of embedded Qdrant and the file stores, one backed-up store for
   everything.
2. Shared rate limiting and idempotency (Redis, Postgres) for several replicas.
3. OIDC / SSO for the UI and for resolving escalations, and per-caller keys with scopes (read vs. write).
4. A hosted MCP endpoint (streamable HTTP on the API), so agents connect to a URL without installing
   anything.
5. A GitHub App that comments verdicts, applies labels and reads diffs directly.
6. Prompt caching and a model cascade, validated by the live evals.
7. A larger golden set built from resolved escalations.

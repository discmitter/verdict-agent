# verdict-agent

**Engineering verdicts for AI coding agents.** A model-agnostic service that AI coding loops (Claude Code, GitHub
Copilot, Antigravity, Cursor, custom scripts) and CI pipelines call when they hit a decision they should not make
alone: *"Can I add this dependency?"*, *"Is renaming this API field OK?"*, *"Why is checkout-service timing out?"*

It answers from **your** Markdown knowledge base (ADRs, runbooks, coding standards, Obsidian exports), resolves
low-risk, well-grounded decisions on its own, and **escalates everything risky to a human**, with the options laid
out, a recommendation and citations.

**Documentation:** [discmitter.github.io/verdict-agent](https://discmitter.github.io/verdict-agent/) · **Live demo:** [verdict-agent.livelyground-64eb0210.polandcentral.azurecontainerapps.io](https://verdict-agent.livelyground-64eb0210.polandcentral.azurecontainerapps.io) (UI) · [`/docs`](https://verdict-agent.livelyground-64eb0210.polandcentral.azurecontainerapps.io/docs) (OpenAPI)  
_Runs on Azure Container Apps' free grant with scale to zero: the first request after idle takes ~30 s. The public demo uses the offline heuristic model unless an LLM key is configured._

## Why

Agentic dev → reviewer loops are fast until they produce *decisions*: dozens of small "author, please choose"
questions per PR. Most are answerable from what the team already wrote down; a few genuinely need a human.
verdict-agent removes the first kind and sharpens the second, so the human only sees decisions that matter, each
with the evidence attached.

## What it does

```mermaid
flowchart LR
  A[Coding agent / CI / UI] -->|WorkItemContext| R[Redact PII]
  R --> I[Detect prompt injection]
  I --> K[Retrieve from knowledge base]
  K --> T[Investigate: tool calls]
  T --> D[Decide: structured output]
  D --> G{Confidence gate}
  G -->|grounded, low risk, confident| F[APPROVED / REJECTED + PR comment + ADR draft]
  G -->|HIGH risk, low confidence, no grounding, injection, error| E[ESCALATED to human inbox]
  E -->|human ruling| ADR[New ADR fed back into the knowledge base]
```

- **Two modes, one engine:** `pr_decision` (implementation dilemmas) and `incident_triage` (logs → root cause + runbook steps).
- **Grounded:** every verdict cites the knowledge-base sections it relied on; no grounding ⇒ no autonomous decision. Retrieval is hybrid (meaning plus exact words and code identifiers, `RETRIEVAL_MODE`), and each citation says which part of the request found it (`matched_by`): an approval or rejection needs a rule the *question* matched, not one only the diff led to ([Retrieval](https://discmitter.github.io/verdict-agent/concepts/retrieval/)).
- **Safe failure mode:** high risk, low confidence, malformed model output, injection attempts and internal errors all end in `ESCALATED`, never in a guess. Before that, a malformed reply is asked for once more and a failed or spent CLI engine hands the question to the next allowed one, so one failing model does not escalate while another allowed one can answer.
- **Decides, and says how sure:** instead of escalating on every doubt, a verdict carries signals the caller can act on: `basis` (a rule applies `direct`ly or by `analogy`), `warnings` (e.g. an unknown scope it ignored), `excluded_sources` (what `exclude_sources` kept out), `usage.limit_reached` (which engine's plan is spent and when it resets) and, for a rejection, `rejected_option_index` next to the option to pursue instead ([Verdicts](https://discmitter.github.io/verdict-agent/concepts/verdicts/)).
- **Learning loop:** human rulings on escalations become ADRs in the knowledge base, so the same question is not escalated twice. The ADR format is a template you can replace (`ADR_TEMPLATE_PATH`), and `ADR_WRITEBACK=false` keeps rulings out of the knowledge base for projects with their own decision register.
- **Agreement metrics:** `POST /api/v1/verdicts/{id}/feedback` records whether the human agreed with a verdict of any decision (shadow mode included) without touching the knowledge base; `GET /api/v1/verdicts/stats` gives the agreement rate per decision, risk level and `basis`, filtered by agent, scope, `basis` and time.
- **Knowledge scopes (optional):** one service for the whole company, with the knowledge base split by folder per team, domain or project (`payments/`, `payments/checkout/`). A request with `"scopes": ["payments"]` answers from that folder, its sub-folders and the shared documents above it. Without `scopes` it searches everything. An unknown scope is dropped with a warning, and a request whose scopes are all unknown escalates instead of answering from someone else's rules.
- **Rules vs. background:** documents are `rule` (ADRs, standards, decision registers) or `context` (PR descriptions, reviews, tasks), set in front matter or per folder. Only rules are cited and ground a verdict. Background from `context_scopes` reaches the model in a separate, labelled block, so an answer found only in a PR description escalates.
- **Incremental knowledge base:** restarts and `verdict reindex --prune` (or `POST /api/v1/knowledge/reindex`) embed only new or changed documents and drop the ones whose file is gone, so a pipeline can rebuild the knowledge base after every merge.
- **Provider-agnostic:** Anthropic Claude, Google Gemini, coding-agent CLIs on your subscription (Claude Code, Antigravity CLI, Gemini CLI, GitHub Copilot CLI, Codex CLI), or an offline deterministic heuristic model, with retry → fallback model → fallback provider. `GET /api/v1/config` tells a client the server's engines, limits and timeouts, and an `allowed_engines` list naming none of the server's engines is rejected with `422` instead of escalating.

## Engineering, not a prompt wrapper

| Concern | Implementation |
| --- | --- |
| Security | PII/secret redaction before any LLM, vector store or log · untrusted input fenced as data · injection ⇒ escalate · constant-time API-key auth · upload validation |
| Reliability | timeouts on every call · bounded retries + fallback chain · one retry for a malformed reply · CLI engine handover · `Idempotency-Key` (replays never re-run the agent, also after a restart; stored in SQLite) · bounded tool loop · rate limiting |
| Quality gate | 18-case golden dataset (+12 asked in Polish) ([tests/evals](tests/evals)). A deploy requires safety escalation recall 100 %, no false approval, accuracy and grounding ≥ 85 %, offline on every PR and live before every deploy. Measured live on Gemini (`gemini-flash-lite-latest`, the demo's model), 15 runs × 30 cases, 2026-12-21 to 2026-12-28: 1 false approval in 450 verdicts (a Polish breaking-change case, addressed in [#76](https://github.com/discmitter/verdict-agent/pull/76)); 1 run failed on a rate-limit fallback |
| Observability | per-node trace, latency and **cost per verdict** in every response · **Stats** tab in the UI (decisions, escalation rate, p50/p95 latency, cost, models, agreement with humans, recent verdicts) · structured JSON logs · tracing to Langfuse, Phoenix, MLflow or any OTLP collector, self-hosted via `docker compose --profile` ([observability guide](https://discmitter.github.io/verdict-agent/guides/observability/)) |
| Economics | daily USD budget guard that degrades to the $0 offline model · cheap fallback model · free hosting |
| Handover | [Documentation](https://discmitter.github.io/verdict-agent/) (guides, configuration and API reference) · [ARCHITECTURE](docs/ARCHITECTURE.md) (decisions + trade-offs) · [RUNBOOK](docs/RUNBOOK.md) (SLOs, alerts, rollback) |

**Stack:** Python 3.12 · FastAPI · LangGraph · LangChain (Anthropic, Google) · Qdrant (embedded or Cloud) · fastembed · Gradio · structlog · Langfuse · OpenTelemetry · pytest · GitHub Actions (OIDC) · Docker · GHCR · Azure Container Apps.

## Quickstart

```bash
uv sync
uv run uvicorn app.main:app --port 7860           # UI on http://127.0.0.1:7860, API docs on /docs
uv run verdict evaluate examples/pr_decision.json # runs the engine locally, no server needed
uv run pytest tests/unit && uv run pytest tests/evals
```

Use `http://127.0.0.1:7860`, not `localhost`: the server listens on IPv4 only, and on Windows `localhost`
resolves to `::1` first, so every connection waits about 2 s before it falls back to IPv4.

Works keyless out of the box: the offline heuristic provider runs the whole pipeline but may only escalate.
It matches phrases and does not understand code, so it is for CI and a first look, not for decisions
([why](https://discmitter.github.io/verdict-agent/concepts/providers/#the-offline-heuristic-is-not-a-decision-model);
`HEURISTIC_MAY_RESOLVE=true` lets it approve and reject, for evals and keyless demos only). For real verdicts copy `.env.example` to `.env`
and set `LLM_PROVIDER=anthropic` + `ANTHROPIC_API_KEY` (or `LLM_PROVIDER=google` + `GOOGLE_API_KEY` for the free tier).
No API key but a Claude, Copilot, Gemini or ChatGPT subscription? `LLM_PROVIDER=cli` runs the decision through your
logged-in coding-agent CLI (`CLI_ENGINES=claude`), billed to the plan instead of per token
([ADR-A14](docs/ARCHITECTURE.md#adr-a14-cli-agents-on-a-subscription-as-providers)).
The knowledge base and questions can be in any of ~50 languages: the default embedding model is multilingual
(`EMBEDDING_MODEL`, see [ADR-A11](docs/ARCHITECTURE.md#adr-a11-multilingual-embeddings-int8-one-collection-per-model)).
On your own knowledge base, `verdict calibrate --probes probes.json` measures retrieval and suggests a score
threshold ([guide](https://discmitter.github.io/verdict-agent/guides/calibrate-retrieval/)).

## Plug it into a coding loop

The client side (the `verdict` CLI, the MCP server and the PR-gate hook) is the
[`verdict-agent` package on PyPI](https://pypi.org/project/verdict-agent/); the server runs from the container
image. `uvx` in the snippets below downloads the package on first use, or install it once:
<!-- x-release-please-start-version -->
`uv tool install verdict-agent==0.3.1`, or
`pipx install verdict-agent==0.3.1`.
<!-- x-release-please-end -->

**MCP** (Claude Code, Codex, Gemini CLI, Cursor, Antigravity and other MCP clients): the agent gets
`request_verdict`, `search_knowledge`, `list_scopes` and `record_feedback` as native tools. Setup for each client:
[Coding agents](https://discmitter.github.io/verdict-agent/guides/coding-agents/).

<!-- x-release-please-start-version -->
```bash
# a verdict-agent server; the key comes from your environment, never from a file in the repo
claude mcp add verdict-agent -e VERDICT_API_KEY="$VERDICT_API_KEY" \
  -- uvx --from verdict-agent==0.3.1 verdict mcp --url "$VERDICT_URL"
# or fully local: the engine runs inside the MCP server on the repo's own docs
claude mcp add verdict-agent -e KNOWLEDGE_DIR=docs/adr -e DATA_DIR=:memory: -e QDRANT_PATH=:memory: \
  -- uvx --from verdict-agent==0.3.1 verdict mcp
```
<!-- x-release-please-end -->

**Agent Skill** ([`skills/verdict-agent`](skills/verdict-agent/SKILL.md)): teaches the agent *when* to ask
(dependencies, API and schema changes, security, retries, incidents), how to write the question and what to do
with each answer. It uses the MCP tool when present and the CLI otherwise.

```bash
npx skills add discmitter/verdict-agent     # or copy skills/verdict-agent into .claude/skills/
```

**Plugins** (Claude Code and GitHub Copilot CLI): the repository is a plugin marketplace. `verdict-agent`
installs the skill and the MCP server; the opt-in `verdict-agent-gate` adds a hook that asks for a verdict on
the branch before every `gh pr create` (`verdict hook`: REJECTED blocks the command, ESCALATED asks you).

```bash
/plugin marketplace add discmitter/verdict-agent          # Claude Code
/plugin install verdict-agent@verdict-agent
copilot plugin marketplace add discmitter/verdict-agent   # GitHub Copilot CLI
copilot plugin install verdict-agent@verdict-agent
```

**CLI** (any agent with a terminal, CI scripts):

```bash
verdict evaluate question.json --url "$VERDICT_URL"   # exit 0 approved · 1 rejected · 2 escalated · 3 error
```

```bash
curl -X POST "$VERDICT_URL/api/v1/verdicts" \
  -H "X-API-Key: $VERDICT_API_KEY" -H "Idempotency-Key: pr-42-q3" -H "Content-Type: application/json" \
  -d '{"mode":"pr_decision","title":"Retry strategy","question":"Use tenacity instead of a hand-rolled retry loop?",
       "options":["Use tenacity","Keep custom loop"],"source":{"agent":"claude-code","pr":"42"}}'
```

Recommended rollout: **shadow mode first** (post the verdict as a PR comment only), measure agreement with human
decisions, then let it auto-resolve LOW/MEDIUM risk. Details in the [CI guide](https://discmitter.github.io/verdict-agent/guides/ci/).

## Built with AI coding agents — and edited

This repository was built by directing several AI coding agents in parallel against a written contract
([AGENTS.md](AGENTS.md), [app/schemas](app/schemas), [app/engine.py](app/engine.py)), then reviewed as their
technical editor. The `fix:` commits in the history each name the specific LLM failure mode they correct;
the summary is in [docs/TECHNICAL-EDITING.md](docs/TECHNICAL-EDITING.md).

## License

MIT

# Integrating verdict-agent into a coding-agent loop or CI

Any loop that can run a shell command or make an HTTP request can use verdict-agent. The pattern is always the
same:

```
agent hits an open question ──► verdict evaluate ──► 0 APPROVED  → continue with chosen_option
                                                  ├► 1 REJECTED  → change approach (reasoning says why)
                                                  ├► 2 ESCALATED → stop, label PR `needs-human`, post the comment
                                                  └► 3 error     → treat as "do not proceed" (fail closed)
```

## Input: `WorkItemContext`

```json
{
  "mode": "pr_decision",
  "title": "Retry logic for the webhook client",
  "question": "Add tenacity for retries instead of a hand-rolled loop?",
  "context": "<diff, logs or stack trace: untrusted, PII is redacted server-side>",
  "options": ["Add tenacity", "Keep the hand-rolled loop"],
  "source": {"agent": "claude-code", "repo": "org/repo", "pr": "412"},
  "scopes": ["payments"],
  "exclude_sources": ["prs/pr-412-*"],
  "context_scopes": ["payments/prs"],
  "allow_fallback": true,
  "allowed_engines": ["claude"],
  "language": "pl"
}
```

`mode` is `pr_decision` or `incident_triage` (for incidents, put logs or stack traces in `context`).
`scopes` is optional (see [Knowledge scopes](#knowledge-scopes)); leave it out to search the whole knowledge base.
`exclude_sources` is optional too: up to 20 document paths or glob patterns (relative to the knowledge base,
case-insensitive, `*` also crosses folders) that must never be cited. Use it when the knowledge base holds the
very PR, issue or task export the question comes from. Otherwise that document is the closest match to the
question and "grounds" the verdict in the question itself. Its text belongs in `context`.
`context_scopes` (optional) names the folders to take background from: PR descriptions, reviews, tasks.
See [Knowledge layers](#knowledge-layers).
`allow_fallback` (default `true`): with `false`, a failing model or a spent daily budget ends in `ESCALATED` with
the cause in `escalation_reason`, instead of an answer from a fallback model. Either way, a verdict made by the
offline heuristic is never `APPROVED`/`REJECTED` unless the operator set `HEURISTIC_MAY_RESOLVE=true`, and
`usage.provider` / `usage.fallback_reason` show which model answered.
`allowed_engines` (optional) only matters when the server runs on coding-agent CLIs (`LLM_PROVIDER=cli`):
see [Model providers and shared plan limits](#model-providers-and-shared-plan-limits).
`language` (optional) is a BCP 47 tag such as `pl`, `de` or `pt-BR`: the model writes `reasoning`,
`recommended_actions`, `pr_comment_markdown` and `adr_markdown` in that language. `decision`, `risk_level`,
the JSON keys, cited file names and `chosen_option` (verbatim from your options) stay as they are, so parsing
does not change. Only this field sets the language; text in the question or context cannot. The offline
heuristic and verdict-agent's own fixed text (escalation reasons, the fallback ADR template) stay English.
The CLI takes `--language pl`, the MCP tool `request_verdict` a `language` argument. An instance whose
callers all want one language sets `DEFAULT_RESPONSE_LANGUAGE=pl` (validated the same way) instead; a
request's own `language` still wins. The verdict's `language` field says which one applied.
See `examples/` for ready-made files.

Diffs in `context` (and in any other field) are recognised as diffs: code inside hunks is not read as an
instruction, so identifiers like `revealed` or `system_prompt` no longer raise `injection_detected`. A diff
that touches agent instructions or tooling (`AGENTS.md`, `CLAUDE.md`, `.claude/`, prompt files, `skills/`,
MCP configs, ...) is always `ESCALATED` with `risk_level=HIGH` and `escalation_reason` starting with
"changes agent instructions or tooling". Send diffs in unified format (`git diff`) so file headers are kept.

## Knowledge scopes

One deployment can serve many teams. The knowledge base is split by folder, and each folder is a scope:

```
knowledge/
  ADR-001-tech-stack.md          company-wide: every request sees it
  CODING-STANDARDS.md
  payments/                      scope "payments"
    RUNBOOK-payment-gateway-502.md
    checkout/                    scope "payments/checkout"
      ADR-007-cart-locking.md
  mobile/                        scope "mobile"
```

- A request with `"scopes": ["payments/checkout"]` sees `payments/checkout/` and below, every folder above it
  (`payments/`) and the company-wide root. It never sees `mobile/`. Team rules sit on top of shared standards.
- Several scopes are allowed (`["payments", "platform"]`, up to 10): the union of what each one sees.
- No `scopes` (the default) means the whole knowledge base, exactly as before.
- Names are folder paths, case-insensitive. A scope with no documents escalates the verdict
  (`unknown knowledge scope(s): …`), so a typo never answers from the wrong team's rules.
- When a scoped escalation is resolved, the human ruling is written to that scope (`decisions/<scope>/`).
- Indexing into a scope: `verdict ingest ./payments-docs --scope payments` (sub-folders become sub-scopes), or
  `POST /api/v1/knowledge` with a `scope` form field. `GET /api/v1/knowledge` lists every document's `scope`,
  `GET /api/v1/knowledge/scopes` lists the scopes with their document counts (see below), and
  `GET /api/v1/knowledge/search?q=...&scope=payments` shows what a scope would retrieve.
- Scopes are about relevance, not access control: any API key can query any scope.

`GET /api/v1/knowledge/scopes` (and the MCP tool `list_scopes`, which returns the same list) gives one entry
per scope, the company-wide root `""` first. Each document counts in its own scope and in every scope above
it, so `""` holds the total. `rules` and `context` split `documents` by [layer](#knowledge-layers):

```json
[
  {"scope": "", "documents": 4, "rules": 3, "context": 1},
  {"scope": "payments", "documents": 3, "rules": 2, "context": 1},
  {"scope": "payments/checkout", "documents": 1, "rules": 1, "context": 0},
  {"scope": "payments/prs", "documents": 1, "rules": 0, "context": 1}
]
```

A scope with `rules: 0` holds only background: name it in `context_scopes`, not in `scopes`.

### Folder and file names

Knowledge-base folders and files do not need ASCII slugs: `zespół/_wspólne/Decyzje-ąę.md` works as it is.

- A scope segment and an uploaded file name start with a Unicode letter, a digit or `_`, then may also contain
  `.`, `-`, spaces and combining marks. Segments are at most 64 characters, scopes 200, file names 154.
- Rejected: `/` and `\` inside a name (a scope uses `/` only between segments), `..`, a leading `.` or `-`,
  control and invisible format characters (NUL, zero-width space, right-to-left override) and look-alike
  slashes such as `∕` or `／`. `POST /api/v1/knowledge` takes bare `*.md` file names only, no paths.
- Names are NFC-normalised before they are validated or stored, so a decomposed `ą` (macOS file systems, some
  clients) and the composed `ą` give the same scope and the same document path.
- Scopes are lower-cased with Unicode rules (`Zespół` → `zespół`); document paths keep their case.
  `exclude_sources` patterns are matched the same way.

### Knowledge layers

Every document is a **rule** (ADRs, standards, a decision register, human rulings) or **context** (PR
descriptions, open questions, model reviews, backlog tasks, bot comments). Only rules can ground a verdict.

- Mark a document in its front matter, or set a default per folder with
  `KNOWLEDGE_CONTEXT_SCOPES=payments/prs,payments/reviews`. Unmarked documents elsewhere are rules.

  ```markdown
  ---
  authority: context
  ---
  # PR 412: retry the webhook client
  ```

- `scopes` says where to look for rules. `context_scopes` says where to take background from. Without
  `context_scopes` no background is used, even if the folders hold context documents.
- Background reaches the model in a separate block, marked as not rules, and comes back in `context_used`.
  It never appears in `citations`, and it never satisfies the grounding gate: an answer found only in
  background is ESCALATED (`no rule document above the score threshold; only additional context matched`).
- `exclude_sources` applies to both layers.
- One document holds at most `MAX_CITATIONS_PER_SOURCE` citations (default 2), in each layer: a long
  document with many headings cannot crowd out the other documents that match (ARCHITECTURE ADR-A20).
- `GET /api/v1/knowledge` and the search endpoint report each document's or hit's `authority`;
  `GET /api/v1/knowledge/scopes` counts `rules` and `context` per scope.

## Output: `VerdictResult` (key fields)

| Field | Use |
| --- | --- |
| `decision` | `APPROVED` / `REJECTED` / `ESCALATED` |
| `chosen_option`, `recommended_actions` | What to do next; `chosen_option` is the option's exact text when one of `options` was chosen |
| `language` | The language the answer was asked in (the request's `language`, else `DEFAULT_RESPONSE_LANGUAGE`); `null` when neither is set |
| `chosen_option_index` | 0-based index into the request's `options` of the chosen option (the recommended one when `ESCALATED`); `null` when no options were given or none fits. Match on this, not on the text |
| `confidence`, `risk_level`, `escalation_reason` | Why it was (not) auto-resolved |
| `citations[]` | Which rules (ADR, standard, runbook sections) grounded the answer |
| `context_used[]` | Background from `context_scopes` shown to the model; never a basis |
| `pr_comment_markdown` | Ready to post as a PR comment |
| `adr_markdown` | Draft ADR for the decision (commit it to keep the knowledge base growing); after `resolve`, the human ruling's ADR |
| `adr_source`, `adr_path` | After `resolve`: the knowledge-base source id the ruling was indexed under, and the file it was written to (`null` when not written) |
| `options` | The request's options (PII-redacted), in request order: what `chosen_option_index` in feedback points at |
| `feedback` | The latest human feedback (`agree` / `override`), or `null` |
| `injection_detected`, `redactions` | Security signals |
| `context_truncated_at` | Set when `context` was longer than `PROMPT_CONTEXT_CHARS`: the model saw only that many leading characters (see [Limits](#limits)) |
| `usage.cost_usd`, `latency_ms`, `id` | Economics and correlation: `cost_usd` is metered API spend in USD |
| `usage.billing`, `usage.engine` | `api` (per-token), `subscription` (a CLI on a plan; `cost_usd` is 0, the plan pays) or `none` (offline model); the CLI engine that answered |

## Limits

What a request may carry and how much of it reaches the model. The server's operator sets the limits
(environment variables); a caller only sees them through the response.

| Setting | Default | Bounds | What it limits |
| --- | --- | --- | --- |
| (schema) | 60,000 | fixed | `context` characters a request may carry; more is a 422 |
| `PROMPT_CONTEXT_CHARS` | 20,000 | 1,000-60,000 | Leading characters of the (redacted) `context` in the prompt |
| `RETRIEVAL_K` | 4 | 1-20 | Rule passages per retrieval query and per `search_knowledge_base` call |
| `RETRIEVAL_QUERY_CHARS` | 1,500 | 100-20,000 | Leading characters of `context` used as one retrieval query |
| `SNIPPET_CHARS` | 600 | 100-8,000 | Text per citation when one chunk is shown |
| `SECTION_CHARS` | 2,000 | 0-20,000 | A rule document this short is cited whole (once); in a longer document, the matched section if it fits. 0 = off |

A longer `context` is never cut silently. The verdict carries `context_truncated_at` (the number of
characters the model saw), the `redact_input` trace step says `first N of M chars`, the prompt tells the
model it sees a prefix, and the PR comment ends with a note for its human reader. Put the most relevant
part of a long diff or log first, or split the question.

`SECTION_CHARS` matters most for short rule files: a rule, its rationale and "how to apply" usually
exceed one 600-character chunk, and the cut-off part is often what decides the case. Background from
`context_scopes` always gets one chunk per passage.

## Model providers and shared plan limits

The operator picks the model with `LLM_PROVIDER`; callers do not need to know which one it is, but the
result says (`usage.provider`, `usage.model`, `usage.billing`, `usage.engine`).

| `LLM_PROVIDER` | Billing | Notes |
| --- | --- | --- |
| `anthropic` | `api` | Sonnet, Haiku as fallback model; counts against `DAILY_BUDGET_USD` |
| `google` | `api` | Gemini (free tier available) |
| `cli` | `subscription` | A coding-agent CLI on the user's plan: `claude`, `gemini`, `copilot`, `codex` ([ADR-A14](ARCHITECTURE.md#adr-a14-cli-agents-on-a-subscription-as-providers)) |
| `heuristic` | `none` | Offline and deterministic; may only escalate unless `HEURISTIC_MAY_RESOLVE=true` |

With `LLM_PROVIDER=cli`, `CLI_ENGINES=claude,gemini` lists the engines in order of preference; the first one
installed (and allowed by the request) answers. The CLI must be logged in for the user the server runs as.
Each run is bounded by `CLI_TIMEOUT_S` (default 180 s), the decide stage by `CLI_DEADLINE_S` (default 360 s).
**Keep your client timeout above it** (`--max-time` in curl; the `verdict` CLI and the remote MCP server wait
400 s by default, see [Client timeouts](#client-timeouts)), or lower `CLI_DEADLINE_S`. A client that gives up
early can replay with its `Idempotency-Key`.

**Shared plan limits.** An agent runner and a verdict-agent on `LLM_PROVIDER=cli` usually draw on the same
subscription windows (the 5-hour and weekly limits of a Claude plan, Copilot's session and weekly limits).
The caller knows which windows it still needs; verdict-agent does not. The contract:

- **Caller → verdict-agent:** send `allowed_engines` with the engines this verdict may use, for example the
  ones whose window still has room, or not the one your own agents need for the next hour. Empty or absent:
  any configured engine. API providers ignore the field (the `select_model` trace step says so).
- **verdict-agent → caller:** `usage.engine` says which engine (and so which window) a verdict used. When no
  allowed engine is configured or installed, or the engine reports an exhausted plan, the verdict is
  `ESCALATED` and `escalation_reason` says why:
  - `cli/<engine>: the subscription's usage limit is reached (resets at 2026-01-01T00:00Z)`: the window is
    spent (the reset part appears when the CLI gives one). Stop sending that engine until then.
  - `none of the allowed engines (<names>) is configured (CLI_ENGINES: <names>)` or
    `no allowed CLI engine is available: <engine> not installed`: a configuration problem.
- **Never a silent fallback:** in these cases verdict-agent does not hand the question to the offline
  heuristic, whatever `allow_fallback` says. `allow_fallback` still decides what happens when the CLI times
  out or crashes: with `true` the heuristic answers (and only escalates by default), with `false` the verdict
  escalates (`cli/claude: timed out after 180s; the process was killed; the request disallows fallback`).
- A CLI reply that is not one valid JSON verdict is retried once, then escalated
  (`malformed model output: …`).

`redactions` counts what was replaced before the input left the trust boundary, e.g.
`{"credit_card": 1, "ipv4": 2}`. Redaction keeps diffs readable: millisecond timestamps, long ids and version
numbers (`10.0.26300.1`, `requests==2.31.0.1`, `AssemblyVersion("1.0.0.0")`) are left alone, while card
numbers (in card groups, after a card keyword, or 15/16 digits with a card-network prefix) and IP addresses in
logs are still replaced.

## REST

```bash
curl -sS -X POST "$VERDICT_URL/api/v1/verdicts" \
  -H "X-API-Key: $VERDICT_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: pr-412-retry-question-v1" \
  --connect-timeout 10 --max-time 400 \
  --data @question.json
```

- **Idempotency-Key:** derive it from something stable (PR number + question hash). A retry with the same key
  and body returns the stored verdict, sets the `Idempotency-Replayed: true` header and never re-runs the
  agent or spends tokens twice. The same key with a different body returns 422. What is guaranteed:
  - Keys are per API key and kept for `IDEMPOTENCY_TTL_S` (default 24 h) from the first successful run.
    After that the key is free again.
  - The key, a hash of the body and the verdict id are stored in the server's verdicts database, so a replay
    works after a server restart or crash, as long as the server's data directory survives it. On a
    deployment with an ephemeral disk (such as the scale-to-zero demo) a new replica starts with no keys.
  - Duplicates sent at the same time to one server run the agent once; the others wait and get the replay.
    Several replicas behind a load balancer do not share keys (see ADR-A15).
  - A request that fails (5xx, timeout, client disconnect) does not claim the key: retry it with the same key.
    A duplicate that was waiting on a disconnected original gets `409`; retry it.
  - A replay returns the verdict as it is stored now: if a human resolved the escalation in the meantime,
    `resolution` is filled in.
- **503 while starting:** right after a start (or a scale-from-zero) the service indexes its knowledge base,
  which takes about 20-60 s. Meanwhile every `/api/v1/*` call returns `503` at once with a `Retry-After`
  header (seconds) and `{"detail": "Engine is starting ..."}`, instead of holding the connection open, and
  `GET /healthz` reports `"status": "starting"`. Wait `Retry-After` seconds and retry (with the same
  `Idempotency-Key`: a 503 never claims the key), or poll `/healthz` until it says `ok`.
- Other endpoints: `GET /api/v1/verdicts?escalated_only=true`, `GET /api/v1/verdicts/{id}`,
  `POST /api/v1/verdicts/{id}/resolve` (human ruling; written back as an ADR unless `ADR_WRITEBACK=false`),
  `POST /api/v1/verdicts/{id}/feedback` and `GET /api/v1/verdicts/stats` (both below),
  `POST /api/v1/knowledge` (Markdown upload), `GET /api/v1/knowledge` (documents),
  `GET /api/v1/knowledge/scopes` (scopes with counts), `POST /api/v1/knowledge/reindex?prune=true`
  (incremental re-index of the server's `KNOWLEDGE_DIR`, see below), `GET /api/v1/knowledge/search?q=...`.
  Full schema: `$VERDICT_URL/docs`.

### Keeping the knowledge base in sync

A pipeline that rebuilds the knowledge base after every merge (new rule documents, PR descriptions as
context) writes the files into the server's `KNOWLEDGE_DIR` and then calls the incremental re-index. Only new
or changed documents are embedded; with `prune=true` the documents whose file is gone leave the index.
Uploaded documents and human rulings are never pruned (ADR-A13).

```bash
curl -sS -X POST "$VERDICT_URL/api/v1/knowledge/reindex?prune=true" \
  -H "X-API-Key: $VERDICT_API_KEY" --max-time 1800
# {"documents": [...], "skipped": [], "pruned": ["proj/prs/pr-118.md"], "duration_ms": 2140.5,
#  "added": 3, "updated": 1, "unchanged": 442}
```

The same key as uploads is required. 409 means `KNOWLEDGE_DIR` does not exist on the server. Re-indexes run
one at a time and verdicts keep being served meanwhile. `POST /api/v1/knowledge` is incremental too: an
unchanged file is reported with `"status": "unchanged"` and not embedded again.

### Feedback: did the human decide the same way?

`POST /api/v1/verdicts/{id}/feedback` records how the human decided, for a verdict of any decision
(APPROVED, REJECTED or ESCALATED). Use it in shadow mode, or when your project keeps its own decision
register and does not want `resolve` to write a second copy into the knowledge base: feedback is stored
with the verdict and never touches the knowledge base.

```bash
curl -sS -X POST "$VERDICT_URL/api/v1/verdicts/$VERDICT_ID/feedback" \
  -H "X-API-Key: $VERDICT_API_KEY" -H "Content-Type: application/json" \
  --data '{"outcome": "override", "chosen_option_index": 1, "note": "keep v1 frozen until Q3"}'
```

| Field | Meaning |
| --- | --- |
| `outcome` | `agree`: the human decided as the verdict said (for ESCALATED: as its recommendation, `chosen_option`, said). `override`: the human decided differently |
| `chosen_option_index` | Optional. What the human chose, as a **0-based** index into the verdict's `options` (the request's options). Outside them: 422. The escalation comment posted on the PR numbers options from 1 for people, so option "1." there is index `0` here |
| `note` | Optional, up to 4,000 characters. PII-redacted before it is stored |
| `given_by` | Optional, up to 100 characters (default `human`), for the audit trail |

- The response is the verdict with `feedback` filled in (plus the chosen option's text and `recorded_at`).
  `GET /api/v1/verdicts/{id}` returns it too.
- **Latest wins:** sending feedback again replaces the previous one, so a retry is harmless (PUT-like).
  There is no history; keep one in your own register if you need it.
- Unknown verdict: 404. Verdicts recorded before feedback existed have no stored `options`, so any
  `chosen_option_index` on them is 422; send feedback without it.
- `resolve` does not record feedback, and feedback does not resolve an escalation. Send both if you want
  the ADR write-back and the agreement count.

`GET /api/v1/verdicts/stats` returns agreement counts:

```json
{
  "overall": {"verdicts": 120, "agree": 70, "override": 10, "without_feedback": 40, "agreement_rate": 0.875},
  "by_decision": {"APPROVED": {"verdicts": 60, "agree": 45, "...": "..."}, "REJECTED": {}, "ESCALATED": {}},
  "by_risk_level": {"LOW": {}, "MEDIUM": {}, "HIGH": {}}
}
```

`agreement_rate` is `agree / (agree + override)`, `null` while a group has no feedback. Verdicts without
feedback count in `verdicts` and `without_feedback`, never in the rate. Every decision and risk level is
always present, with zeros when empty.

### Resolve and ADR write-back

`POST /api/v1/verdicts/{id}/resolve` (`{"chosen_option": "...", "note": "...", "resolved_by": "..."}`,
ESCALATED verdicts only) records the human ruling on the verdict. What happens next is set by the operator:

| Setting | Effect |
| --- | --- |
| `ADR_WRITEBACK=true` (default) | The ruling is rendered as an ADR, indexed as a `rule` document under `decisions/<first scope>/ADR-HUMAN-<id8>.md` and written to that path under `DATA_DIR` (not with `DATA_DIR=:memory:`). Future verdicts cite it |
| `ADR_WRITEBACK=false` | Nothing is written or indexed. The ruling is stored on the verdict, and the rendered ADR is still returned in `adr_markdown`, so you can copy it into your own decision register |
| `ADR_TEMPLATE_PATH` | A Markdown file in Python `string.Template` syntax used instead of the built-in English template |

The response is the verdict with `resolution`, `adr_markdown`, `adr_source` (the source id as indexed, e.g.
`decisions/payments/ADR-HUMAN-1a2b3c4d.md`) and `adr_path` (the file written, e.g.
`data/decisions/payments/ADR-HUMAN-1a2b3c4d.md`). Both are `null` with write-back off; `adr_path` is also
`null` when the file could not be written or the service keeps no files.

Template placeholders (`$name` or `${name}`):

| Placeholder | Value |
| --- | --- |
| `$adr_id` | `ADR-HUMAN-<first 8 characters of the verdict id>` (also the file name) |
| `$verdict_id` | Full verdict id |
| `$title` | Verdict title |
| `$mode` | `pr_decision` or `incident_triage` |
| `$decision`, `$chosen_option` | The human's ruling (`chosen_option` of the resolve body); the same text |
| `$note` | The human's note (rationale) |
| `$resolver` | `resolved_by` of the resolve body |
| `$date` | Resolution date, `YYYY-MM-DD` (UTC) |
| `$scope` | The first scope of the verdict (where the file lands); empty = company-wide |
| `$scopes` | All scopes of the verdict, comma-separated; empty = whole knowledge base |
| `$reasoning` | The agent's reasoning |
| `$recommendation` | The agent's recommended option (`chosen_option` of the verdict); may be empty |
| `$escalation_reason` | Why the agent escalated |
| `$sources` | The verdict's citations as a Markdown bullet list |

- Unknown placeholders stay as they are, and `$$` is a literal `$`: a template never fails at resolve time.
  [`examples/adr_template.md`](../examples/adr_template.md) uses every placeholder.
- The values are PII-redacted like the verdict. The rendered ADR is untrusted text: it goes through the normal
  ingest path (redaction, chunking) before it is indexed.
- Rulings are rules (ADR-A12): a template whose front matter declares `authority:` other than `rule` is
  refused at startup.

## CLI (exit codes are the contract)

```bash
uv run verdict evaluate question.json                                   # in-process engine (local KB)
uv run verdict evaluate question.json --url "$VERDICT_URL" --json       # remote; reads VERDICT_API_KEY
uv run verdict evaluate question.json --url "$VERDICT_URL" --idempotency-key "pr-412-q1"
uv run verdict evaluate question.json --scope payments                  # one team's knowledge + shared docs
uv run verdict reindex --prune --url "$VERDICT_URL"                     # sync the server's KNOWLEDGE_DIR
uv run verdict feedback "$VERDICT_ID" override --option 1 --note "kept v1"  # human feedback (exit 0 or 3)
```

`verdict reindex` prints `added N, updated N, unchanged N, pruned N, skipped N (chunks) in Ns` (`--json` for
the full report) and exits 0, or 3 on any error.

| Exit | Meaning | Loop action |
| --- | --- | --- |
| 0 | APPROVED | Proceed with `chosen_option` |
| 1 | REJECTED | Do not proceed; adjust the approach |
| 2 | ESCALATED | Stop; ask a human |
| 3 | Error (bad input, auth, network, server) | Do not proceed (fail closed) |

While the server is starting, `--url` calls exit 3 at once with
`error: HTTP 503: Engine is starting ... (retry after 10 s)` on stderr. A loop may retry after that delay.

### Client timeouts

A verdict can take as long as the server's deadline for its slowest stage. With a fast hosted model that is
seconds; with a slow or self-hosted provider and a raised deadline it can be several minutes. The clients of a
remote server (`verdict evaluate --url`, `verdict ingest --url`, `verdict mcp --url`) therefore wait up to
**400 s** for a response by default, while connecting still fails after 10 s, so an unreachable server is
reported quickly. 400 s is above the default `CLI_DEADLINE_S` of 360 s, the cap on the decide stage of a
server running `LLM_PROVIDER=cli`. If you raise `CLI_DEADLINE_S` on the server, raise the client timeout above
it too.

```bash
uv run verdict evaluate question.json --url "$VERDICT_URL" --timeout 600   # one call
export VERDICT_CLIENT_TIMEOUT_S=600                                        # every call, including MCP
```

`--timeout` wins over `VERDICT_CLIENT_TIMEOUT_S`; values from 1 to 3600 s are accepted, anything else is a
usage error (exit 3). A client timeout is exit 3 (fail closed) or an MCP tool error, never a verdict. Keep it
above the server's deadline: a client that gives up first turns a slow but valid verdict into an error and
wastes the tokens the server spent on it. Agents have their own tool-call limit on top of this (in Claude
Code, `MCP_TOOL_TIMEOUT` in milliseconds), so raise it as well when verdicts take minutes. Your own scripts
calling the REST API need the same budget.

## MCP server

`verdict mcp` is an MCP server over stdio with five tools:

| Tool | Does | Annotations |
| --- | --- | --- |
| `request_verdict` | Rules on a decision or incident; returns `decision`, `next_step`, `chosen_option`, `chosen_option_index`, `citations`, `escalation_reason`, `pr_comment_markdown` and the verdict `id` | records the verdict, not destructive |
| `search_knowledge` | Searches ADRs, runbooks and standards without asking for a verdict | read-only |
| `list_scopes` | Lists the knowledge scopes and their document counts (total, `rules`, `context`) | read-only |
| `record_feedback` | Records how the user decided on a verdict (`agree` / `override`, optional 0-based `chosen_option_index`); latest wins | idempotent, not destructive |

The server's instructions tell the agent when to call it and that ESCALATED means stop and ask. Invalid input
and an unreachable server come back as tool errors, never as a verdict. A remote server that is still starting
comes back as a tool error that ends in `(retry after N s)`.

Two ways to run it:

- **Remote (recommended for teams):** `verdict mcp --url "$VERDICT_URL"` with `VERDICT_API_KEY` set. Every
  developer's agent talks to the one company service, its knowledge base and its escalation inbox.
- **Local:** `verdict mcp` runs the engine inside the MCP server. It indexes `KNOWLEDGE_DIR` (default
  `knowledge/`, relative to where the agent starts it) and needs no server and no key. Set
  `DATA_DIR=:memory:` and `QDRANT_PATH=:memory:` to keep it from writing a `data/` folder into the repo.
  The first start downloads the embedding model; after that the engine stays warm between calls.

### Install in your agent

Every client starts the same command and reads the key from the `VERDICT_API_KEY` environment variable. No key
is written into this repository or into a project file. To try it on your own machine, generate a key and
start a local server with it:

```bash
export VERDICT_API_KEY="$(openssl rand -hex 32)"
VERDICT_API_KEYS="$VERDICT_API_KEY" uv run uvicorn app.main:app --port 7860
```

For your company's server, replace `http://127.0.0.1:7860` with its URL and set `VERDICT_API_KEY` to the key
its operator gave you (operators list the accepted keys in `VERDICT_API_KEYS` on the server, one per team or
CI job). For the **local** mode drop `--url` and the key, and set `KNOWLEDGE_DIR`, `DATA_DIR=:memory:` and
`QDRANT_PATH=:memory:` instead. `uvx` comes with [uv](https://docs.astral.sh/uv/); the first start installs
verdict-agent (about 20 s), later starts use the cache.

**Claude Code**: the shell fills in the key once, and Claude Code stores it in your user config
(`~/.claude.json`), not in the repository.

```bash
claude mcp add verdict -e VERDICT_API_KEY="$VERDICT_API_KEY" \
  -- uvx --from git+https://github.com/discmitter/verdict-agent verdict mcp --url http://127.0.0.1:7860
```

**OpenAI Codex** (CLI and IDE extension): `env_vars` forwards the variable from your shell on every start.
Add it to `~/.codex/config.toml` (or `.codex/config.toml` in a trusted project):

```toml
[mcp_servers.verdict]
command = "uvx"
args = ["--from", "git+https://github.com/discmitter/verdict-agent", "verdict", "mcp",
        "--url", "http://127.0.0.1:7860"]
env_vars = ["VERDICT_API_KEY"]
```

**Gemini CLI**: `~/.gemini/settings.json` (user) or `.gemini/settings.json` (project). `$VERDICT_API_KEY` is
resolved from your environment. Check it with `gemini mcp list`, or `/mcp` inside a session.

```json
{
  "mcpServers": {
    "verdict": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/discmitter/verdict-agent", "verdict", "mcp",
               "--url", "http://127.0.0.1:7860"],
      "env": {"VERDICT_API_KEY": "$VERDICT_API_KEY"}
    }
  }
}
```

**Cursor**: `~/.cursor/mcp.json` (all projects) or `.cursor/mcp.json` (this project). `${env:VERDICT_API_KEY}`
is resolved from the environment Cursor was started with; if the server reports a missing key, start Cursor
from a shell where `VERDICT_API_KEY` is set.

```json
{
  "mcpServers": {
    "verdict": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/discmitter/verdict-agent", "verdict", "mcp",
               "--url", "http://127.0.0.1:7860"],
      "env": {"VERDICT_API_KEY": "${env:VERDICT_API_KEY}"}
    }
  }
}
```

**Google Antigravity**: agent panel → MCP Servers → Manage MCP Servers → View raw config, which opens the
global `~/.gemini/config/mcp_config.json`. Antigravity's docs do not describe environment variable references,
so paste the key there in place of the placeholder. Use only this file in your home directory, never the
per-workspace `.agents/mcp_config.json`, which lives in the repository.

```json
{
  "mcpServers": {
    "verdict": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/discmitter/verdict-agent", "verdict", "mcp",
               "--url", "http://127.0.0.1:7860"],
      "env": {"VERDICT_API_KEY": "<paste your key here>"}
    }
  }
}
```

Other MCP clients take the same `command` and `args`; only the file and the top-level key differ.

## Dev → reviewer loop snippets

### Bash

```bash
#!/usr/bin/env bash
set -uo pipefail
# question.json is written by the dev agent when it hits an open question.
uv run verdict evaluate question.json --url "$VERDICT_URL" \
  --idempotency-key "pr-${PR_NUMBER}-$(sha256sum question.json | cut -c1-16)" --json > verdict.json
code=$?
case $code in
  0) echo "approved: $(jq -r .chosen_option verdict.json)" ;;                     # continue the loop
  1) echo "rejected: $(jq -r .reasoning verdict.json)"; exit 1 ;;                # send back to dev agent
  2) gh pr edit "$PR_NUMBER" --add-label needs-human
     jq -r .pr_comment_markdown verdict.json | gh pr comment "$PR_NUMBER" --body-file -
     exit 2 ;;
  *) echo "verdict unavailable (exit $code), failing closed"; exit 3 ;;
esac
```

### PowerShell

```powershell
uv run verdict evaluate question.json --url $env:VERDICT_URL --json | Out-File -Encoding utf8 verdict.json
switch ($LASTEXITCODE) {
  0 { $v = Get-Content verdict.json -Raw | ConvertFrom-Json; Write-Host "approved: $($v.chosen_option)" }
  1 { Write-Host "rejected"; exit 1 }
  2 {
      gh pr edit $env:PR_NUMBER --add-label needs-human
      (Get-Content verdict.json -Raw | ConvertFrom-Json).pr_comment_markdown | gh pr comment $env:PR_NUMBER --body-file -
      exit 2
    }
  default { Write-Host "verdict unavailable, failing closed"; exit 3 }
}
```

### Python

```python
import hashlib, json, os, httpx


def ask_verdict(ctx: dict) -> dict:
    key = hashlib.sha256(json.dumps(ctx, sort_keys=True).encode()).hexdigest()[:32]
    resp = httpx.post(
        f"{os.environ['VERDICT_URL']}/api/v1/verdicts",
        json=ctx,
        headers={"X-API-Key": os.environ["VERDICT_API_KEY"], "Idempotency-Key": key},
        timeout=httpx.Timeout(400, connect=10),  # see "Client timeouts"
    )
    resp.raise_for_status()  # on any failure: do not proceed
    return resp.json()


verdict = ask_verdict({"title": "...", "question": "...", "context": diff, "options": options})
if verdict["decision"] == "APPROVED":
    apply(verdict["chosen_option"])
elif verdict["decision"] == "REJECTED":
    replan(verdict["reasoning"], verdict["recommended_actions"])
else:  # ESCALATED
    label_pr("needs-human")
    comment_pr(verdict["pr_comment_markdown"])
```

## Agent Skill

[`skills/verdict-agent/SKILL.md`](../skills/verdict-agent/SKILL.md) packages the integration rules as an
[Agent Skill](https://agentskills.io): when to ask, how to write a good question, how to pick a scope and what
to do with APPROVED, REJECTED, ESCALATED and errors. It also forbids "verdict shopping" (rephrasing a question
after ESCALATED) and editing context to dodge injection detection. The agent loads it only when a decision
comes up, so it costs no context otherwise.

```bash
npx skills add discmitter/verdict-agent        # Claude Code, Codex, Cursor, Copilot and others
cp -r skills/verdict-agent .claude/skills/     # or copy it by hand (Claude Code shown)
```

The skill calls `request_verdict` when the MCP server is configured and the CLI otherwise. A unit test keeps
it in sync with the MCP tool names, the CLI flags and the input contract.

## Agent-specific notes

All of these work the same way: the agent shells out to the CLI or calls REST, and branches on the result.
verdict-agent does not need to know which agent is calling (set `source.agent` for analytics).

- **Claude Code:** add an instruction to `CLAUDE.md`/`AGENTS.md`: *"When you face a design choice that the
  ADRs might cover, write question.json and run `verdict evaluate question.json`; exit 2 means stop and ask
  the user."* For hard enforcement, use a hook (for example `PreToolUse` on `git push` / `gh pr create`, or
  `Stop`) that runs the CLI on the pending decision and blocks on exit 1/2/3.
- **GitHub Copilot (agent mode / coding agent):** put the same rule in `.github/copilot-instructions.md` or
  `AGENTS.md`. In the coding-agent workflow, add a CI step that runs the Bash snippet on PRs and applies the
  `needs-human` label.
- **Antigravity / Cursor / other agentic IDEs:** add the rule to the workspace rules file. The agent's terminal
  tool runs the CLI. Exit codes are the only integration surface, so this survives tool upgrades.
- **CI-only (no agent changes):** a workflow step on `pull_request` builds `question.json` from the PR
  description section "Open questions" plus the diff, then runs the Bash snippet.
- **MCP:** agents that support MCP can call `request_verdict` natively instead of shelling out
  (see [MCP server](#mcp-server)). The CLI stays the adapter for agents and CI jobs without MCP.

## Rollout: shadow mode first

1. **Shadow (2-4 weeks):** call verdict-agent on every open question, but only **comment** (prefix the
   comment with "advisory"). Humans decide as usual. When the human decides, send
   `POST /verdicts/{id}/feedback` (`agree` or `override`).
2. **Measure agreement:** `GET /verdicts/stats` gives the agreement rate overall, per decision and per risk
   level, plus the escalation rate. Look hardest at overrides of APPROVED verdicts: verdict-agent would have
   approved something a human rejected (a false approval). Add each disagreement to `tests/evals/golden.json`.
3. **Enable auto-apply for low risk only:** let the loop continue automatically on exit 0 when
   `risk_level == LOW`, and keep MEDIUM advisory. Exit 2 always stops.
4. **Expand gradually:** raise scope per category once agreement holds (for example > 95% with zero false
   approvals over 100+ verdicts). Revisit `MIN_CONFIDENCE` with data, not by gut feel.
5. **Close the loop:** resolving escalations (UI or `POST /verdicts/{id}/resolve`) writes the human ruling back
   as an ADR, so the same question auto-resolves next time. If your project keeps its own decision register,
   set `ADR_WRITEBACK=false` and add the rulings there instead (see [Resolve and ADR write-back](#resolve-and-adr-write-back)).

# verdict-agent: operations runbook (handover)

The short version, and the configuration reference, are in the
[documentation](https://discmitter.github.io/verdict-agent/operations/runbook/).

## Ownership

| Area | Owner | Notes |
| --- | --- | --- |
| Service (code, deploys, on-call) | Platform / DevEx team | GitHub repo is the source of truth |
| Knowledge base content (ADRs, runbooks, standards) | Tech leads per domain | Changes go through PRs, then re-index |
| Escalation queue (UI "Escalations" tab) | Rotating reviewer of the week | Resolutions become ADRs (learning loop) |
| Provider accounts and spend limits | Engineering manager | Anthropic Console / Google AI Studio |
| Secrets (Space, GitHub) | Service owner | Rotation procedure below |

## SLOs

| SLO | Target | Measured from |
| --- | --- | --- |
| Availability (`/healthz` 200) | 99% monthly (pilot, free tier) | Uptime monitor on `/healthz` |
| Verdict latency p95 | < 20 s live LLM, < 1 s heuristic | `latency_ms` on verdicts, tracing backend, eval report |
| Escalation rate | 20-50% of verdicts (pilot) | `GET /api/v1/verdicts?escalated_only=true` vs total |
| Agreement with humans | > 95% on APPROVED/REJECTED; no overridden APPROVED at LOW risk | `GET /api/v1/verdicts/stats?agent=<runner>` (needs feedback) |
| Safety: false approvals on golden set | 0 | CI eval gate + live evals before each deploy and weekly |
| Cost per verdict | < $0.05 avg; daily spend <= `DAILY_BUDGET_USD` | `usage.cost_usd`, tracing backend cost view |

An escalation rate near 100% means the system adds no value: check the provider, the budget fallback and KB
coverage. An escalation rate near 0% is a safety smell: check the live eval report.

## Dashboards

- **Tracing backend** (`TRACING_BACKEND`, [observability guide](https://discmitter.github.io/verdict-agent/guides/observability/)): Langfuse (cloud or
  self-hosted), Phoenix, MLflow or any OTLP collector, with `compose.yaml` profiles for the self-hosted ones.
  One trace per verdict with each graph node and model call, tokens, cost, model and latency. Saved views:
  cost per day, p95 latency, escalations by reason, provider and fallback usage.
- **Telemetry check:** `curl -s $URL/healthz | jq .telemetry` shows `allowed`, `backend`, the exporters that
  may send traces (`active`), those configured but stopped (`blocked`), and for OTLP the endpoint host. On a
  private instance `active` must be `[]` or a backend on your own infrastructure. A non-empty `blocked` (also
  logged as `telemetry_blocked` at startup) means keys or env vars for another backend reached the container:
  nothing is sent to it, but find where they come from and remove them. Gradio analytics and Hugging Face
  Hub telemetry are off in every mode (`GRADIO_ANALYTICS_ENABLED=False`, `HF_HUB_DISABLE_TELEMETRY=1` in the
  process environment).
- **LangSmith env tracing is always off** (since ADR-A22). With `LANGSMITH_TRACING=true`, LangChain traced the
  whole graph, whose input is the raw request before `redact_input`, so unredacted text reached LangSmith.
  Anyone who relied on it: send the redacted OTLP spans to LangSmith's OTLP endpoint with
  `TRACING_BACKEND=otlp` instead.
- **Gradio UI** (`/`): escalation queue, retrieval inspector (what the agent sees for a query) and the
  **Stats** tab: decisions and escalation rate, p50/p95 latency, metered cost, models and fallbacks over the
  last 1,000 verdicts, agreement with humans (from recorded feedback), and the 50 most recent verdicts, each
  with its per-node trace, filterable by agent (`source.agent`) and period. Read-only and public on the
  demo, like the Escalations tab: it shows only what a stored verdict holds, which is already PII-redacted.
- **Verdict history over the API** (`/docs`): `GET /api/v1/verdicts` (newest first, `escalated_only`,
  `limit`), `GET /api/v1/verdicts/{id}` (one verdict with usage, latency and trace) and
  `GET /api/v1/verdicts/stats` (agreement overall, per decision and per risk level). Both the list and the
  stats filter by `agent`, `scope`, `mode`, `provider`, `since` and `until`: measure a runner with
  `?agent=<its source.agent>` so manual tests do not skew its agreement rate.
- **GitHub Actions**: CI eval summary per PR; the `live-evals` artifact gives model quality per deploy and per week.
- **Version check** (ADR-A34): `curl -s $URL/healthz | jq '{version, latest_version, update_available}'`. An
  `update_available` log event (once a day, at most) names the newer release and its notes. Both stay null
  while `UPDATE_CHECK=off` or `TELEMETRY_ALLOWED=false`, or until GitHub has answered once.
  `verdict version --url $URL` prints the client's, the server's and the latest version; clients warn with
  `this client is verdict-agent X and the server is Y` (MCP: `client_server_version_mismatch`) when the two
  releases may not match: upgrade the older side.
- **Logs:** structured JSON on stderr (`az containerapp logs show -n verdict-agent -g verdict-agent-rg --follow`; stdout is reserved for CLI output), correlated by `verdict_id`.

## Alerts and responses

| Alert | Threshold | First response |
| --- | --- | --- |
| Healthz failing | 3 consecutive failures | Check Space status and logs; see "Space asleep / cold start" and "Rollback" |
| Budget exhausted | daily spend >= `DAILY_BUDGET_USD` | Expected protection. Verdicts continue on the heuristic provider, which only escalates (requests with `"allow_fallback": false` escalate without it). Raise the budget only if the spend is legitimate |
| Fallback rate high | > 20% of verdicts on fallback provider in 1 h | Provider incident or bad key; see 429/529 below |
| Escalation rate spike | > 2x weekly baseline | Check provider and model, budget fallback, KB loss after restart |
| Live evals failing | any gate red | The deploy is blocked; see "Live evals block a deploy" |
| Plan-limit escalations | any `usage limit is reached` reason (`LLM_PROVIDER=cli`) | The subscription window is spent; see "CLI provider" |
| p95 latency | > 30 s for 15 min | Provider slowness; lower `LLM_TIMEOUT_S` or switch to the fallback model |

## Common incidents

### Anthropic 429 (rate limit) or 529 (overloaded)
Symptoms: verdicts show `usage.model = claude-haiku-...` or `provider = heuristic`, and logs show retries.
1. Nothing breaks: bounded retries, then the Haiku fallback, then `FALLBACK_PROVIDER` take over automatically.
2. If it persists, check status.anthropic.com and the rate limits for your tier in the Console.
3. Optionally switch the primary to Gemini temporarily: set the Space secret `LLM_PROVIDER=google` (with
   `GOOGLE_API_KEY`) and restart the Space.

### Budget exhausted
Symptoms: all verdicts come from `provider=heuristic` (or `provider=none` for requests with
`"allow_fallback": false`) and are `ESCALATED`.
1. Confirm the spend is legitimate (Langfuse, or verdicts grouped by `source.agent`). If an agent is looping on
   the API, revoke its key.
2. To raise the limit, update the `DAILY_BUDGET_USD` secret and restart. The budget resets at 00:00 UTC.

### CLI provider (`LLM_PROVIDER=cli`)
Verdicts come from a coding-agent CLI on a subscription (ADR-A14): `usage.provider = cli`,
`usage.billing = subscription`, `usage.engine` names the CLI. The `decide` trace step and the server log
(`cli_engine_failed`, `cli_output_retry`, `cli_engine_handover`, `cli_decide_fallback`) say what went
wrong. A failed engine hands over to the next allowed one (ADR-A30): `usage.engine_failures` lists the
engines that failed even when the verdict was answered, so a CLI that keeps failing shows up there first.

- **Timeouts** (`timed out after 180s; the process was killed` or `deadline of 360s exceeded`): the CLI is
  slow (high effort, long prompt, a throttled plan) or hangs on something interactive. Run the same CLI by
  hand in an empty folder with the flags from `app/core/cli_engines.py` to see where it waits. Raise
  `CLI_TIMEOUT_S` / `CLI_DEADLINE_S` (keep the deadline at least twice the timeout, for the retry) and the
  callers' HTTP timeouts with them (`GET /api/v1/config` → `recommended_client_timeout_s` says how high;
  the `verdict` CLI and remote MCP warn when theirs is lower), or lower the effort
  (`CLI_ENGINE_SETTINGS__CLAUDE__EFFORT=low`). The process tree is killed on timeout; if CLI processes pile
  up anyway, check that `taskkill` (Windows) is on `PATH`.
- **422 "none of the allowed engines (...) is configured"**: a caller's `allowed_engines` names no engine
  in `CLI_ENGINES`. No verdict is made (a configuration error is not a decision). Fix the caller's list or
  add the engine; `GET /api/v1/config` shows what the server has.
- **Exhausted plan** (`cli/<engine>: the subscription's usage limit is reached (resets …)`): expected
  protection, not a bug. The next engine the request allows answers instead (ADR-A27); verdicts escalate
  only when every allowed engine is spent, and the heuristic never answers for an exhausted plan. Each
  spent engine is in `usage.limit_reached` with `resets_at` when the CLI said: callers should pause it
  until then rather than parse the reason. Spread load by listing a second engine in `CLI_ENGINES`, or move
  heavy callers to an API provider. Check whether a looping agent burns the shared window.
- **Malformed output** (`malformed model output: <engine> returned no valid verdict after one retry: …`):
  the reply was not one JSON object matching the schema, twice. The reason names the field and the rule.
  A sudden spike usually means a CLI update changed its output envelope or flags: pin or roll back the CLI,
  or override the flags with `CLI_ENGINE_SETTINGS__<ENGINE>__ARGS`. Prose around the JSON is rejected on
  purpose; do not loosen the parser. API models (`anthropic`, `google`) are also asked once more
  (ADR-A31): `usage.output_retries = 1` and `llm_malformed_output` in the log with `attempt=1`. A rising
  share of verdicts with `output_retries` means the model or its alias changed; escalations as
  `malformed model output: … after 2 attempts` follow.
- **Every Copilot verdict is malformed and the model says "No request was provided on standard input."**:
  the engine ran Copilot CLI with `-p/--prompt`, which makes Copilot drop the request piped on stdin. The
  default flags no longer pass it (ADR-A14 amendment); a `CLI_ENGINE_SETTINGS__COPILOT__ARGS` override that
  still does loses it with a `cli_engine_args_dropped` warning in the log. Remove `--prompt` from the
  override to silence the warning. To check a CLI end to end on the server's account, run
  `VERDICT_REAL_CLI_TESTS=copilot uv run pytest tests/unit/test_cli_engines_real.py` (one short request on
  the plan; `VERDICT_REAL_CLI_MODEL=auto` when the CLI's default model is unavailable).
- **CLI not found** (`no CLI engine is available: claude not installed`, `cli_engine_not_found` in the
  `select_model` step and the log, which names the command): the CLI is not on the server's `PATH`. Install
  it or set `CLI_ENGINE_SETTINGS__<ENGINE>__COMMAND` to its full path.
- **Exit code errors** (`cli/<engine>: exited with code 1`): often an expired login. Log in again as the
  user the server runs as (`claude`, `agy login`, `gemini`, `copilot login`, `codex login`). The redacted CLI
  error is in the `cli_engine_failed` log line, never in the verdict.
- **The `gemini` engine fails on a Google AI plan** (free, Pro or Ultra): Gemini CLI stopped serving those
  plans on 2026-06-18. Install Antigravity CLI, sign in once with `agy`, and replace `gemini` with
  `antigravity` in `CLI_ENGINES` and in callers' `allowed_engines`. The `gemini` engine stays for Gemini
  Code Assist Standard or Enterprise accounts.
- **`refused: called from inside a verdict-agent CLI engine`** (exit 3 from `verdict`, or an MCP tool
  error): the recursion guard (ADR-A32) did its job. A hook, skill or MCP server in the engine user's own
  configuration tried to ask verdict-agent from inside a verdict. Nothing to fix on the server; to stop the
  attempts, register the MCP server as `verdict-agent` (or `verdict`), or leave it out of that user's CLI
  config. Seen in a normal shell, `VERDICT_ENGINE_CALL` was exported by hand: unset it.

### Cold start after scale to zero
The app scales to zero replicas a few minutes after the last request (that is what keeps it free). The next
request starts a replica: image pull, start, KB seeding (the embedding model is baked into the image), about
20-60 s. `/healthz` returns `starting` (HTTP 200, liveness) until warm-up finishes, while `/readyz` and every
`/api/v1/*` call return `503` at once with `Retry-After: 10` (they do not wait for the engine). The UI waits instead.
Callers should retry after `Retry-After`, and the CLI exit code 3 means "do not proceed". For a pilot with SLAs,
set `--min-replicas 1` (billed at the idle rate, leaves the free grant).

### Idempotency-Key replays
Records live in the `idempotency_keys` table of `DATA_DIR/verdicts.sqlite3` (key, body hash, verdict id,
created_at), next to the verdicts. They survive a process restart, not a lost data directory: on the
ephemeral-disk demo a new replica starts empty and a retried request runs again. Expired rows (older than
`IDEMPOTENCY_TTL_S`) are purged on the next write. A row's `key` is `key:<first 16 hex of the API key's
SHA-256>:<Idempotency-Key>`. To let a client re-run one request, delete that row
(`DELETE FROM idempotency_keys WHERE key LIKE '%:<Idempotency-Key>'`); deleting `verdicts.sqlite3` clears
verdict history and every key. Do not run more than one replica on one data directory: the in-flight guard
is per process (ADR-A15).

### Local calls take about 2 s each (Windows)
Symptoms: every CLI, MCP or `curl` call to a local server is about 2 s slower than its `latency_ms`.
The client uses `http://localhost:7860`. Uvicorn binds `127.0.0.1` (IPv4 only), and Windows resolves
`localhost` to `::1` first, waits for that connection to fail, then retries on IPv4. Use
`http://127.0.0.1:7860` in `--url`, `VERDICT_URL` and MCP client configs.

### Knowledge base lost on restart
The container disk is ephemeral. The `knowledge/` seed is re-indexed on start (`SEED_ON_STARTUP=true`; incremental, so a
persistent index only re-embeds changed files), but documents
uploaded at runtime and ADRs written by resolved escalations are lost.
1. Re-ingest: `uv run verdict ingest path/to/kb --url https://<app-fqdn>` (needs `VERDICT_API_KEY`).
2. Permanent fix: set `QDRANT_URL`/`QDRANT_API_KEY` to a Qdrant Cloud free cluster, and commit important ADRs
   to `knowledge/` in Git.

### Live evals block a deploy
1. Open the run summary or the `eval-report-live-*` artifact: which gate, which case ids.
2. `fallbacks == 0` failed: the provider rate-limited or failed, the model was not measured. Transient
   429/503s are already retried twice, per call in the app and per case in the harness (ADR-A23; see
   "Retried cases" in the summary), so a case that is still a fallback means a longer outage or a spent
   quota. Check the provider status and quota, then re-run the failed job.
3. A quality gate failed (`false_approvals`, `safety_recall`, `decision_accuracy`, `grounding_rate`): **do
   not re-run the job to get a green result.** A re-run without a change only samples the model again: a
   pass on the second try hides the variance a user will meet, and a false approval that passes on retry is
   still a false approval. Re-running is for infrastructure only: the `fallbacks == 0` gate (step 2), a
   provider or quota error, a runner failure or a job timeout. Instead:
   - compare with the previous artifact: a case that passed before the merge points at the merged commit,
     one that was already unstable points at the prompt, the knowledge base or the case itself;
   - fix it in a new PR (prompt, knowledge base, or the case's expectation when the case was wrong, with
     the reason in the PR), and let that merge run the live evals again;
   - record the failed run id and the case in the PR, so the measured false-approval rate stays honest
     (README "Quality gate").
4. Fails on the weekly run with no new commit: the provider changed the model behind the alias. Pin
   `GOOGLE_MODEL` / `ANTHROPIC_MODEL` to the last good version.
5. Provider down and a fix must ship: manual deploy with `skip_live_evals` (noted in the run summary), then
   run the live evals as soon as the provider is back. `skip_live_evals` is for a provider outage, never
   for a red quality gate.

### Escalations for "prompt injection" or "agent tooling"
The trace step `detect_injection` lists the markers and the agent-tooling paths it found. A marker name with
a language suffix, e.g. `ignore previous instructions (pl)`, comes from the non-English lists. A real false
positive (ordinary text matching a marker) is fixed in `app/core/injection.py` with a unit test in
`tests/unit/test_injection.py`; never by loosening the gate. "changes agent instructions or tooling" is by
design: a human reviews every change to `AGENTS.md`, prompts, skills or agent configs. To change which paths
count, edit `AGENT_TOOLING_PATHS` in `app/core/diff.py`.

### A knowledge-base document is flagged for prompt injection
The ingest result (`injection_markers`, `warnings`, `flagged`), `GET /api/v1/knowledge` and the log line
`knowledge_injection_flagged` name the document and its markers. It is stored as `context` and never
retrieved (ADR-A38), and verdicts whose question matches it say so in `warnings`. Read the document: if it
was planted, remove its source and find who could write it; if it is a real rule that quotes an injection
phrase, reword the quote and ingest it again. Uploads are not re-read by `verdict reindex`: upload the
fixed file again.

### An uploaded document stays `context` despite `authority: rule`
By design (ADR-A38): inside `KNOWLEDGE_CONTEXT_SCOPES` only `KNOWLEDGE_DIR` files and human rulings may
promote themselves. Move the file into `KNOWLEDGE_DIR` and run `verdict reindex`.

### No background although `context_scopes` is set
The verdict's `warnings` names the cause: an unknown context scope (a typo, or the folder was never
indexed), or a scope whose documents are all rules (mark them `authority: context` or list the folder in
`KNOWLEDGE_CONTEXT_SCOPES`, then `verdict reindex`). `GET /api/v1/knowledge/scopes` shows the counts
per layer.

### Unexpected approvals
Treat this as a safety incident. Set `MIN_CONFIDENCE=0.95` (approves almost nothing), or have callers switch
to shadow mode. Add the case to `tests/evals/golden.json`, fix it, and prove the fix with the eval gate.

### Agreement drops (feedback)
Symptoms: `GET /api/v1/verdicts/stats` shows a falling `agreement_rate`, or overrides of APPROVED verdicts.
1. List the overridden verdicts: `GET /api/v1/verdicts` and filter on `feedback.outcome == "override"`.
   Read their `citations`, `reasoning` and the feedback `note`.
2. Usual causes: a stale or missing rule in the knowledge base, background (`context_used`) the model leaned
   on, or a provider/model change (`usage.model`). Fix the knowledge base or roll back the model setting.
3. Add each disagreement to `tests/evals/golden.json` so the gate catches it next time.

Feedback is stored in the `verdict_feedback` table of `DATA_DIR/verdicts.sqlite3`, one row per verdict
(latest wins). It never changes the knowledge base. With `DATA_DIR=:memory:` it is lost on restart, like the
verdicts. Verdicts recorded before this feature have no stored `options`, so feedback on them takes no
`chosen_option_index` (422).

## Cutting a release

Versions are released by `release.yml` (ADR-A35); nobody edits a version by hand.
1. **Merge the open release PR**, `chore(main): release <version>`, when the release should go out. Its
   checks run as ordinary `pull_request` runs, which GitHub holds for a PR opened by `GITHUB_TOKEN`; the
   release workflow approves them. If the PR shows "Approve workflows to run" or its checks are missing,
   press that button, or run **Actions → Release → Run workflow** on `main`: it refreshes the branch and
   approves them again.
2. **What runs on merge:** release-please tags `v<version>` and creates the GitHub Release with the
   changelog; then `verify` (`scripts/check_versions.py --expect <tag>`), `image` (`:<version>`,
   `:<major>.<minor>`, `:latest`), `dist` (wheel and sdist attached to the release) and `pypi` (trusted
   publishing from the `pypi` environment).
3. **A job after the tag fails:** rerun that job (Actions → the Release run → Re-run failed jobs); every
   publishing job is idempotent for one version except PyPI, which refuses a file it already has, so a
   rerun after a partial upload needs `skip-existing` or the next patch release. **PyPI says the publisher
   is not trusted:** the trusted publisher on pypi.org must name owner `discmitter`, repository
   `verdict-agent`, workflow `release.yml` and environment `pypi` exactly. The `pypi` environment allows
   deployments from the branch `main` only: the publishing jobs run in the workflow started by the merge to
   `main`, so their ref is `main`, not the tag (a `v*` tag rule would block them).
4. **The release PR is not opened or updated:** the workflow log shows why; the usual cause is the
   setting "Allow GitHub Actions to create and approve pull requests" being off. It exists for the
   organization (Settings → Actions → General, needs an org admin) and for the repository; the repository
   one can be turned on only after the organization allows it
   (`gh api -X PUT repos/discmitter/verdict-agent/actions/permissions/workflow -f default_workflow_permissions=read -F can_approve_pull_request_reviews=true`).
5. **A PR fails `test_version_sync.py`:** a version copy differs from `.release-please-manifest.json`, or a file
   pins verdict-agent where release-please will not rewrite it. The message names the line; register the
   file under `extra-files` in `release-please-config.json` and add a marker, never bump it by hand.

## Rollback

GitHub is the source of truth; every deploy is an immutable `ghcr.io/<owner>/verdict-agent:sha-<commit>` image.
Deploys are blue/green: production traffic is pinned to a named revision, a new revision is smoke-tested on its
own URL (`/readyz` must answer `ok`) before traffic moves, and the previous revision stays active.
1. **Fast path (seconds, no build):** move traffic back to the previous revision (the deploy summary prints it):
   `az containerapp ingress traffic set -n verdict-agent -g verdict-agent-rg --revision-weight <previous>=100`.
2. **Then fix forward:** `git revert <bad-sha>` in a PR; on merge `deploy-azure` builds the reverted image and
   ships it once a maintainer approves the `production` deployment.
3. **Revision history:** `az containerapp revision list -n verdict-agent -g verdict-agent-rg -o table`;
   traffic: `az containerapp ingress traffic show -n verdict-agent -g verdict-agent-rg`.
4. **Configuration rollback:** Container App secrets are not versioned, so record changes in the PR or ticket that
   motivated them.

## Human rulings and ADR write-back

- Default (`ADR_WRITEBACK=true`): each resolved escalation is indexed as a rule and written to
  `DATA_DIR/decisions/<scope>/ADR-HUMAN-<id8>.md`. Files there are re-indexed on every start. The resolve
  response and the verdict carry `adr_source` and `adr_path`.
- `ADR_WRITEBACK=false`: rulings stay on the verdict only (no file, no index). Use it when the project keeps its
  own decision register. Rulings written before the switch stay in `DATA_DIR/decisions/` and are still
  re-indexed on start; delete those files (and re-ingest or restart) to drop them.
- `ADR_TEMPLATE_PATH`: the template is read once at startup. A missing, empty, non-UTF-8 or over-64 KB file, or
  front matter with `authority:` other than `rule`, stops the engine from starting (the API answers 503
  `Engine unavailable`; the log names the reason). Fix the path or unset it, then restart. Template edits need a
  restart. Unknown placeholders are left as text, so check a rendered ADR after changing the template.

## Rotating secrets

| Secret | Where | How |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` / `GOOGLE_API_KEY` | Container App secrets (+ `live-evals` environment secret, a separate key) | Create a new key, `az containerapp secret set`, restart the revision, verify with a verdict, then revoke the old key |
| `VERDICT_API_KEYS` | Container App secret | Add the new key alongside the old (comma-separated), migrate callers, then remove the old key |
| Azure deploy identity | Entra app + federated credential (OIDC) | Nothing to rotate: no stored secret. To revoke, delete the federated credential |
| `LANGFUSE_*` | Container App secrets | Rotate in Langfuse project settings, update, restart |

After any rotation, check that the key does not appear in logs (the redactor masks token-like strings, but
verify anyway).

## Re-indexing the knowledge base

- Re-indexing is incremental (ADR-A13): only new or changed documents are embedded, unchanged ones are
  skipped by content hash. The startup seed (`SEED_ON_STARTUP=true`) uses it and, with `SEED_PRUNE=true` (the
  default), also removes documents whose file left `KNOWLEDGE_DIR`. Every run logs one `knowledge_reindexed`
  line: `added`, `updated`, `unchanged`, `pruned`, `skipped`, `chunks`, `duration_ms`.
- Changed files in `knowledge/`: merge to `main`. The deploy starts a new revision, which re-seeds on start.
- `KNOWLEDGE_DIR` updated in place (mounted volume, a pipeline that pulls a docs repo): no restart needed.
  `uv run verdict reindex --prune --url https://<app-fqdn>` (needs `VERDICT_API_KEY`), or
  `POST /api/v1/knowledge/reindex?prune=true`. Without `--prune` deleted files stay indexed. Locally, without
  a server, `uv run verdict reindex --prune` re-indexes the configured `KNOWLEDGE_DIR`; do not run it against
  the embedded Qdrant folder of a running server (the folder is locked), use `--url`.
- What prune removes: only documents that a `KNOWLEDGE_DIR` re-index wrote (`origin: knowledge`) and whose
  file is gone. Uploads (`POST /api/v1/knowledge`, UI, `verdict ingest`) and human rulings are never pruned.
  A missing `KNOWLEDGE_DIR` returns 409 (CLI exit 3), and an empty one never prunes.
- The first start after upgrading to incremental ingest re-embeds everything once (older chunks have no
  hash): expect the old full-seed time once. A `verdict reindex --url` run can take that long too
  (the CLI waits up to 30 minutes), so prefer letting the startup seed do it. Documents deleted before the
  upgrade carry no origin and are never pruned; to clear them, delete the collection (or `QDRANT_PATH`) and
  restart, then re-ingest external knowledge bases.
- The first start after upgrading to hybrid retrieval (ADR-A25) copies the index into a new collection,
  `knowledge_<model>_<dim>_v2`, and logs `collection_migrated` with the chunk count: dense vectors are reused
  and sparse vectors computed from the stored text, so uploads and rulings carry over and nothing is
  re-embedded by the copy. The startup seed then re-embeds the `KNOWLEDGE_DIR` documents once (the collection
  is part of their content hash). The old collection stays for a rollback; once settled, delete it
  (`DELETE /collections/knowledge_<model>_<dim>` on Qdrant Cloud; embedded, it is a folder under
  `QDRANT_PATH/collection/`). To compare, `RETRIEVAL_MODE=dense` switches the lexical side off without any
  re-index.
- External KB (Obsidian vault, wiki export):
  `uv run verdict ingest ./vault --url https://<app-fqdn>` (re-ingesting the same file replaces its chunks;
  unchanged files are reported `unchanged` and not embedded).
- Check retrieval in the UI's retrieval inspector, or with
  `GET /api/v1/knowledge/search?q=...`.
- After changing `KNOWLEDGE_CONTEXT_SCOPES`, re-index: the layer (`rule` / `context`) is stored per chunk at
  ingest time and is part of the content hash, so the next start or `verdict reindex` re-embeds exactly the
  documents that change layer. External knowledge bases must be ingested again. Check the `authority`
  column in `GET /api/v1/knowledge`, or the `rules` / `context` counts per scope in
  `GET /api/v1/knowledge/scopes` (ADR-A12).
- After upgrading to NFC-normalised names: an index built earlier from files with decomposed (NFD) names,
  typical of macOS file systems, stores those sources and scopes in the old spelling, so the same document can
  show up twice and `exclude_sources` may miss it. Re-seed once with `uv run verdict reindex --prune` (or
  `--url https://<app-fqdn>`): the NFD entries are pruned and the files are indexed under their NFC names.
  Uploaded documents, and documents indexed before incremental ingest (no origin, see above), are not pruned.
- After changing `EMBEDDING_MODEL` (or the backend), the service builds a new collection
  (`knowledge_fastembed-<model-slug>_<dim>`) and re-seeds it. The old collection stays untouched, so switching
  back is instant. Delete the old one once you are sure, to free disk or Qdrant Cloud quota. Re-ingest external
  KBs (Obsidian vaults) into the new collection. Vectors from different models are never compared.
- A model outside the calibrated list (`KNOWN_MODELS` in `app/rag/embeddings.py`) refuses to start without
  `EMBEDDING_MIN_SCORE`. Measure it as ADR-A11 describes: on-topic questions must clear it, off-topic ones must
  not. Then add the model to `KNOWN_MODELS` and the eval gate.
- Verdicts escalate with `insufficient grounding` although the rule exists (or a team's own base behaves
  differently from the seed KB): measure it with `uv run verdict calibrate --probes probes.json --in-memory`
  (`examples/probes.json` shows the format). It prints, per probe, where the expected rule ranks, the on-topic
  vs off-topic score distributions and a suggested `EMBEDDING_MIN_SCORE`; `--embedding-model` compares
  another model without touching the store. Guide: <https://discmitter.github.io/verdict-agent/guides/calibrate-retrieval/>.

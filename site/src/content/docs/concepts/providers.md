---
title: Model providers
description: API models, coding-agent CLIs on a subscription, the offline heuristic, the fallback chain and the budget cap.
---

The operator picks the model with `LLM_PROVIDER`. Callers do not need to know which one runs: every
verdict says who answered in `usage.provider`, `usage.model`, `usage.billing` and `usage.engine`.

| `LLM_PROVIDER` | Billing | Notes |
| --- | --- | --- |
| `anthropic` | `api` | Claude Sonnet 5.5, with Haiku 5.5 as the fallback model. Thinks before it answers at `ANTHROPIC_EFFORT` (default `low`). Counts against `DAILY_BUDGET_USD` |
| `google` | `api` | Gemini; a free tier is available |
| `cli` | `subscription` | A coding-agent CLI on your plan: `claude`, `antigravity`, `gemini`, `copilot`, `codex` |
| `heuristic` (default) | `none` | Offline and deterministic; may only escalate unless `HEURISTIC_MAY_RESOLVE=true` |

## Reliability: retries, fallbacks, deadlines

Every call has a timeout (`LLM_TIMEOUT_S`) and each stage a wall-clock deadline (`LLM_DEADLINE_S`). On a
timeout, a 429, a 5xx (529 included) or a connection error the chain is:

1. bounded retries (`LLM_MAX_RETRIES`, 2) after the provider's own hint (`Retry-After`, Gemini's
   "retry in 17s") or exponential backoff with jitter, each wait capped by `LLM_RETRY_MAX_WAIT_S`.
   A retry starts only if it can finish before the stage deadline; a 4xx client error is not retried;
2. the fallback model (`ANTHROPIC_FALLBACK_MODEL` for Anthropic);
3. the fallback provider (`FALLBACK_PROVIDER`, the heuristic by default).

A reply that does not parse into the verdict schema is not an outage: the same model is asked once more,
inside the same deadline, and `usage.output_retries` is 1 with both calls counted in tokens and cost. If
the second reply is malformed too, the verdict escalates as `malformed model output`; no fallback model
answers for it.

The heuristic matches phrases and does not understand code, so by default it may only escalate: an outage
never turns into an approval. A request with `"allow_fallback": false` escalates instead of using any
fallback.

## The offline heuristic is not a decision model

`heuristic` is the default so that verdict-agent starts without a key, but it is a stand-in with the
model interface, not a model. It looks for keywords that signal injection or high risk, checks that
retrieval found rules with a high enough score, and recommends the option whose words overlap most with
the retrieved rules. It does not read the diff as code and does not understand negation, so it gets
decisions wrong in ways a model would not:

- a diff that adds a library a rule **forbids** can come out as "go ahead", with that very rule cited,
  because the library's name appears both in the diff and in the rule;
- with yes/no options, or options that share most of their words, the overlap barely tells them apart;
- in a language other than English it recognises fewer of the phrases it relies on.

That is why its APPROVED or REJECTED draft is turned into ESCALATED by default
(`HEURISTIC_MAY_RESOLVE=false`), with its recommendation kept for the human, and why
`usage.provider: "heuristic"` on a verdict means "no model looked at this". What it is for:

| Use | Why it fits |
| --- | --- |
| CI and the offline eval gate | Deterministic, free, no keys: it tests redaction, injection handling, escalation routing, grounding and the contract, not decision quality |
| A first run without a key | The whole pipeline works; every decision escalates |
| The last fallback (outage, spent budget) | An outage escalates instead of failing or approving |

For real verdicts configure a model (`anthropic`, `google` or `cli`). Turn on `HEURISTIC_MAY_RESOLVE` only
for evals and keyless demos, never where a verdict is acted on.

## The daily budget

`DAILY_BUDGET_USD` (default 2) caps metered API spend per UTC day. When it is reached, verdicts are
answered by the offline heuristic, which escalates, until midnight UTC. Calls billed to a subscription
(`billing: subscription`) add nothing to it: `cost_usd` is 0 and the plan pays.

`cost_usd` is computed from the token counts the provider returns and the prices in
[`genai-prices`](https://github.com/pydantic/genai-prices), including long-prompt tiers. The price data ships
with the installed version; no price lookup leaves the host. A model that version does not know yet is
priced at $3 / $15 per million input / output tokens, and the verdict carries `usage.cost_estimated: true`.
Upgrading verdict-agent brings newer prices.

## Coding-agent CLIs on a subscription

No API key, but a Claude, Copilot, Google AI or ChatGPT plan? `LLM_PROVIDER=cli` runs the decision through
your logged-in coding-agent CLI:

```dotenv
LLM_PROVIDER=cli
CLI_ENGINES=claude,antigravity       # preference order; the first one installed (and allowed) answers
CLI_TIMEOUT_S=180                    # one CLI run; the process tree is killed when it expires
CLI_DEADLINE_S=360                   # the decide stage, including one retry
CLI_ENGINE_SETTINGS__CLAUDE__MODEL=sonnet
CLI_ENGINE_SETTINGS__CLAUDE__EFFORT=low
```

- The CLI must be installed and logged in for the user verdict-agent runs as.
- A CLI gets its knowledge-base context up front (no tool-calling investigate step) and must return one
  JSON verdict. A reply that is not valid is retried once, then escalated as malformed output.
- The request always goes over stdin, never the command line, so it does not show in process listings.
  Copilot CLI gets no `--prompt` at all: with it, Copilot ignores piped stdin and the model never sees the
  request. Overriding `CLI_ENGINE_SETTINGS__COPILOT__ARGS` with `--prompt` in the list has no effect; the
  flag is removed with a warning. Antigravity CLI (`agy`) gets the request as one stream-json `user` event
  on stdin, with every tool denied for the session.
- **Google AI plans (free, Pro, Ultra) use `antigravity`.** Google stopped serving those plans in Gemini
  CLI on 2026-06-18 and moved them to Antigravity CLI. The `gemini` engine still works for Gemini Code
  Assist Standard or Enterprise accounts. Sign in once with an interactive `agy` session: headless runs use
  the cached credentials.
- `VERDICT_REAL_CLI_TESTS=copilot,claude uv run pytest tests/unit/test_cli_engines_real.py` checks that the
  installed CLIs answer with a valid verdict on the server's account (one short request each).
- **Keep client timeouts above `CLI_DEADLINE_S`.** The `verdict` CLI and the MCP server wait 400 s by
  default; set `--max-time` in curl accordingly.

### Shared plan limits

An agent runner and a verdict-agent on `LLM_PROVIDER=cli` usually draw on the same subscription windows
(the 5-hour and weekly limits of a Claude plan, Copilot's session limits). The caller knows which windows
it still needs, so the contract is:

- **Caller → verdict-agent:** `allowed_engines` lists the engines this verdict may use, for example the
  ones whose window still has room. Empty: any configured engine. API providers ignore it. A list that
  names none of the server's `CLI_ENGINES` is rejected with `422` before any verdict is made;
  `GET /api/v1/config` lists the configured engines ([validate your client](/verdict-agent/reference/rest/#validate-your-client-against-the-server)).
- **verdict-agent → caller:** `usage.engine` says which engine (and window) answered, and
  `usage.limit_reached` lists every engine whose plan was spent during this verdict, with `resets_at` when
  the CLI said.
- **An exhausted engine hands over to the next allowed one**, in `CLI_ENGINES` order and inside the same
  `CLI_DEADLINE_S`. Only when every allowed engine is spent, or none is installed, is the verdict ESCALATED,
  with a reason such as `cli/claude: the subscription's usage limit is reached (resets at 2026-01-01T00:00Z)`.
- **A failed engine hands over too.** An engine that crashes, times out or returns no valid verdict after
  its one retry passes the question to the next allowed engine, inside the same deadline (ADR-A30).
  `usage.engine_failures` lists each one (`cli/claude: exited with code 2`), also when another engine
  answered, and the `decide` trace step says `handed over to copilot after …`. One crashed CLI no longer
  costs you the decision.
- **Shown where you look.** The UI's verdict card names the engine that answered (`CLI agent
  (subscription) · copilot`) and adds an **Answered by copilot after:** note listing each spent plan and
  failed engine. `verdict evaluate` prints `provider=cli/copilot` and one `engine: …` line per event.
- **Never a silent fallback** to the offline model for a spent plan or for malformed output, whatever
  `allow_fallback` says. `allow_fallback` decides what happens when every allowed engine crashed or timed
  out; the escalation reason then lists each engine's failure.

### Limits as data: `usage.limit_reached`

Every limit that kept a model from answering is listed, on every provider, also when another engine or the
fallback answered:

| Field | Meaning |
| --- | --- |
| `provider`, `engine`, `model` | Whose limit: `cli` + `claude`, or `google` + its model, … |
| `kind` | `usage_limit` (a plan window), `rate_limit` (a 429 that failed the call after its retries), `budget` (`DAILY_BUDGET_USD` spent) |
| `resets_at` | UTC time the limit resets, when the CLI or provider said so (the budget: next UTC midnight); `null` when unknown |
| `retry_after_s` | The provider's own retry hint, when it gave one |
| `message` | verdict-agent's label; never the CLI's raw output |

```json
"usage": {
  "provider": "cli", "engine": "copilot", "billing": "subscription",
  "limit_reached": [
    {"provider": "cli", "engine": "claude", "model": null, "kind": "usage_limit",
     "resets_at": "2026-12-21T14:00:00Z", "retry_after_s": null,
     "message": "cli/claude: the subscription's usage limit is reached (resets 3pm (Europe/Warsaw))"}
  ]
}
```

A runner keeps a pause list instead of parsing `escalation_reason`:

```python
paused: dict[str, datetime] = {}  # engine -> until


def allowed_engines(configured: list[str]) -> list[str]:
    now = datetime.now(UTC)
    return [e for e in configured if paused.get(e, now) <= now]


verdict = client.post("/api/v1/verdicts", json={**ctx, "allowed_engines": allowed_engines(ENGINES)}).json()
for hit in verdict["usage"]["limit_reached"]:
    if hit["kind"] == "usage_limit" and hit["engine"]:
        # Unknown reset time: back off for a fixed window rather than retrying at once.
        until = hit["resets_at"] or (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        paused[hit["engine"]] = datetime.fromisoformat(until)
```

A clock time without a zone ("resets 3pm") is the CLI machine's local time, which the server cannot know,
so `resets_at` stays `null` there; the limit is still listed.

### Recursion guard

A CLI engine is your own coding agent, so it can load your hooks, skills and MCP servers. If verdict-agent
is one of them, a verdict could start another verdict. Two layers stop that
([ADR-A32](/verdict-agent/architecture/decisions/)):

- **Engine flags.** Claude Code runs with no tools, no MCP servers, no skills and
  `--settings {"disableAllHooks":true}`. Copilot CLI runs with shell and write tools denied and
  `--disable-mcp-server verdict --disable-mcp-server verdict-agent`. These flags are added even when you
  replace an engine's `args`.
- **`VERDICT_ENGINE_CALL=1`.** Every engine process gets this variable, and whatever it starts inherits it:
  hook commands, stdio MCP servers, shell commands. `verdict evaluate`, `verdict feedback` and the MCP tools
  `request_verdict` and `record_feedback` refuse when it is set (exit 3, or a tool error) and send nothing.
  `search_knowledge` and `list_scopes` still work: they run no model.

Register the MCP server as `verdict-agent` (as in the
[coding-agents guide](/verdict-agent/guides/coding-agents/)); the older name `verdict` is covered too. Copilot
then does not start it at all.

## Picking a model for production use

- Use an API provider with a spend limit set in the provider's console, and keep `DAILY_BUDGET_USD` as the
  second line of defence.
- Run the [live evals](/verdict-agent/architecture/quality-gate/) against the exact model before relying on
  it; pin `ANTHROPIC_MODEL` / `GOOGLE_MODEL` to a version rather than a moving alias.
- Start in [shadow mode](/verdict-agent/guides/ci/#rollout-shadow-mode-first) and measure agreement before
  letting verdicts act on their own.

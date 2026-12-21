---
title: Model providers
description: API models, coding-agent CLIs on a subscription, the offline heuristic, the fallback chain and the budget cap.
---

The operator picks the model with `LLM_PROVIDER`. Callers do not need to know which one runs: every
verdict says who answered in `usage.provider`, `usage.model`, `usage.billing` and `usage.engine`.

| `LLM_PROVIDER` | Billing | Notes |
| --- | --- | --- |
| `anthropic` | `api` | Claude Sonnet, with Haiku as the fallback model. Counts against `DAILY_BUDGET_USD` |
| `google` | `api` | Gemini; a free tier is available |
| `cli` | `subscription` | A coding-agent CLI on your plan: `claude`, `gemini`, `copilot`, `codex` |
| `heuristic` (default) | `none` | Offline and deterministic; may only escalate unless `HEURISTIC_MAY_RESOLVE=true` |

## Reliability: retries, fallbacks, deadlines

Every call has a timeout (`LLM_TIMEOUT_S`) and each stage a wall-clock deadline (`LLM_DEADLINE_S`). On a
timeout, a 429, a 5xx (529 included) or a connection error the chain is:

1. bounded retries (`LLM_MAX_RETRIES`, 2) after the provider's own hint (`Retry-After`, Gemini's
   "retry in 17s") or exponential backoff with jitter, each wait capped by `LLM_RETRY_MAX_WAIT_S`.
   A retry starts only if it can finish before the stage deadline; a 4xx client error is not retried;
2. the fallback model (`ANTHROPIC_FALLBACK_MODEL` for Anthropic);
3. the fallback provider (`FALLBACK_PROVIDER`, the heuristic by default).

The heuristic matches phrases and does not understand code, so by default it may only escalate: an outage
never turns into an approval. A request with `"allow_fallback": false` escalates instead of using any
fallback.

## The daily budget

`DAILY_BUDGET_USD` (default 2) caps metered API spend per UTC day. When it is reached, verdicts are
answered by the offline heuristic, which escalates, until midnight UTC. Calls billed to a subscription
(`billing: subscription`) add nothing to it: `cost_usd` is 0 and the plan pays.

## Coding-agent CLIs on a subscription

No API key, but a Claude, Copilot, Gemini or ChatGPT plan? `LLM_PROVIDER=cli` runs the decision through
your logged-in coding-agent CLI:

```dotenv
LLM_PROVIDER=cli
CLI_ENGINES=claude,gemini            # preference order; the first one installed (and allowed) answers
CLI_TIMEOUT_S=180                    # one CLI run; the process tree is killed when it expires
CLI_DEADLINE_S=360                   # the decide stage, including one retry
CLI_ENGINE_SETTINGS__CLAUDE__MODEL=sonnet
CLI_ENGINE_SETTINGS__CLAUDE__EFFORT=low
```

- The CLI must be installed and logged in for the user verdict-agent runs as.
- A CLI gets its knowledge-base context up front (no tool-calling investigate step) and must return one
  JSON verdict. A reply that is not valid is retried once, then escalated as malformed output.
- **Keep client timeouts above `CLI_DEADLINE_S`.** The `verdict` CLI and the MCP server wait 400 s by
  default; set `--max-time` in curl accordingly.

### Shared plan limits

An agent runner and a verdict-agent on `LLM_PROVIDER=cli` usually draw on the same subscription windows
(the 5-hour and weekly limits of a Claude plan, Copilot's session limits). The caller knows which windows
it still needs, so the contract is:

- **Caller → verdict-agent:** `allowed_engines` lists the engines this verdict may use, for example the
  ones whose window still has room. Empty: any configured engine. API providers ignore it.
- **verdict-agent → caller:** `usage.engine` says which engine (and window) answered. When no allowed engine
  is available, or the engine reports an exhausted plan, the verdict is ESCALATED and says why, for example
  `cli/claude: the subscription's usage limit is reached (resets at 2026-01-01T00:00Z)`.
- **Never a silent fallback** in those cases, whatever `allow_fallback` says. `allow_fallback` still decides
  what happens when the CLI times out or crashes.

## Picking a model for production use

- Use an API provider with a spend limit set in the provider's console, and keep `DAILY_BUDGET_USD` as the
  second line of defence.
- Run the [live evals](/verdict-agent/architecture/quality-gate/) against the exact model before relying on
  it; pin `ANTHROPIC_MODEL` / `GOOGLE_MODEL` to a version rather than a moving alias.
- Start in [shadow mode](/verdict-agent/guides/ci/#rollout-shadow-mode-first) and measure agreement before
  letting verdicts act on their own.

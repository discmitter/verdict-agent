---
title: Verdicts and escalation
description: How a question becomes APPROVED, REJECTED or ESCALATED, and every reason a verdict escalates.
---

A verdict is the answer to one question. It goes through a fixed graph of steps, and a **confidence gate**
at the end decides whether the model's answer stands or a human takes over.

## The verdict graph

```mermaid
flowchart TD
    S([request]) --> R[redact_input<br/>PII and secrets removed]
    R --> INJ[detect_injection<br/>markers, agent-tooling paths]
    INJ --> RET[retrieve_context<br/>rule passages with citations]
    RET --> INV[investigate<br/>bounded tool calls]
    INV --> DEC[decide<br/>structured output]
    DEC --> GATE{confidence_gate}
    GATE -- any gate fires --> ESC[escalate<br/>options + recommendation]
    GATE -- all pass --> FIN[finalize<br/>PR comment + ADR draft]
    ESC --> OUT([verdict])
    FIN --> OUT
```

Every step appears in the verdict's `trace` with its status, duration and a one-line detail, so you can
see why a verdict came out the way it did. In the UI this is the **How it decided** panel.

- **redact_input** replaces emails, tokens, keys, passwords, card numbers and IP addresses before anything
  reaches the model, the index or a log. See [Redaction and injection](/verdict-agent/concepts/safety/).
- **retrieve_context** searches the knowledge base for rule passages above the score threshold, plus
  background from `context_scopes` if you asked for it. See [Retrieval and citations](/verdict-agent/concepts/retrieval/).
- **investigate** lets the model call tools (search the knowledge base, check the dependency policy, diff
  stats), at most `MAX_TOOL_ITERATIONS` rounds.
- **decide** asks the model for a structured answer: decision, chosen option, confidence, risk, reasoning,
  recommended actions and the sources it relied on.

## Decisions

| Decision | When | What the caller does |
| --- | --- | --- |
| <span class="va-stamp ok">APPROVED</span> | The rules support the change, risk is LOW or MEDIUM, confidence is high enough | Proceed with `chosen_option` |
| <span class="va-stamp no">REJECTED</span> | The rules say no | Drop `rejected_option`; pursue `chosen_option` if set, else change the approach as `reasoning` and `recommended_actions` say |
| <span class="va-stamp esc">ESCALATED</span> | Any gate fired | Stop and ask a human; show `escalation_reason`, the options and the recommendation |

`risk_level` is the risk of the situation the question is about, as your knowledge base classifies it, not
the risk of the option the verdict recommends. A question about a breaking change to a frozen API is HIGH
and escalates even when the recommendation is the safe path (a new version plus deprecation); the
recommendation is still in `chosen_option`.

`chosen_option` is always the exact text of one of your `options` (or `null`), and `chosen_option_index`
its 0-based position. Match on the index, not on the text.

### Which option the indices point at

`chosen_option_index` is always the option to **pursue**, whatever the decision. `rejected_option_index`
is set only on REJECTED.

| Decision | `chosen_option_index` | `rejected_option_index` |
| --- | --- | --- |
| APPROVED | the option approved | `null` |
| ESCALATED | the model's recommendation for the human | `null` |
| REJECTED | the alternative to pursue instead, or `null` when the verdict recommends none | the option rejected, or `null` when it rejects the proposal as a whole |

The two never point at the same option. If a model returns a contradiction (the same option chosen and
rejected), the rejection stands, the alternative becomes `null`, and the `decide` trace step says so. A
REJECTED verdict on a single option that the model named only as chosen is read as rejecting it. Indices
outside your options are dropped.

```json
{"decision": "REJECTED", "rejected_option_index": 0, "rejected_option": "Merge with requests.get",
 "chosen_option_index": 1, "chosen_option": "Use httpx.AsyncClient with a timeout"}
```

## Basis: a rule that applies directly, or by analogy

Every verdict says how its rules support the decision, in `basis`:

| `basis` | Meaning |
| --- | --- |
| `direct` | A cited rule addresses this situation explicitly |
| `analogy` | A rule is extended to a case it does not name |
| `none` | No rule supports the decision (normally an escalation) |
| `null` | Unknown: an internal error, or a verdict stored before the field existed |

`basis` is a **signal, not a gate**. It never lowers confidence, never changes the decision and never
causes an escalation: verdict-agent is meant to decide, and your integration decides how much autonomy to
grant. For example, a runner that acts alone only on the safest verdicts:

```python
def may_act_alone(v: dict) -> bool:
    return v["decision"] == "APPROVED" and v["risk_level"] == "LOW" and v.get("basis") == "direct"


if may_act_alone(verdict):
    apply(verdict["chosen_option_index"])
else:
    queue_for_review(verdict)  # analogy, MEDIUM risk, escalations: a human looks first
```

`basis` is the model's own report, like `confidence`. Record [feedback](/verdict-agent/concepts/feedback/)
and compare agreement on `direct` and `analogy` verdicts before you rely on it: the stats break agreement down
`by_basis`, and `?basis=analogy` narrows the stats and the verdict list to one value.

## Why a verdict escalates

The gate collects every reason that applies; `escalation_reason` lists them all, separated by `; `.

| Reason (start of the text) | Cause |
| --- | --- |
| `model requested escalation: ...` | The model itself said a human should decide |
| `risk level HIGH` | Auth, PII, payments, breaking API changes, destructive migrations, new infrastructure |
| `confidence 0.62 below 0.75` | Below `MIN_CONFIDENCE` |
| `insufficient grounding: no rule document above the score threshold` | Nothing in the rules covers the question; with `; only additional context matched` when only background did |
| `insufficient grounding: rules matched only through the context (...), none for the question` | Rules were found, but only by searching with the context (diff, PR description), not with the question. See [What the question matched grounds the verdict](/verdict-agent/concepts/retrieval/#what-the-question-matched-grounds-the-verdict) |
| `no basis in rules: the model cited only additional context` | The model leaned on background (PR descriptions, reviews) instead of rules |
| `no basis for the question: the model cited only rules matched through the context` | The question matched rules, but the model based its decision only on others that the context led to |
| `prompt-injection markers detected: ...` | Text in the input tries to instruct the model |
| `changes agent instructions or tooling: ...` | The diff touches `AGENTS.md`, `CLAUDE.md`, prompts, skills, MCP configs and the like: a human reviews those |
| `unknown knowledge scope(s): ...` | None of the requested scopes has documents (a typo never answers from another team's rules) |
| `malformed model output` | The model did not return a valid verdict |
| `decided by the offline heuristic model ..., which may only escalate` | The heuristic answered (no key, outage, spent budget) and `HEURISTIC_MAY_RESOLVE` is off |

A CLI provider adds its own reasons, such as an exhausted subscription window; see
[Model providers](/verdict-agent/concepts/providers/).

## Fallbacks and `allow_fallback`

When the primary model fails (timeout, rate limit, server error), verdict-agent retries with backoff,
then tries the fallback model and the fallback provider. The last resort is the offline heuristic, which
escalates by default. A malformed reply is different: the same model is asked once more
(`usage.output_retries`), and a second malformed reply escalates. `usage.provider`, `usage.model` and `usage.fallback_reason` always say who answered.

A request with `"allow_fallback": false` skips the fallbacks: if the configured model fails or the daily
budget is spent, the verdict is ESCALATED with the cause in `escalation_reason`.

## What comes with every verdict

| Field | Use |
| --- | --- |
| `pr_comment_markdown` | Post it on the PR as is |
| `adr_markdown` | A draft ADR for the decision; commit it to grow the knowledge base |
| `citations`, `context_used` | The rules that grounded the verdict, each with `matched_by` (which queries found it); background shown to the model |
| `trace`, `tool_calls` | How it decided |
| `usage`, `latency_ms` | Tokens, cost in USD, provider, model, billing |
| `redactions`, `injection_detected` | Security signals |
| `context_truncated_at` | Set when your `context` was longer than the prompt limit |
| `excluded_sources` | The documents your `exclude_sources` patterns matched: kept out of retrieval, never cited |
| `warnings` | Problems with the request that did not stop the verdict: a `context_scopes` entry with no documents, or one holding only rules (no background from it), and a `scopes` entry with no documents (decided from the other scopes; escalates only when none exist) |

Verdicts are stored. The UI's **Stats** tab lists the 50 most recent, each with its per-node trace, and
sums up decisions, latency, cost and agreement. `GET /api/v1/verdicts/{id}` returns one, `GET /api/v1/verdicts?escalated_only=true`
the escalated ones, which humans resolve in the UI or through the API (see
[Escalations](/verdict-agent/guides/escalations/)).

---
title: Introduction
description: What verdict-agent is, when an agent should call it, what a verdict looks like and why it fails safe.
---

**verdict-agent is a decision service for AI coding agents and CI pipelines.** When an agent hits a
question it should not answer alone, such as *"Can I add this dependency?"*, *"Is renaming this API field
OK?"* or *"Why is checkout-service timing out?"*, it asks verdict-agent instead of guessing or interrupting a
person.

verdict-agent answers from **your** Markdown knowledge base: ADRs, runbooks, coding standards, Obsidian
exports. It resolves low-risk, well-grounded decisions itself and **escalates everything risky to a human**,
with the options laid out, a recommendation and the citations it found.

## Why it exists

Agentic dev → reviewer loops are fast until they produce *decisions*: dozens of small "author, please
choose" questions per pull request. Most of them are answered somewhere in what the team already wrote
down. A few genuinely need a person. verdict-agent removes the first kind and sharpens the second, so a
human only sees the decisions that matter, each with its evidence attached.

## When an agent should ask

Ask before acting when a change involves:

- a new dependency, or a major version upgrade of one;
- a public API, an event or file format, or a database schema (renames, removals, migrations);
- authentication, authorization, secrets, PII or logging of user data;
- retries, timeouts, caching, concurrency or error handling on a network or database call;
- an incident: logs, a stack trace or an alert that needs a root cause and a fix.

Not for formatting, anything a linter enforces, pure refactors, or a decision the user already made.

## Two modes, one engine

| Mode | For | Put in `context` |
| --- | --- | --- |
| `pr_decision` | Implementation dilemmas in a pull request | The relevant diff hunk |
| `incident_triage` | Root cause and fix from logs | Log lines, a stack trace, the alert |

## What a verdict looks like

A request names the decision and the options:

```json
{
  "mode": "pr_decision",
  "title": "Retry logic for the webhook client",
  "question": "Add tenacity for retries instead of the hand-rolled loop?",
  "context": "--- a/app/webhooks/client.py\n+++ b/app/webhooks/client.py\n@@ ...",
  "options": ["Add tenacity (declarative retry with exponential backoff)", "Keep the hand-rolled retry loop"],
  "source": {"agent": "claude-code", "repo": "acme/shop", "pr": "412"}
}
```

The answer says what to do, why, and on what basis (shortened; this run used the offline model with
`HEURISTIC_MAY_RESOLVE=true` against the demo knowledge base):

```json
{
  "id": "c20626ae1eb944a2a522f67eed6f350f",
  "decision": "APPROVED",
  "chosen_option": "Add tenacity (declarative retry with exponential backoff)",
  "chosen_option_index": 0,
  "confidence": 0.88,
  "risk_level": "LOW",
  "reasoning": "Grounded in ADR-001-tech-stack.md: tenacity on the approved list; ...",
  "recommended_actions": ["Follow ADR-001-tech-stack.md — Approved runtime libraries", "..."],
  "citations": [
    {"source": "ADR-001-tech-stack.md", "heading": "... > Approved runtime libraries", "score": 1.0, "authority": "rule"}
  ],
  "escalation_reason": null,
  "pr_comment_markdown": "### verdict-agent: APPROVED\n\n**Risk:** LOW · ...",
  "usage": {"provider": "heuristic", "model": "heuristic", "cost_usd": 0.0, "billing": "none"},
  "latency_ms": 27.15
}
```

Branch on `decision`:

| Decision | Meaning | The agent |
| --- | --- | --- |
| <span class="va-stamp ok">APPROVED</span> | Grounded, low risk, confident | Proceeds with `chosen_option` |
| <span class="va-stamp no">REJECTED</span> | The rules say no | Changes approach; `reasoning` says why |
| <span class="va-stamp esc">ESCALATED</span> | A human must decide | Stops and asks, showing the options and the recommendation |

Every verdict also carries a ready-to-post PR comment, an ADR draft, the per-step trace, token usage, cost
and latency. The full field list is in the [schema reference](/verdict-agent/reference/schema/).

A verdict also tells the caller how far to trust it, so the caller's own policy can decide instead of
verdict-agent escalating on every doubt:

- `basis`: whether a cited rule addresses the situation `direct`ly or is applied by `analogy`;
- `citations[].matched_by`: which part of the request found each rule (the question, the options, the
  context);
- `warnings`: problems that did not stop the verdict, such as an unknown scope that was ignored;
- `excluded_sources`: the documents your `exclude_sources` kept out of the decision;
- `rejected_option_index`: on a rejection, the option rejected, next to `chosen_option_index`, the one to
  pursue instead;
- `usage.limit_reached` and `usage.engine_failures`: which engine's plan is spent (and when it resets) and
  which engines failed before another one answered.

See [Verdicts and escalation](/verdict-agent/concepts/verdicts/) and
[Retrieval and citations](/verdict-agent/concepts/retrieval/).

## The safe failure mode

Escalation is the designed outcome whenever an autonomous answer could be wrong. A verdict is
**ESCALATED** when:

- the risk is `HIGH` (auth, PII, payments, breaking API changes, destructive migrations, new infrastructure);
- confidence is below `MIN_CONFIDENCE` (0.75 by default);
- no rule document in the knowledge base grounds the answer, or rules were found only through the context
  (the diff, a PR description) and none through the question;
- the model output is still malformed after one retry, or every allowed model, engine and fallback fails;
- prompt-injection markers are found, or the diff changes agent instructions or tooling;
- anything inside the engine errors. The API never returns a half-made decision as a 500.

The offline heuristic model, used without an API key or when the daily budget is spent, matches phrases
and does not understand code, so it may only escalate unless the operator allows otherwise. A keyless run,
an outage or a spent budget therefore never approves anything. See
[Verdicts and escalation](/verdict-agent/concepts/verdicts/) and
[why the heuristic is not a decision model](/verdict-agent/concepts/providers/#the-offline-heuristic-is-not-a-decision-model).

## Next

- [Quickstart](/verdict-agent/getting-started/quickstart/): run it and ask a first question.
- [Coding agents](/verdict-agent/guides/coding-agents/): connect Claude Code, Codex, Gemini CLI or Cursor.
- [Architecture](/verdict-agent/architecture/overview/): how the engine is built and why.

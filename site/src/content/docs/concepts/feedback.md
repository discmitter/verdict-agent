---
title: Feedback and agreement
description: Record whether the human decided the way the verdict said, and measure agreement before trusting verdicts.
---

A verdict is only as good as its agreement with the people who would otherwise decide. verdict-agent
records that agreement without touching the knowledge base.

## Record feedback

When a human decides on a verdict (after an escalation, or when they overrule an approval or rejection),
send the outcome:

```bash
curl -sS -X POST "$VERDICT_URL/api/v1/verdicts/$VERDICT_ID/feedback" \
  -H "X-API-Key: $VERDICT_API_KEY" -H "Content-Type: application/json" \
  --data '{"outcome": "override", "chosen_option_index": 1, "note": "keep v1 frozen until Q3"}'
```

| Field | Meaning |
| --- | --- |
| `outcome` | `agree`: the human decided as the verdict said (for ESCALATED: as its recommendation). `override`: differently |
| `chosen_option_index` | Optional. What the human chose, as a **0-based** index into the request's `options` |
| `note` | Optional, up to 4,000 characters, PII-redacted before it is stored |
| `given_by` | Optional, for the audit trail (default `human`) |

The same from the CLI and MCP:

```bash
verdict feedback "$VERDICT_ID" override --option 1 --note "kept v1" --url "$VERDICT_URL"
```

The MCP tool is `record_feedback`; the [Agent Skill](/verdict-agent/guides/coding-agents/#agent-skill)
tells agents to call it when the user decides.

- **Latest wins.** Sending feedback again replaces the previous one, so a retry is harmless. There is no
  history.
- The PR comment numbers options from 1 for people; option "1." there is index `0` here.
- Feedback and `resolve` are independent: `resolve` writes a ruling back as an ADR, feedback only counts.
  Send both if you want both.

## Measure agreement

The UI's **Stats** tab shows the agreement rate overall, per decision, per risk level and per
[`basis`](/verdict-agent/concepts/verdicts/) (with how to record feedback while there is none). Over the API,
`GET /api/v1/verdicts/stats` returns the same numbers:

```json
{
  "overall": {"verdicts": 120, "agree": 70, "override": 10, "without_feedback": 40, "agreement_rate": 0.875},
  "by_decision": {"APPROVED": {"verdicts": 60, "agree": 45, "...": "..."}, "REJECTED": {}, "ESCALATED": {}},
  "by_risk_level": {"LOW": {}, "MEDIUM": {}, "HIGH": {}},
  "by_basis": {"direct": {}, "analogy": {}, "none": {}, "unknown": {}}
}
```

`by_basis` groups verdicts by how their rules support the decision: `direct`, `analogy` or `none`.
`unknown` holds verdicts without a basis (an internal error, or stored before the field existed). Compare
agreement on `direct` and `analogy` before you let an integration act alone on either.

### Filter by agent, scope, basis and time

Manual tests and a runner's real questions land in the same database, so measure them apart. The stats and
the verdict list take the same filters, and every given one must match:

| Parameter | Matches |
| --- | --- |
| `agent` | the request's `source.agent`, e.g. `backlog-runner` |
| `scope` | a knowledge scope the verdict searched |
| `mode` | `pr_decision` or `incident_triage` |
| `provider` | `usage.provider`, e.g. `cli`, `google`, `heuristic` |
| `basis` | `direct`, `analogy` or `none`; verdicts without a basis never match |
| `since`, `until` | created at or after / before (ISO 8601; a time without an offset is UTC) |

```bash
curl -s -H "X-API-Key: $KEY"   "http://127.0.0.1:7860/api/v1/verdicts/stats?agent=backlog-runner&since=2026-12-01T00:00:00Z"
```

Set `source.agent` on every request your integration sends, or its verdicts cannot be told apart.
Verdicts stored before `source` was recorded have no agent: they match only when `agent` is not given.
```bash
curl -s -H "X-API-Key: $KEY"   "http://127.0.0.1:7860/api/v1/verdicts/stats?agent=backlog-runner&basis=analogy"
```

The **Stats** tab has the same filter as three dropdowns: the agents seen so far, a period (last 24 hours,
7 days, 30 days) and the basis.

`agreement_rate` is `agree / (agree + override)`, and `null` while a group has no feedback. Look hardest at
overrides of APPROVED verdicts: those are false approvals. Add each disagreement to the golden dataset so the
[quality gate](/verdict-agent/architecture/quality-gate/) catches it next time.

This is the measurement behind a [shadow-mode rollout](/verdict-agent/guides/ci/#rollout-shadow-mode-first).

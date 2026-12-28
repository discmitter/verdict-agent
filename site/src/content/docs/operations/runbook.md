---
title: Operating verdict-agent
description: Health checks, the numbers to watch, the common incidents and how to roll back. The full runbook lives in the repository.
---

This page is the short version. The full handover runbook, with ownership, every incident procedure and
secret rotation, is [`docs/RUNBOOK.md`](https://github.com/discmitter/verdict-agent/blob/main/docs/RUNBOOK.md).

## Health

```bash
curl -s "$VERDICT_URL/healthz"
# {"status": "ok", "version": "...", "provider": "anthropic", "documents": 8, "telemetry": {...}}
```

`status` is `ok`, `starting` (indexing after a start; the API answers 503 with `Retry-After`) or `degraded`
(the engine is unavailable; HTTP 503). `/healthz` is the liveness check and stays `200` while starting.
To know whether a replica can take traffic, ask `/readyz`: `200` with `{"status": "ok"}` once the engine is
ready, `503` while it starts or is degraded. The deploy workflows smoke-test a new revision on `/readyz`.

Logs are structured JSON on stderr, one line per event, correlated by `verdict_id`.

## What to watch

The UI's **Stats** tab shows most of these at a glance over the last 1,000 verdicts: decisions and the
escalation rate, p50/p95 latency, metered cost, the models that answered and offline fallbacks, agreement
with humans from recorded feedback (overall, per decision, per risk level), and the 50 most recent verdicts,
each opening its per-node trace. It is read-only and shows only what a stored verdict holds, which is
already PII-redacted. Over the API: `GET /api/v1/verdicts` (newest first; `escalated_only`, `limit`),
`GET /api/v1/verdicts/{id}` and `GET /api/v1/verdicts/stats`.

| Signal | Healthy | Where |
| --- | --- | --- |
| Escalation rate | 20-50% in a pilot | Stats tab; `GET /api/v1/verdicts?escalated_only=true` vs. all verdicts |
| Agreement with humans | > 95% on APPROVED/REJECTED; no overridden LOW-risk approval | Stats tab; `GET /api/v1/verdicts/stats` |
| Verdict latency p95 | < 20 s with an API model | Stats tab; `latency_ms`; tracing backend |
| Cost per verdict | < $0.05 on average; daily spend ≤ `DAILY_BUDGET_USD` | Stats tab; `usage.cost_usd` |
| Fallback rate | < 20% per hour | Stats tab (offline fallbacks); `usage.fallback_reason`, `usage.provider` |

An escalation rate near 100% means the service adds nothing: check the provider, the budget and the
knowledge base. Near 0% is a safety smell: check the live eval report.

## Common incidents

| Symptom | Likely cause | First response |
| --- | --- | --- |
| Verdicts answered by `claude-haiku-...` or `heuristic` | Provider rate limit (429) or overload (529) | Nothing breaks: retries and fallbacks take over. If it persists, check the provider status and your tier |
| All verdicts escalate, `provider=heuristic` | Daily budget reached | Expected protection until 00:00 UTC. Raise `DAILY_BUDGET_USD` only if the spend is legitimate |
| Escalations with "usage limit is reached" | A CLI provider's subscription window is spent | Wait for the reset, or list a second engine in `CLI_ENGINES` |
| "malformed model output" spikes | A CLI or model update changed its output | Pin or roll back the CLI or model |
| `cli/gemini: exited with code …` on a Google AI plan | Gemini CLI stopped serving free, Pro and Ultra plans on 2026-06-18 | Sign in once with `agy` and use the `antigravity` engine instead of `gemini` |
| Calls take about 2 s longer than `latency_ms` (Windows) | Client uses `localhost` | Use `http://127.0.0.1:7860` |
| Uploaded documents gone after a restart | Ephemeral disk | Re-ingest; use `QDRANT_URL` and commit ADRs to the knowledge base |
| Unexpected approvals | Safety incident | Set `MIN_CONFIDENCE=0.95` or switch callers to shadow mode; add the case to the golden set |

## Rollback

Deploys are blue/green and the previous revision stays active:

```bash
az containerapp ingress traffic set -n <app> -g <rg> --revision-weight <previous-revision>=100
```

Then fix forward: `git revert` the bad commit in a PR; on merge the deploy ships the reverted image after
approval.

## Re-indexing

Re-indexing is incremental: only new or changed documents are embedded.

- Changed files in the image's `knowledge/`: deploy; the new revision re-seeds on start.
- `KNOWLEDGE_DIR` updated in place: `verdict reindex --prune --url "$VERDICT_URL"`.
- After changing `KNOWLEDGE_CONTEXT_SCOPES` or `EMBEDDING_MODEL`: re-index (a new embedding model builds a
  new collection; the old one stays for an instant switch back).

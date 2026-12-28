---
title: REST API overview
description: Authentication, idempotency, startup, rate limits and errors, with the endpoint map. Every operation is documented in the API reference.
---

The API lives under `/api/v1`. Every operation, with request and response schemas and code samples, is in
the generated [API reference](/verdict-agent/reference/api/); a running instance also serves Swagger UI at
`/docs`.

## Endpoints

| Method and path | Does |
| --- | --- |
| `POST /api/v1/verdicts` | Ask for a verdict (`Idempotency-Key` supported) |
| `GET /api/v1/verdicts` | List stored verdicts; `?escalated_only=true` for escalations; filters `agent`, `scope`, `mode`, `provider`, `since`, `until` |
| `GET /api/v1/verdicts/{id}` | One verdict |
| `GET /api/v1/verdicts/stats` | Agreement statistics from feedback; the same filters as the list |
| `POST /api/v1/verdicts/{id}/resolve` | Record a human ruling on an ESCALATED verdict (and write it back as an ADR) |
| `POST /api/v1/verdicts/{id}/feedback` | Record whether the human agreed |
| `POST /api/v1/knowledge` | Upload Markdown files (optional `scope` form field) |
| `POST /api/v1/knowledge/reindex?prune=true` | Incremental re-index of the server's `KNOWLEDGE_DIR` |
| `GET /api/v1/knowledge` | Documents with scope and authority |
| `GET /api/v1/knowledge/scopes` | Scopes with document counts |
| `GET /api/v1/knowledge/search?q=...&scope=...` | What a query retrieves (retrieval inspector) |
| `GET /api/v1/config` | Provider, CLI engines, deadlines, limits and the client timeout this server needs. Served while the engine starts |
| `GET /healthz` | Liveness, provider, document count, telemetry status. `200` while the engine starts. No key needed |
| `GET /readyz` | Readiness: `200` only once the engine is ready, `503` while it starts or after it failed. No key needed |

## Authentication

Send `X-API-Key: <key>` with every `/api/v1` call. Keys are listed on the server in `VERDICT_API_KEYS`
(comma-separated) and compared in constant time. With no keys configured, every call except `/healthz`
and `/readyz` returns `401`: the API fails closed.

## Idempotency

`POST /api/v1/verdicts` honours `Idempotency-Key`. Derive it from something stable, such as the PR number
plus a hash of the question.

- A retry with the same key and body returns the stored verdict with `Idempotency-Replayed: true` and never
  runs the agent or spends tokens twice. The same key with a different body returns `422`.
- Keys are per API key and kept for `IDEMPOTENCY_TTL_S` (24 h) from the first successful run.
- Keys are stored in the verdicts database, so a replay works after a restart as long as `DATA_DIR`
  survives it.
- Duplicates sent at the same time run the agent once; the others wait and get the replay. Several replicas
  behind a load balancer do not share keys.
- A failed request (5xx, timeout, client disconnect) does not claim the key: retry with the same key. A
  duplicate that was waiting on a disconnected original gets `409`; retry it.

## While the service starts

Right after a start (or a scale-from-zero) the service indexes its knowledge base for about 20-60 s.
Meanwhile every `/api/v1` call except `GET /api/v1/config` returns `503` at once with a `Retry-After` header and
`{"detail": "Engine is starting ..."}`, `/healthz` reports `"status": "starting"` with `200`, and `/readyz`
answers `503` with `{"status": "starting"}` and `Retry-After`. Wait `Retry-After` seconds and retry (a `503`
never claims an `Idempotency-Key`).

## Liveness and readiness

Point a load balancer or orchestrator at both probes, for different questions:

| Probe | Answers | `200` | `503` |
| --- | --- | --- | --- |
| `GET /healthz` | Is the process up? (liveness) | `ok`, `starting` | `degraded`: the engine failed to build |
| `GET /readyz` | Can it take traffic? (readiness) | `ok` | `starting` (with `Retry-After`), `degraded` |

Both are public and cheap: `starting` answers at once, otherwise the engine is asked for its document list.
A liveness probe on `/readyz` would restart a replica whose knowledge base is still being indexed, so keep
liveness on `/healthz`. `/readyz` returns only `{"status": ...}`; the details are in `/healthz`.

## Rate limits

`RATE_LIMIT_PER_MINUTE` (default 20) per API key, or per client IP without a valid key. Over the limit:
`429` with `Retry-After`. Behind a reverse proxy set `TRUSTED_PROXY_HOPS` so the real client IP is used.

## Errors

| Status | When |
| --- | --- |
| `401` | Missing or unknown `X-API-Key` |
| `404` | Unknown verdict id |
| `409` | Reindex without a `KNOWLEDGE_DIR`; an idempotent duplicate whose original disconnected |
| `422` | Invalid body (sizes, types, an option index out of range), an `allowed_engines` that names none of the server's CLI engines, or an `Idempotency-Key` reused with a different body |
| `429` | Rate limit |
| `503` | Starting (`Retry-After`), or the engine is unavailable |

A failure inside the verdict graph is not an HTTP error: it is an ESCALATED verdict with the cause in
`escalation_reason`.

## Timeouts

A verdict can take minutes with a slow provider. Keep your client's timeout above the server's slowest stage
(`CLI_DEADLINE_S`, 360 s by default, for CLI providers): `curl --max-time 400`,
`httpx.Timeout(400, connect=10)`. The server says how long exactly in `GET /api/v1/config`
(`recommended_client_timeout_s`); see below.

## Validate your client against the server

`GET /api/v1/config` returns what a client needs to check itself, read from the server's settings (never
secrets, behind the API key, and answered while the engine is still starting):

```bash
curl -s -H "X-API-Key: $VERDICT_API_KEY" $URL/api/v1/config | jq '{provider, cli_engines, cli_deadline_s, recommended_client_timeout_s}'
```

```json
{
  "provider": "cli",
  "cli_engines": [{"name": "claude", "model": "opus", "timeout_s": 180}, {"name": "copilot", "model": null, "timeout_s": 180}],
  "cli_deadline_s": 360,
  "recommended_client_timeout_s": 390
}
```

Check it once when your runner starts:

- **Timeout:** your HTTP read timeout should be at least `recommended_client_timeout_s` (the server's worst
  case, `worst_case_verdict_s`, plus a margin for the network). A shorter one can cut off a verdict the
  server is still allowed to finish.
- **Engines:** `allowed_engines` should name at least one engine from `cli_engines`. A request that names
  none of them is answered with `422` and the reason: it can never be served, and a configuration error is
  not a decision. An engine that is configured but not installed, or whose plan is spent, is a runtime
  state and still produces an ESCALATED verdict that says why. API providers ignore `allowed_engines`.
- **Limits:** `prompt_context_chars` is how much of `context` the model reads; `max_context_chars` the most
  a request may carry. `min_confidence`, `embedding_min_score` and `max_citations` explain the gates.

The `verdict` CLI (`--url`) and the remote MCP server (`verdict mcp --url`) do this themselves: they warn
on stderr when their timeout is below the recommended one, and stop before sending a request whose
`allowed_engines` the server cannot serve. Against an older server without `/config` they skip the checks.

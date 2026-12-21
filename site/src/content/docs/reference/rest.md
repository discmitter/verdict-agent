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
| `GET /api/v1/verdicts` | List stored verdicts; `?escalated_only=true` for escalations |
| `GET /api/v1/verdicts/{id}` | One verdict |
| `GET /api/v1/verdicts/stats` | Agreement statistics from feedback |
| `POST /api/v1/verdicts/{id}/resolve` | Record a human ruling on an ESCALATED verdict (and write it back as an ADR) |
| `POST /api/v1/verdicts/{id}/feedback` | Record whether the human agreed |
| `POST /api/v1/knowledge` | Upload Markdown files (optional `scope` form field) |
| `POST /api/v1/knowledge/reindex?prune=true` | Incremental re-index of the server's `KNOWLEDGE_DIR` |
| `GET /api/v1/knowledge` | Documents with scope and authority |
| `GET /api/v1/knowledge/scopes` | Scopes with document counts |
| `GET /api/v1/knowledge/search?q=...&scope=...` | What a query retrieves (retrieval inspector) |
| `GET /healthz` | Liveness, provider, document count, telemetry status. No key needed |

## Authentication

Send `X-API-Key: <key>` with every `/api/v1` call. Keys are listed on the server in `VERDICT_API_KEYS`
(comma-separated) and compared in constant time. With no keys configured, every call except `/healthz`
returns `401`: the API fails closed.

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
Meanwhile every `/api/v1` call returns `503` at once with a `Retry-After` header and
`{"detail": "Engine is starting ..."}`, and `/healthz` reports `"status": "starting"`. Wait `Retry-After`
seconds and retry (a `503` never claims an `Idempotency-Key`).

## Rate limits

`RATE_LIMIT_PER_MINUTE` (default 20) per API key, or per client IP without a valid key. Over the limit:
`429` with `Retry-After`. Behind a reverse proxy set `TRUSTED_PROXY_HOPS` so the real client IP is used.

## Errors

| Status | When |
| --- | --- |
| `401` | Missing or unknown `X-API-Key` |
| `404` | Unknown verdict id |
| `409` | Reindex without a `KNOWLEDGE_DIR`; an idempotent duplicate whose original disconnected |
| `422` | Invalid body (sizes, types, an option index out of range), or an `Idempotency-Key` reused with a different body |
| `429` | Rate limit |
| `503` | Starting (`Retry-After`), or the engine is unavailable |

A failure inside the verdict graph is not an HTTP error: it is an ESCALATED verdict with the cause in
`escalation_reason`.

## Timeouts

A verdict can take minutes with a slow provider. Keep your client's timeout above the server's slowest stage
(`CLI_DEADLINE_S`, 360 s by default, for CLI providers): `curl --max-time 400`,
`httpx.Timeout(400, connect=10)`.

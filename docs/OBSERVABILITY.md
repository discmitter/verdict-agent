# Observability: where traces go

Every verdict already carries its per-node trace, tokens, cost and latency in the response. It is stored in
the verdicts database, shown in the Gradio UI and summarised by `GET /api/v1/verdicts/stats`. A tracing
backend adds dashboards, search across verdicts and a view of every model call. You pick one with
`TRACING_BACKEND`, and `compose.yaml` can start a self-hosted one next to verdict-agent. The design and its
trade-offs are in [ADR-A22](ARCHITECTURE.md#adr-a22-pluggable-tracing-backends-self-hosted-through-compose-profiles).

## Presets

Put the lines in `.env` (copy `.env.example`), then run the command. Every UI binds to `127.0.0.1`.

| Preset | Leaves the host | Extra containers | `.env` | Start | UI |
| --- | --- | --- | --- | --- | --- |
| None | nothing | 0 | `TRACING_BACKEND=none` | `docker compose up -d` | verdict-agent's own UI |
| Langfuse Cloud | redacted traces | 0 | see [Langfuse Cloud](#langfuse-cloud) | `docker compose up -d` | cloud.langfuse.com |
| Phoenix | nothing | 1 | see [Phoenix](#phoenix) | `docker compose --profile phoenix up -d` | http://127.0.0.1:6006 |
| MLflow | nothing | 1 | see [MLflow](#mlflow) | `docker compose --profile mlflow up -d` | http://127.0.0.1:5000 |
| Self-hosted Langfuse | nothing | 6 (several GB of RAM) | see [Self-hosted Langfuse](#self-hosted-langfuse) | `docker compose --profile langfuse up -d` | http://127.0.0.1:3000 |
| Any OTLP collector | to your collector | 0 | see [Any OTLP backend](#any-otlp-backend) | `docker compose up -d` | yours |

`COMPOSE_PROFILES=phoenix` (or `mlflow`, `langfuse`) in `.env` makes a plain `docker compose up -d` start
the backend too.

### Phoenix

```dotenv
COMPOSE_PROFILES=phoenix
TRACING_BACKEND=otlp
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://phoenix:6006/v1/traces
```

Traces appear in the `verdict-agent` project. One container with SQLite in a volume. Licence: Elastic
License 2.0, which allows self-hosting but not offering Phoenix as a managed service.

Phoenix 21 and later turns authentication on when it listens beyond loopback, which it does inside Docker.
`compose.yaml` sets `PHOENIX_ENABLE_AUTH=false` because the UI port binds to `127.0.0.1`. On a shared host,
set `PHOENIX_ENABLE_AUTH=true`, create an API key in Phoenix and add
`OTEL_EXPORTER_OTLP_TRACES_HEADERS=authorization=Bearer <key>`. `PHOENIX_ALLOW_EXTERNAL_RESOURCES=false`
keeps Phoenix itself from calling home.

### MLflow

```dotenv
COMPOSE_PROFILES=mlflow
TRACING_BACKEND=otlp
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://mlflow:5000/v1/traces
OTEL_EXPORTER_OTLP_TRACES_HEADERS=x-mlflow-experiment-id=0
```

Traces appear under the *Default* experiment (id `0`). For another experiment, create it in the UI and use
its id. OTLP ingest needs MLflow 3.6 or later; the image is pinned to 3.18.1. MLflow accepts OTLP/HTTP only,
which is what verdict-agent sends. MLflow 3.5 and later reject unknown `Host` headers, so `compose.yaml`
adds the service name to `--allowed-hosts`. Licence: Apache 2.0.

### Langfuse Cloud

```dotenv
TRACING_BACKEND=langfuse
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_HOST=https://cloud.langfuse.com
```

This uses Langfuse's LangChain callback on the model calls (redacted prompts). `TRACING_BACKEND=auto`, the
default, does the same whenever both keys are set.

### Self-hosted Langfuse

```dotenv
COMPOSE_PROFILES=langfuse
TRACING_BACKEND=langfuse
LANGFUSE_HOST=http://langfuse-web:3000
LANGFUSE_PUBLIC_KEY=pk-lf-local          # must start with pk-lf-
LANGFUSE_SECRET_KEY=sk-lf-local-secret   # must start with sk-lf-
LANGFUSE_INIT_ORG_ID=verdict
LANGFUSE_INIT_PROJECT_ID=verdict-agent
LANGFUSE_INIT_USER_EMAIL=you@example.com
LANGFUSE_INIT_USER_PASSWORD=change-me
# Before the host is reachable by anyone else, replace the local-only defaults:
# LANGFUSE_SALT, LANGFUSE_ENCRYPTION_KEY (openssl rand -hex 32), LANGFUSE_NEXTAUTH_SECRET,
# LANGFUSE_POSTGRES_PASSWORD, LANGFUSE_CLICKHOUSE_PASSWORD, LANGFUSE_MINIO_PASSWORD, LANGFUSE_REDIS_PASSWORD
```

The stack follows Langfuse's own `docker-compose.yml` (v4, without the optional AI gateway): web, worker,
Postgres, ClickHouse, Redis and MinIO. Headless initialisation creates the organisation, the project, its
API keys (the same `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` verdict-agent uses) and a user, so the
first `up` is ready to use. Langfuse's own telemetry is off. This is the heaviest option; on a laptop,
Phoenix or MLflow are lighter.

### Any OTLP backend

Jaeger, Grafana Tempo, an OpenTelemetry Collector, or Langfuse's own OTLP endpoint:

```dotenv
TRACING_BACKEND=otlp
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://collector.example.com/v1/traces
OTEL_EXPORTER_OTLP_TRACES_HEADERS=authorization=Bearer <token>
```

These are the standard OpenTelemetry variables, read by the OTel SDK. `OTEL_EXPORTER_OTLP_ENDPOINT` (the base
URL, with `/v1/traces` appended) works too. Header values are never logged or shown in `/healthz`.

### Without Docker

With `uv run uvicorn app.main:app`, use `127.0.0.1` instead of the service name, for example
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:6006/v1/traces`.

## What a trace contains

With `TRACING_BACKEND=otlp`, each verdict is one trace:

- **`verdict`** (root): verdict id, mode, decision, risk, confidence, latency, cost, provider, model,
  tokens, the cited files and the escalation reason. Content: the redacted question and the reasoning.
- **`node.<name>`**, one per graph node (`redact_input`, `retrieve_context`, `investigate`, `decide`,
  `confidence_gate`, ...), with its status and detail line.
- **`llm.investigate`** and **`llm.decide`**, one per model call: the rendered system and user prompts and
  the model's output, tokens, cost and any fallback. These use OpenInference attribute names, so Phoenix
  shows them as LLM calls, plus OTel GenAI ones (`gen_ai.*`).

Only redacted text reaches a span: the prompts are built from the output of `redact_input`, and nothing
hooks the whole graph, whose input is the raw request. `TRACE_CONTENT=none` drops every text attribute and
keeps metrics and structure, for latency and cost dashboards without content.

Spans are exported in batches from a background thread, with a 10 s timeout per export. A collector that
is down or slow loses spans, never a verdict, and never slows one down.

## Switches and checks

- **`TELEMETRY_ALLOWED=false`** wins over everything: no exporter is created, whatever the backend or the
  keys.
- **An explicit backend is the only channel.** Keys for other backends are ignored and listed as `blocked`.
  Library usage statistics (Gradio analytics, Hugging Face Hub telemetry) are also off.
- **LangSmith env tracing (`LANGSMITH_TRACING=true`) is always off.** LangChain would trace the whole graph,
  including the unredacted request.
- **Check:** `curl -s http://127.0.0.1:7860/healthz | jq .telemetry` shows:
  - `backend`;
  - `active`: the exporters that may send;
  - `blocked`: configured, but stopped;
  - for OTLP, `endpoint` (host and port only) and `content`.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No traces at all | `telemetry.active` in `/healthz`; spans are batched, so allow ~5 s; the log shows OTel export errors |
| Phoenix: 401 in the log | authentication is on: `PHOENIX_ENABLE_AUTH=false` locally, or send an API key header |
| MLflow: 400/403 in the log | missing `x-mlflow-experiment-id` header, or a `Host` not in `--allowed-hosts` |
| Langfuse self-hosted: 401 | the keys in `.env` must match the project's (headless init sets them on the first start only) |
| `telemetry_blocked` warning | keys or `LANGSMITH_TRACING` for another backend reached the process: harmless, but find their source |

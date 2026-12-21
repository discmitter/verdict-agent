# Observability: where traces go

Every verdict already carries its per-node trace, tokens, cost and latency in the response. It is stored in
the verdicts database and available through `GET /api/v1/verdicts`, `GET /api/v1/verdicts/{id}` and
`GET /api/v1/verdicts/stats` (agreement from feedback), all in `/docs`. The Gradio UI shows the current
verdict's per-node trace and tool calls under "How it decided", and open escalations in the Escalations tab.
A tracing backend adds dashboards, search across verdicts and a view of every model call. You pick one with
`TRACING_BACKEND`, and `compose.yaml` can start a self-hosted one next to verdict-agent. The design and its
trade-offs are in [ADR-A22](ARCHITECTURE.md#adr-a22-pluggable-tracing-backends-self-hosted-through-compose-profiles).

## Presets

Put the lines in `.env` (copy `.env.example`), then run the command. Every UI binds to `127.0.0.1`.

| Preset | Leaves the host | Extra containers | `.env` | Start | UI |
| --- | --- | --- | --- | --- | --- |
| None | nothing | 0 | `TRACING_BACKEND=none` | `docker compose up -d` | `/api/v1/verdicts` in `/docs` |
| Langfuse Cloud | redacted traces | 0 | see [Langfuse Cloud](#langfuse-cloud) | `docker compose up -d` | cloud.langfuse.com |
| Phoenix | nothing | 1 | see [Phoenix](#phoenix) | `docker compose --profile phoenix up -d` | http://127.0.0.1:6006 |
| MLflow | nothing | 1 | see [MLflow](#mlflow) | `docker compose --profile mlflow up -d` | http://127.0.0.1:5000 |
| Self-hosted Langfuse | nothing | 6 (several GB of RAM) | see [Self-hosted Langfuse](#self-hosted-langfuse) | `docker compose --profile langfuse up -d` | http://127.0.0.1:3000 |
| Langfuse via OTLP (full trace) | as the Langfuse it points at | as above | see [Langfuse via OTLP](#langfuse-via-otlp) | as above | Langfuse |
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
`compose.yaml` sets `PHOENIX_ENABLE_AUTH=false` because the UI port binds to `127.0.0.1`.
`PHOENIX_ALLOW_EXTERNAL_RESOURCES=false` keeps Phoenix itself from calling home.

**On a shared host, turn authentication on:**

1. Add the variables to the `phoenix` service, for example in a `compose.override.yaml` next to
   `compose.yaml` (Compose merges it automatically):

   ```yaml
   services:
     phoenix:
       environment:
         PHOENIX_ENABLE_AUTH: "true"
         PHOENIX_SECRET: ${PHOENIX_SECRET}   # signs tokens; a long random string: openssl rand -hex 32
         PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD: ${PHOENIX_ADMIN_PASSWORD}
   ```

   Put `PHOENIX_SECRET` and `PHOENIX_ADMIN_PASSWORD` in `.env`.
2. Sign in as `admin@localhost` with that password. Under **Settings → API Keys**, create a system key.
3. Send the key with every export by adding this line to `.env`:
   `OTEL_EXPORTER_OTLP_TRACES_HEADERS=authorization=Bearer <system-key>`.
   Keep the header name lower-case; Phoenix expects `authorization`.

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

This uses Langfuse's LangChain callback on the model calls (redacted prompts), so a trace shows the model
calls only, without the graph's node structure. For the full trace, use [Langfuse via OTLP](#langfuse-via-otlp).
`TRACING_BACKEND=auto`, the default, uses the callback whenever both keys are set.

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
Phoenix or MLflow are lighter. As with Langfuse Cloud, `TRACING_BACKEND=langfuse` shows model calls only;
the OTLP preset below gives the full trace.

### Langfuse via OTLP

Langfuse (cloud or the `langfuse` profile) also accepts OTLP. With `TRACING_BACKEND=otlp` it receives the
same spans as Phoenix or MLflow, so each verdict shows its root, every graph node and every model call:

```dotenv
TRACING_BACKEND=otlp
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://langfuse-web:3000/api/public/otel/v1/traces   # cloud: https://cloud.langfuse.com/api/public/otel/v1/traces
OTEL_EXPORTER_OTLP_TRACES_HEADERS=authorization=Bearer sk-lf-...,langfuse-project-id=verdict-agent,x-langfuse-ingestion-version=4
```

Langfuse v4 authenticates OTLP with the project's secret key as a Bearer token and the project id in
`langfuse-project-id` (`verdict-agent` with the headless-init preset; in the cloud, the id from the project
settings). `x-langfuse-ingestion-version=4` makes traces appear at once instead of after up to 10 minutes.
Older Langfuse versions documented Basic auth (`Authorization=Basic base64(pk:sk)`). The current docs
describe only the Bearer form, so use that unless your server is older. Making the `langfuse` backend send
OTLP itself is a future step.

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
- **Library usage statistics are off in every mode** (Gradio analytics, Hugging Face Hub telemetry).
- **LangSmith env tracing (`LANGSMITH_TRACING=true`) is always off.** LangChain would trace the whole graph,
  including the unredacted request.
- **Check:** `curl -s http://127.0.0.1:7860/healthz | jq .telemetry` shows:
  - `backend`;
  - `active`: the exporters that may send;
  - `blocked`: configured, but stopped;
  - for OTLP, `endpoint` (host and port only) and `content`.

## Image updates

The images in `compose.yaml` are pinned to exact tags. Dependabot's `docker-compose` ecosystem
(`.github/dependabot.yml`) proposes updates once a week, grouped in one PR. MinIO is published by Chainguard
only as `latest`, so it is pinned as `latest@sha256:...`. Dependabot refreshes the digest of such a pin when
`latest` moves (its Docker update checker resolves a bare digest against `latest` too; the tag just makes
the intent visible). Review
these PRs like any other: a backend's major version can change its auth or ports (Phoenix 21 did).

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No traces at all | `telemetry.active` in `/healthz`; spans are batched, so allow ~5 s; the log shows OTel export errors |
| Phoenix: 401 in the log | authentication is on: `PHOENIX_ENABLE_AUTH=false` locally, or send an API key header |
| MLflow: 400/403 in the log | missing `x-mlflow-experiment-id` header, or a `Host` not in `--allowed-hosts` |
| Langfuse self-hosted: 401 | the keys in `.env` must match the project's (headless init sets them on the first start only) |
| `telemetry_blocked` warning | keys or `LANGSMITH_TRACING` for another backend reached the process: harmless, but find their source |

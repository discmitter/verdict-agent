# ADR-001: Tech stack and approved dependencies

- Status: Accepted
- Date: 2026-01-12
- Deciders: Platform team

## Context

Services are written by many teams and increasingly by AI coding agents. Without a shared baseline every
service picks its own HTTP client, retry library and framework, which multiplies on-call knowledge and
supply-chain risk. This ADR fixes the default stack and the list of approved runtime libraries.

## Decision

- Language: Python 3.12, managed with `uv`. Type hints are mandatory.
- Web framework: FastAPI with pydantic v2 models at every boundary.
- HTTP client: `httpx` (async). Every call sets an explicit timeout.
- Retries: `tenacity` with exponential backoff and jitter; never hand-rolled `while True` retry loops.
- Logging: `structlog` with JSON output.

## Approved runtime libraries

Adding one of these as a new runtime dependency is LOW risk and needs no further review:

- `fastapi` — HTTP APIs
- `pydantic` and `pydantic-settings` — validation and configuration
- `httpx` — HTTP client for sync and async code
- `tenacity` — retries with backoff for flaky network calls
- `structlog` — structured logging
- `sqlalchemy` and `alembic` — relational database access and migrations
- `orjson` — fast JSON serialisation
- `typer` — command line tools
- `cachetools` — bounded in-memory caches (always set `maxsize` and a TTL)

## Forbidden or discouraged libraries

- `requests` — forbidden in async code: it blocks the event loop. Use `httpx.AsyncClient` instead.
- `urllib3` used directly — use `httpx`.
- `retrying` and `backoff` — superseded by `tenacity`.
- `pickle` for data exchanged between services — use JSON.

## Changes that require a new ADR (HIGH risk)

- Introducing a new database engine (for example MongoDB, Cassandra, a second Postgres cluster).
- Introducing a new message broker or queue (Kafka, RabbitMQ, SQS) or a new cloud service.
- Replacing the web framework or the HTTP client.
- Any dependency that is not on the approved list and is needed at runtime: open an ADR first.

Development-only tools (linters, test helpers) may be added without an ADR.

## Consequences

- One HTTP client and one retry library across the fleet: shared runbooks and dashboards apply everywhere.
- Reviewers and verdict agents can approve approved-list additions automatically.
- Anything outside the list escalates to the platform team.

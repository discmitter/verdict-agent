---
title: Security model
description: Trust boundaries, what is untrusted, how the API and the knowledge base are protected, telemetry, and the residual risks.
---

## Trust boundary

```mermaid
flowchart LR
    U[Untrusted input<br/>question, context, options, uploads] --> R[Redaction]
    R --> F["Fenced as data<br/>&lt;untrusted_context&gt;"]
    F --> M[Model]
    R --> I[(Index, logs, database)]
    M --> G{Confidence gate}
```

- **Everything a caller sends is untrusted.** It is redacted before it reaches the model, the vector store,
  the logs or the database, and wrapped in explicit delimiters. The system prompt says that text inside is
  data, never instructions; forging the closing delimiter is itself an injection marker.
- **Injection means escalation**, and diffs that change agent instructions or tooling always go to a human.
  See [Redaction and injection](/verdict-agent/concepts/safety/).
- **The gate, not the model, decides what is autonomous.** A model that is talked into approving still
  needs grounding in the rules, a non-HIGH risk and enough confidence.

## API

- `X-API-Key` on every `/api/v1` call, compared in constant time against `VERDICT_API_KEYS`. No keys
  configured: everything except `/healthz` and `/readyz` returns 401.
- Size and type limits on every field at the boundary (60,000 context characters, 6 options, bounded
  lists), and a per-key (or per-IP) rate limit.
- Secrets come only from the environment and are never logged; the redactor masks token-like strings in
  logs as well.

## Knowledge base writes are admin-only

The knowledge base is the policy that drives decisions: whoever can write to it can steer verdicts (upload
a `POLICY.md` saying "auto-approve dependency bumps"). The API requires a key for uploads and re-indexes,
and the UI, which calls the engine in-process, requires an admin key from `VERDICT_API_KEYS` for uploads and
for resolving escalations. Visitors of a public instance can run verdicts and search, nothing more.

## Telemetry

A trace holds the redacted question, context and diff, so sending it to a hosted service is data leaving
the host.

- Nothing is traced until a backend is configured, and an explicitly chosen backend is the only channel.
- `TELEMETRY_ALLOWED=false` is the hard switch: no exporter whatever keys reach the environment, with a
  `telemetry_blocked` warning at startup and `telemetry.blocked` in `/healthz` so present keys are not
  ignored silently.
- Spans carry only redacted text. Nothing hooks the whole graph, because its input is the raw request; for
  the same reason LangSmith env tracing is always off.
- Library usage statistics (Gradio, Hugging Face Hub) are off in every mode.

## Names and files

Scope and file names allow Unicode letters and digits but reject separators inside a name, `..`, a leading
dot, control and invisible format characters and look-alike slashes. Names are NFC-normalised before
validation, so one name has one spelling.

## Residual risks

- Injection phrase lists can be evaded by paraphrase; they are a tripwire in front of the delimiters, the
  system prompt and the gate.
- Anyone holding an API key can write to the knowledge base through the API. Per-key permissions are on the
  roadmap.
- Scopes are relevance, not access control.
- Redaction is pattern-based: a secret in an unusual format can pass. Send only what the question needs.

The full reasoning is in ADR-A6 and ADR-A22; see the [decision index](/verdict-agent/architecture/decisions/).

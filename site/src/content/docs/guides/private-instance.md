---
title: Private instance
description: Run verdict-agent on your own knowledge base and infrastructure with nothing leaving the host except the model calls you choose.
---

A private instance holds knowledge that must not leave your infrastructure: internal ADRs, incident notes,
an Obsidian vault. Never upload private notes to the public demo; run your own instance instead.

## Checklist

```dotenv
# Who may call the API: one key per team or CI job, rotated by adding the new key before removing the old.
VERDICT_API_KEYS=<key-1>,<key-2>

# The model. An API provider sees the redacted prompts; a CLI provider runs on your machine with your plan;
# the heuristic never leaves the host.
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...
DAILY_BUDGET_USD=5

# Telemetry: nothing leaves the host, whatever keys reach the environment.
TELEMETRY_ALLOWED=false
# ...or traces only to a backend on your own infrastructure:
# TRACING_BACKEND=otlp
# OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://phoenix:6006/v1/traces

# Your knowledge base, indexed on start; persistent data.
KNOWLEDGE_DIR=/srv/knowledge
DATA_DIR=/srv/verdict-data

# Answers in your team's language.
DEFAULT_RESPONSE_LANGUAGE=pl
```

## What leaves the host

| Channel | Default | How to control it |
| --- | --- | --- |
| Model calls | The configured provider | `LLM_PROVIDER`. Inputs are redacted first; `heuristic` keeps everything local |
| Traces | Nothing until a backend is configured | `TRACING_BACKEND`, and `TELEMETRY_ALLOWED=false` as the hard switch |
| LangSmith env tracing | Always off | It would trace the unredacted request |
| Gradio analytics, Hugging Face Hub telemetry | Always off | |
| Embedding model download | Once, on first start (Hugging Face) | Bake it into the image, as the published Dockerfile does |
| Newer-release check | Once a day to GitHub (`releases/latest`), a GET with the version only | `UPDATE_CHECK=off`; never runs while `TELEMETRY_ALLOWED=false` |

Check it at any time:

```bash
curl -s http://127.0.0.1:7860/healthz | jq .telemetry
# "active" must be [] or a backend on your own infrastructure; "blocked" lists keys that reached the
# process but are not used: find where they come from.
```

## Redaction

Every untrusted input (question, context, options, uploads) is redacted before it reaches the model, the
vector store, the logs or the database: emails, tokens and keys, card numbers, IP addresses. The verdict's
`redactions` counts what was replaced. Redaction is a safety net, not a licence: send the relevant diff
hunk or log lines, not whole files. See [Redaction and injection](/verdict-agent/concepts/safety/).

## Access

- API calls need an `X-API-Key` from `VERDICT_API_KEYS`, compared in constant time. With no keys
  configured, every call except `/healthz` and `/readyz` returns 401.
- In the UI, anyone who reaches it can run verdicts and search, and read the Escalations and Stats tabs,
  which list stored (redacted) verdicts with their titles. Uploads and resolving escalations need an admin
  key from `VERDICT_API_KEYS`, because writing to the knowledge base changes the policy that drives
  decisions. Bind the UI to `127.0.0.1` or put it behind your SSO proxy if verdict titles are sensitive.
- Scopes are about relevance, not access control: any key can query any scope. Separate instances, not
  scopes, keep teams' knowledge apart when that matters.
- Bind to `127.0.0.1` (as `compose.yaml` does) and put a TLS reverse proxy in front for other machines.

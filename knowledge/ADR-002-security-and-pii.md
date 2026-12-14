# ADR-002: Security, secrets and PII handling

- Status: Accepted
- Date: 2026-02-03
- Deciders: Security guild, Platform team

## Context

Logs, prompts and vector stores are new places where personal data and credentials can leak. LLM providers
are third parties: anything we send them leaves our trust boundary.

## Decision

### PII redaction

- Every untrusted input (user text, diffs, logs, uploaded documents) is redacted before it reaches an LLM,
  a vector store, a log line or persistent storage.
- Redact at least: e-mail addresses, IP addresses, access tokens, API keys, passwords and card numbers.
- Report redaction counts, never the redacted values.

### Secrets

- Secrets come only from environment variables or the secret manager. Never commit them, never put them
  in fixtures, never print them.
- Never log tokens, API keys, session cookies or `Authorization` headers, not even at DEBUG level.
- Rotate any secret that appeared in a log, a PR or a chat immediately.

### Authentication and authorization

- Service APIs require an API key or OAuth token, compared in constant time.
- Authorization checks live in one dependency per router; no ad-hoc checks in handlers.

## Risk classification

Any change that touches one of these areas is HIGH risk and must be reviewed by a human from the security
guild, regardless of how small the diff is:

- authentication or authorization logic (login, tokens, API keys, permissions, roles)
- secret storage, loading or rotation
- PII collection, storage, retention, export or deletion
- encryption, TLS configuration or certificate handling
- audit logging

Automated reviewers must escalate these changes instead of approving them.

## Consequences

- Prompts and embeddings contain placeholders such as `[REDACTED_EMAIL]` instead of personal data.
- Security-sensitive PRs take longer, by design.

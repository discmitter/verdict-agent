# Outbound retries use the RetryBudget

## Rule

Every outbound HTTP client retries through the shared `RetryBudget` policy, never with a hand-written loop.
`RetryBudget.max_attempts` is 3 by default and must stay between 1 and 5. Zero is not allowed: a client
that must not retry sets `retryable=False` on the call instead, so the intent is visible in review.

## Rationale

Hand-rolled loops had no jitter and no cap. During the last provider outage they multiplied the load on a
service that was already failing. One budget per client keeps the total number of attempts bounded and
observable in the metrics (`retry_budget_spent_total`).

## How to apply

- Wrap the client with `RetryBudget(max_attempts=3, backoff="exponential", jitter=True)`.
- Retry only idempotent requests or requests that carry an `Idempotency-Key`.
- Changing the default needs an ADR and a note in the runbook of the affected service.

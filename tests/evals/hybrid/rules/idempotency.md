# Write endpoints accept an Idempotency-Key

## Rule

Every POST endpoint that creates or charges something accepts an `Idempotency-Key` header. Stored keys expire
after `idempotency_ttl_hours`, which is 24 by default and never less than the client's longest retry window.
A replay with the same key returns the stored response and never repeats the side effect.

## Rationale

Clients retry on timeouts. Without a key, a retried payment was charged twice; with it, a retry is harmless.

## How to apply

- Store the key with the response before returning it.
- Reject a reused key with a different body with 422.
- Keep `idempotency_ttl_hours` in the service configuration, not in code.

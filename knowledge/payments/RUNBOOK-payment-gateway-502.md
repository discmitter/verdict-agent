# RUNBOOK: Payment gateway returns 502

- Service owner: Payments team
- Severity guide: any customer-facing payment failure is SEV1

## Symptoms

- HTTP 502 Bad Gateway from the upstream `payments-gw` service.
- Envoy logs: `upstream connect error or disconnect/reset before headers`.
- Checkout error rate rises; `payment_authorization_failed` events spike.
- TLS errors such as `certificate has expired` or `CERTIFICATE_VERIFY_FAILED` towards the provider.

## Likely root causes

1. A recent deploy of `payments-gw` or of the provider SDK.
2. Expired or rotated TLS certificate between `payments-gw` and the payment provider.
3. Rate limiting by the payment provider (HTTP 429 upstream, surfaced as 502).
4. Provider outage: check the provider status page.

## Fix steps

1. Declare an incident and page the payments on-call: customer impact on payments is always HIGH risk.
2. Check the provider status page and `payments-gw` deploy history for the last 24 h.
3. If a deploy correlates with the start of errors, roll back `payments-gw` (requires payments on-call approval).
4. Check certificate expiry with `openssl s_client`; if expired, rotate via the secret manager runbook.
5. If the provider rate limits, enable the queued-retry mode and reduce concurrency; do not raise limits blindly.
6. Never retry captures automatically without an idempotency key: this can double-charge customers.
7. Communicate status to support every 30 minutes until resolved.

## Escalation

Payment incidents with customer impact are HIGH risk: always escalate to the payments on-call, never apply
fixes automatically. Refunds and manual captures need finance approval.

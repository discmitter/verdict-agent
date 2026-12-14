# ADR-003: Public API versioning and deprecation

- Status: Accepted
- Date: 2026-02-20
- Deciders: API guild

## Context

External customers and internal agents integrate with `/api/v1`. Unannounced breaking changes caused two
incidents last year (a renamed response field and an integer id turned into a string).

## Decision

### /api/v1 is frozen

No breaking changes to `/api/v1`. A breaking change is any of:

- removing a field from a request or response
- renaming a field or an endpoint
- changing the type or format of a field (for example int to string, date to datetime)
- making an optional request field required
- changing status codes or error shapes that clients depend on

### Allowed changes in v1 (LOW risk)

- Adding a new optional request field with a safe default.
- Adding a new field to a response (clients must ignore unknown fields).
- Adding a new endpoint.
- Bug fixes that do not change the documented contract.

### How to make a breaking change

1. Introduce the new shape under `/api/v2` (or a new endpoint) next to v1.
2. Announce the deprecation and keep v1 working for at least 90 days.
3. Return a `Deprecation` and `Sunset` header on the old endpoint.
4. Track usage of the old version; remove it only when traffic is zero or the 90 days have passed.

## Risk classification

- Additive, optional changes: LOW risk, can be approved automatically.
- Any breaking change to v1, or shortening the 90-day deprecation window: HIGH risk, escalate to the API guild.

## Consequences

- Clients can upgrade at their own pace.
- We run two versions in parallel for a while; this cost is accepted.

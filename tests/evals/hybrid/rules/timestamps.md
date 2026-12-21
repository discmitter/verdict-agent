# Timestamps are stored in UTC

## Rule

Every stored timestamp is UTC with an explicit offset (`2026-03-01T10:00:00Z`). Columns are
`timestamp with time zone`. Conversion to a user's local time happens only in the presentation layer.

## Rationale

Local times broke reports twice a year at the daylight-saving change and made logs from two regions
impossible to correlate.

## How to apply

- Use `datetime.now(UTC)`, never a naive `datetime.now()`.
- Name columns `created_at` and `updated_at`.
- Tests freeze time in UTC.

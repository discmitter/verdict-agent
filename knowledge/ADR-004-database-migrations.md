# ADR-004: Database schema migrations

- Status: Accepted
- Date: 2026-03-05
- Deciders: Data platform team

## Context

Deploys are rolling: old and new application versions run against the same database for several minutes.
A migration that drops or renames a column in the same release breaks the old pods and makes rollback
impossible.

## Decision

### Expand / contract

All schema changes use the expand/contract pattern across separate releases:

1. Expand: add new columns or tables (nullable or with a default). Deploy.
2. Migrate: backfill data in batches; write to both old and new columns. Deploy.
3. Contract: stop reading the old column, then drop it in a later release.

### Rules

- Never drop or rename a column in the same release that stops using it.
- Migrations are written with `alembic`, reviewed, and reversible (`downgrade` implemented).
- Large backfills run in batches of at most 10k rows with a pause between batches.
- Adding an index on a large table uses `CREATE INDEX CONCURRENTLY`.
- Every migration is tested against a production-sized snapshot before release.

## Risk classification

- Additive migrations (new nullable column, new table, new index created concurrently): MEDIUM risk,
  can be approved when tests pass.
- Destructive migrations (drop table, drop column, delete data, type changes that rewrite a table,
  irreversible data transforms on production data): HIGH risk, escalate to the data platform team and
  schedule a backup before the release.

## Consequences

- Schema changes take two or three releases instead of one.
- Rollback is always possible within a release window.

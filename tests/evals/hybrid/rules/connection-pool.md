# Database connection pools are sized by MaxPoolSize

## Rule

Each service sets `MaxPoolSize` explicitly in its configuration. The value is at most 20 per process, and
the sum over all replicas must stay below 80 % of the database's `max_connections`. Background workers use
a separate pool with `MaxPoolSize` of 5 or less.

## Rationale

An unbounded pool turned a slow query into an outage: every replica opened more connections until the
database refused new ones, and healthy services failed with it. A fixed budget per process keeps one noisy
service from starving the rest.

## How to apply

- Compute the budget from the replica count before scaling out; raising replicas may require lowering
  `MaxPoolSize`.
- Set `pool_timeout` to 5 seconds so a request fails fast instead of queueing.
- Alert when pool usage stays above 90 % for ten minutes.

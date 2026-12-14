# RUNBOOK: Database connection pool exhausted

- Service owner: Data platform team
- Severity guide: SEV2 when error rate > 5% for 5 minutes, SEV3 otherwise

## Symptoms

- `sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20 reached, connection timed out`
- `TimeoutError: connection pool exhausted`
- Requests hang for exactly the pool timeout (default 30 s) and then fail with HTTP 500 or 504.
- Database CPU is normal but application latency p99 spikes.

## Likely root causes

1. Leaked sessions: a code path opens a session and never closes it (missing `with Session()` or
   `async with`), often in an error branch or a background task.
2. Pool too small for the traffic: replicas were scaled down or traffic grew after a launch.
3. Slow queries holding connections: a missing index or a long transaction keeps connections busy.
4. Long-running work inside a transaction, such as an HTTP call made while a connection is checked out.

## Diagnosis

- Check the `db_pool_checked_out` metric against `pool_size + max_overflow`.
- Look for the most recent deploy and for new code paths that use sessions without a context manager.
- Query `pg_stat_activity` for connections in `idle in transaction` state and for long-running queries.

## Fix steps

1. Confirm the symptom: search logs for `QueuePool limit` or `connection pool exhausted` in the last 30 minutes.
2. Mitigate: restart the affected pods to release leaked connections (safe, stateless).
3. If a deploy happened in the last 24 h and leaks started after it, roll back that deploy.
4. Find the leak: ensure every session is used via a context manager; add `pool_pre_ping=True`.
5. Kill `idle in transaction` sessions older than 5 minutes and add an index for the slow query if found.
6. Only if traffic legitimately grew, raise `pool_size` and `max_overflow` within the database's `max_connections`.
7. Add an alert on pool utilisation above 80% and a regression test for the leaking code path.

## Escalation

Escalate to the data platform on-call if the database itself is saturated (CPU > 90%) or if raising the
pool size would exceed `max_connections`.

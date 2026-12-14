# RUNBOOK: Memory leak and OOMKilled pods

- Service owner: owning team of the affected service
- Severity guide: SEV2 when pods restart more than 3 times per hour

## Symptoms

- Kubernetes reports `OOMKilled` and the pod restart count keeps growing.
- RSS memory grows steadily after each deploy and never returns to baseline.
- Python raises `MemoryError` or the worker is killed with exit code 137.
- Latency degrades as garbage collection runs more often before the crash.

## Likely root causes

1. Unbounded in-process caches (dicts or `lru_cache` without `maxsize`) keyed by user or request data.
2. Large payloads loaded fully into memory (big file uploads, unpaginated queries, huge JSON responses).
3. Objects kept alive by module-level lists, event listeners or background tasks that never finish.
4. A new dependency version with a known leak.

## Fix steps

1. Confirm the trend: compare memory usage over the last 24 h with the deploy timeline.
2. Mitigate: restart the affected pods with memory limits set and requests equal to limits.
3. If the growth started after a deploy, roll back the last deploy.
4. Take a heap snapshot (`tracemalloc` or `memray`) on a canary pod and compare two snapshots.
5. Bound every cache (`cachetools.TTLCache` with `maxsize`) and stream or paginate large payloads.
6. Add a memory usage alert at 80% of the limit and a load test that runs for at least 30 minutes.

## Escalation

Escalate to the platform on-call if node-level memory pressure affects other services.

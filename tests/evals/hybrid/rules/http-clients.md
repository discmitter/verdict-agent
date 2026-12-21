# HTTP clients: timeouts, connection reuse and error handling

## Timeouts

Every HTTP call has an explicit connect and read timeout. A request that waits forever ties up a worker and,
under load, the whole service. Pick timeouts from the downstream service's latency percentiles, not from
defaults.

## Connection reuse

Create one client per downstream service and reuse it; a new client per request opens a new TCP and TLS
connection every time. Close clients on shutdown.

## Errors

Map downstream errors to your own error types at the boundary. Log the status code and the request id, never
the body, which may contain personal data. Transient failures such as timeouts or 503 responses may be
repeated according to the retry rules; client errors such as 400 or 404 are never repeated.

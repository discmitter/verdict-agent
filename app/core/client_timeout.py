"""HTTP timeouts for the clients of a remote verdict-agent (`verdict ... --url`, `verdict mcp --url`).

A verdict can legitimately take as long as the server's deadline for its slowest stage, which is minutes for
slow providers. The client waits long for a response but gives up fast when the server is unreachable.
"""

from __future__ import annotations

import httpx

CLIENT_TIMEOUT_ENV = "VERDICT_CLIENT_TIMEOUT_S"
DEFAULT_CLIENT_TIMEOUT_S = 400.0  # above a 360 s server-side decide deadline, plus network and queueing
MIN_CLIENT_TIMEOUT_S = 1.0
MAX_CLIENT_TIMEOUT_S = 3600.0
CONNECT_TIMEOUT_S = 10.0


def client_timeout(seconds: float = DEFAULT_CLIENT_TIMEOUT_S) -> httpx.Timeout:
    """`seconds` for reading, writing and the connection pool; the connect timeout stays short."""
    return httpx.Timeout(seconds, connect=min(CONNECT_TIMEOUT_S, seconds))

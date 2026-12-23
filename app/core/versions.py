"""Which verdict-agent is running, whether a newer release exists, and whether a client matches its server.

The update check (ADR-A34) asks GitHub for the latest release at most once a day, in the background. It
sends nothing but a GET with a `User-Agent` naming the version, and it runs only when `UPDATE_CHECK=auto`
and `TELEMETRY_ALLOWED=true`: with telemetry off, nothing but model calls leaves the host.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import httpx

from app.core.logging import get_logger

log = get_logger(__name__)

PACKAGE = "verdict-agent"
RELEASES_URL = "https://github.com/discmitter/verdict-agent/releases"
LATEST_RELEASE_API = "https://api.github.com/repos/discmitter/verdict-agent/releases/latest"
CHECK_INTERVAL_S = 24 * 3600.0
CHECK_TIMEOUT_S = 5.0
UNKNOWN_VERSION = "0+unknown"

_VERSION = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(.*)$")


def current_version() -> str:
    """The installed package's version; `0+unknown` in a source tree that was never installed."""
    try:
        return version(PACKAGE)
    except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
        return UNKNOWN_VERSION


@dataclass(frozen=True, order=True)
class Release:
    """A comparable version: release numbers first; a pre-release sorts before its final release."""

    major: int
    minor: int
    patch: int
    final: bool  # False for 0.3.0rc1, 0.3.0.dev2, 0.3.0-beta and the like

    @classmethod
    def parse(cls, text: str | None) -> Release | None:
        """`0.2.0`, `v0.2.0`, `0.3.0rc1`; None for anything else, including `0+unknown` and local builds."""
        match = _VERSION.match((text or "").strip())
        if not match or "+" in match.group(4):
            return None
        major, minor, patch, rest = match.groups()
        return cls(int(major), int(minor), int(patch or 0), final=not rest)


def is_newer(latest: str | None, current: str | None) -> bool | None:
    """True when `latest` is a newer release than `current`; None when either cannot be compared."""
    new, old = Release.parse(latest), Release.parse(current)
    if new is None or old is None:
        return None
    return new > old


def compatibility_warning(client: str, server: str) -> str | None:
    """A client-side warning when client and server releases may not speak the same contract.

    They differ in major, or (before 1.0, where a minor release may change the contract) in minor. Unknown
    versions on either side give no warning: there is nothing to compare.
    """
    mine, theirs = Release.parse(client), Release.parse(server)
    if mine is None or theirs is None:
        return None
    if mine.major == theirs.major and (mine.major > 0 or mine.minor == theirs.minor):
        return None
    return (
        f"this client is verdict-agent {client} and the server is {server}: requests or answers may not "
        f"match; use the same release on both sides ({RELEASES_URL})"
    )


def update_check_enabled(settings: Any) -> bool:
    """`UPDATE_CHECK=auto` checks only while TELEMETRY_ALLOWED (off: only model calls leave the host)."""
    return settings.update_check == "auto" and bool(settings.telemetry_allowed)


@dataclass(frozen=True)
class UpdateStatus:
    latest_version: str | None = None
    update_available: bool | None = None
    release_url: str | None = None


class UpdateChecker:
    """The latest release, fetched at most once per `interval_s` and cached in memory (lock-protected)."""

    def __init__(
        self,
        current: str | None = None,
        *,
        interval_s: float = CHECK_INTERVAL_S,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        self.current = current or current_version()
        self._interval_s = interval_s
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._status = UpdateStatus()
        self._checked_at: float | None = None

    def status(self) -> UpdateStatus:
        with self._lock:
            return self._status

    def stale(self) -> bool:
        with self._lock:
            return self._checked_at is None or self._clock() - self._checked_at >= self._interval_s

    async def refresh(self) -> UpdateStatus:
        """Ask GitHub once if the cached answer is stale. Never raises: failures keep the old answer."""
        if not self.stale():
            return self.status()
        with self._lock:
            self._checked_at = self._clock()  # one attempt per interval, failed or not
        latest = await self._fetch_latest()
        if latest is None:
            return self.status()
        tag, url = latest
        status = UpdateStatus(tag.removeprefix("v"), is_newer(tag, self.current), url)
        with self._lock:
            self._status = status
        if status.update_available:
            log.info(
                "update_available",
                current=self.current,
                latest=status.latest_version,
                release_notes=status.release_url,
            )
        return status

    async def _fetch_latest(self) -> tuple[str, str] | None:
        headers = {"User-Agent": f"verdict-agent/{self.current}", "Accept": "application/vnd.github+json"}
        try:
            async with httpx.AsyncClient(
                timeout=CHECK_TIMEOUT_S, headers=headers, transport=self._transport
            ) as client:
                response = await client.get(LATEST_RELEASE_API)
        except httpx.HTTPError as exc:
            log.debug("update_check_failed", error=type(exc).__name__)
            return None
        if response.status_code == 404:  # no release published yet
            log.debug("update_check_no_release")
            return None
        if response.status_code != 200:
            log.debug("update_check_failed", status=response.status_code)
            return None
        try:
            body = response.json()
            tag = str(body["tag_name"])
        except (ValueError, KeyError, TypeError):
            log.debug("update_check_failed", error="unexpected response")
            return None
        return tag, str(body.get("html_url") or f"{RELEASES_URL}/tag/{tag}")

    async def run(self) -> None:
        """Check now and then once per interval until cancelled (the app's lifespan owns the task)."""
        while True:
            await self.refresh()
            await asyncio.sleep(self._interval_s)


_checker: UpdateChecker | None = None
_checker_lock = threading.Lock()


def get_update_checker() -> UpdateChecker:
    """The process-wide checker (an explicit, lock-protected singleton)."""
    global _checker
    with _checker_lock:
        if _checker is None:
            _checker = UpdateChecker()
        return _checker


def update_status(settings: Any) -> UpdateStatus:
    """What `/healthz`, `/api/v1/config` and the UI show: empty when the check is off or has no answer."""
    if not update_check_enabled(settings):
        return UpdateStatus()
    return get_update_checker().status()

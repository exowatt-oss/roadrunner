"""Shared upstream plumbing: one httpx client, a tiny TTL cache, typed errors,
and per-upstream health bookkeeping.

Every call to a CI system goes through :class:`Upstream`, so tokens are only
ever attached server-side and the browser never sees them.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import structlog

log = structlog.get_logger("upstream")

Reason = Literal["unconfigured", "unreachable", "auth", "http", "invalid"]
State = Literal["connected", "error", "unconfigured", "demo"]


class UpstreamError(Exception):
    """A failure talking to an upstream, safe to show to a signed-in user."""

    def __init__(self, upstream: str, reason: Reason, detail: str, status_code: int | None = None):
        super().__init__(f"{upstream}: {reason}: {detail}")
        self.upstream = upstream
        self.reason = reason
        self.detail = detail
        self.status_code = status_code


@dataclass
class Health:
    last_ok_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    last_latency_ms: int | None = None


@dataclass
class _CacheEntry:
    expires: float
    value: Any


@dataclass
class Upstream:
    key: str
    label: str
    base_url: str
    client: httpx.AsyncClient
    token: str = ""
    env_hint: tuple[str, ...] = ()
    requires_token: bool = False
    timeout_s: float = 6.0
    ttl_s: float = 2.5
    demo: bool = False
    health: Health = field(default_factory=Health)
    _cache: dict[str, _CacheEntry] = field(default_factory=dict)
    _inflight: dict[str, asyncio.Future] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return bool(self.base_url) and (bool(self.token) or not self.requires_token)

    @property
    def missing(self) -> list[str]:
        """Env vars still unset (names only, never values)."""
        out = []
        if not self.base_url and self.env_hint:
            out.append(self.env_hint[0])
        if self.requires_token and not self.token and len(self.env_hint) > 1:
            out.append(self.env_hint[1])
        return out

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json", "User-Agent": "ci.example.com"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _require_configured(self) -> None:
        if not self.configured:
            hint = ", ".join(self.missing or list(self.env_hint)) or "its URL"
            raise UpstreamError(self.key, "unconfigured", f"Waiting for {hint} to be configured.")

    async def _request(self, path: str, params: dict[str, Any] | None, *, as_json: bool) -> Any:
        self._require_configured()
        url = f"{self.base_url}{path}"
        started = time.perf_counter()
        try:
            resp = await self.client.get(url, params=params, headers=self._headers(), timeout=self.timeout_s)
        except httpx.TimeoutException as exc:
            self._fail(f"timed out after {self.timeout_s:.0f}s")
            raise UpstreamError(self.key, "unreachable", f"{self.label} timed out.") from exc
        except httpx.HTTPError as exc:
            self._fail(type(exc).__name__)
            detail = f"{self.label} is unreachable ({type(exc).__name__})."
            raise UpstreamError(self.key, "unreachable", detail) from exc
        latency = int((time.perf_counter() - started) * 1000)
        if resp.status_code in (401, 403):
            self._fail(f"HTTP {resp.status_code}")
            detail = f"{self.label} rejected the credentials (HTTP {resp.status_code})."
            raise UpstreamError(self.key, "auth", detail, resp.status_code)
        if resp.status_code >= 400:
            self._fail(f"HTTP {resp.status_code}")
            raise UpstreamError(self.key, "http", f"{self.label} returned HTTP {resp.status_code}.", resp.status_code)
        self._ok(latency)
        if not as_json:
            return resp.text
        try:
            return resp.json()
        except ValueError as exc:
            self._fail("invalid JSON")
            raise UpstreamError(self.key, "invalid", f"{self.label} returned a non-JSON response.") from exc

    async def get_json(self, path: str, params: dict[str, Any] | None = None, *, ttl: float | None = None) -> Any:
        return await self._cached(path, params, ttl, as_json=True)

    async def get_text(self, path: str, params: dict[str, Any] | None = None, *, ttl: float | None = None) -> str:
        return await self._cached(path, params, ttl, as_json=False)

    async def _cached(self, path: str, params: dict[str, Any] | None, ttl: float | None, *, as_json: bool) -> Any:
        ttl = self.ttl_s if ttl is None else ttl
        key = f"{'j' if as_json else 't'}:{path}?{sorted((params or {}).items())}"
        now = time.monotonic()
        hit = self._cache.get(key)
        if ttl > 0 and hit and hit.expires > now:
            return hit.value
        # Coalesce concurrent identical requests into one upstream call.
        if key in self._inflight:
            return await asyncio.shield(self._inflight[key])
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            value = await self._request(path, params, as_json=as_json)
            if ttl > 0:
                self._cache[key] = _CacheEntry(expires=time.monotonic() + ttl, value=value)
                if len(self._cache) > 512:
                    self._evict()
            fut.set_result(value)
            return value
        except BaseException as exc:
            fut.set_exception(exc)
            fut.exception()  # mark retrieved so asyncio doesn't warn when nobody else awaited
            raise
        finally:
            self._inflight.pop(key, None)

    def _evict(self) -> None:
        now = time.monotonic()
        for k in [k for k, v in self._cache.items() if v.expires <= now]:
            self._cache.pop(k, None)

    def _ok(self, latency_ms: int) -> None:
        self.health.last_ok_at = datetime.now(UTC)
        self.health.last_latency_ms = latency_ms

    def _fail(self, msg: str) -> None:
        self.health.last_error = msg
        self.health.last_error_at = datetime.now(UTC)
        log.warning("upstream_error", upstream=self.key, error=msg)

    def state(self) -> State:
        if self.demo:
            return "demo"
        if not self.configured:
            return "unconfigured"
        h = self.health
        if h.last_error_at and (not h.last_ok_at or h.last_error_at >= h.last_ok_at):
            return "error"
        return "connected"

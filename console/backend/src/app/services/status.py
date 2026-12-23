"""Upstream connection status: cheap active probes, cached briefly."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from app.schemas import Problem, UpstreamStatus
from app.upstreams.base import Upstream, UpstreamError
from app.upstreams.hub import Hub

# Each probe is the cheapest authenticated read the upstream offers, so a
# "connected" badge also proves the token works.
_PROBES: dict[str, tuple[str, bool]] = {
    "woodpecker": ("/api/user", True),
    "tempo": ("/api/echo", False),
    "loki": ("/ready", False),
}


def snapshot(up: Upstream, detail: str | None = None) -> UpstreamStatus:
    """Status from passive bookkeeping (no network)."""
    state = up.state()
    if detail is None:
        if state == "unconfigured":
            detail = f"Waiting for {', '.join(up.missing or list(up.env_hint))} to be configured."
        elif state == "error":
            detail = up.health.last_error
        elif state == "demo":
            detail = "Sample data (local demo mode)."
    return UpstreamStatus(
        key=up.key,
        label=up.label,
        state=state,
        detail=detail,
        latency_ms=up.health.last_latency_ms,
        checked_at=datetime.now(UTC),
        env_hint=(up.missing or list(up.env_hint)) if state == "unconfigured" else list(up.env_hint),
    )


def problem(exc: UpstreamError) -> Problem:
    return Problem(upstream=exc.upstream, reason=exc.reason, detail=exc.detail)


async def probe(up: Upstream) -> UpstreamStatus:
    if not up.configured:
        return snapshot(up)
    path, is_json = _PROBES[up.key]
    try:
        if is_json:
            await up.get_json(path, ttl=10)
        else:
            await up.get_text(path, ttl=10)
    except UpstreamError as exc:
        return snapshot(up, detail=exc.detail)
    return snapshot(up)


async def probe_all(hub: Hub) -> list[UpstreamStatus]:
    return list(await asyncio.gather(*(probe(u) for u in hub.all())))

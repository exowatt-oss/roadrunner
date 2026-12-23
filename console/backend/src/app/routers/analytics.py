"""Analytics API: Fleet, Timing, GitHub Actions vs Woodpecker, and engine health,
all read from the collector's Postgres tables."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.analytics import report
from app.analytics.schemas import (
    CacheStats,
    Concurrency,
    EngineOut,
    FleetOut,
    LanesOut,
    TimingOut,
)
from app.analytics.store import AnalyticsStore
from app.config import Settings, get_settings
from app.deps import get_current_user

router = APIRouter(prefix="/analytics", dependencies=[Depends(get_current_user)], tags=["analytics"])

Days = Annotated[int, Query(ge=1, le=30)]
_CACHE: dict[tuple, tuple[float, Any]] = {}
_LOCK = threading.Lock()
TTL_S = 20.0


def _cached(key: tuple, fn: Callable[[], Any]) -> Any:
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    val = fn()
    with _LOCK:
        _CACHE[key] = (now + TTL_S, val)
        if len(_CACHE) > 64:
            for k in [k for k, v in _CACHE.items() if v[0] <= now]:
                _CACHE.pop(k, None)
    return val


@lru_cache
def _store(dsn: str) -> AnalyticsStore:
    s = AnalyticsStore(dsn)
    s.migrate()
    return s


def _maybe_store(settings: Settings) -> AnalyticsStore | None:
    dsn = settings.database_url.get_secret_value()
    return _store(dsn) if dsn and settings.analytics_enabled else None


def _link(settings: Settings):
    base = settings.woodpecker_public_url

    def link(repo_id: int, number: int | None = None) -> str | None:
        if not base:
            return None
        return f"{base}/repos/{repo_id}/pipeline/{number}" if number else f"{base}/repos/{repo_id}"

    return link


def _repos(store: AnalyticsStore) -> dict[int, str]:
    return {rid: r["full_name"] for rid, r in sorted(store.repos().items())}


def _collecting_since(store: AnalyticsStore) -> datetime | None:
    with store.tx() as cur:
        cur.execute("""SELECT least((SELECT min(at) FROM an_samples), (SELECT min(seen_at) FROM an_repos)) AS t""")
        r = cur.fetchone()
    return r["t"] if r else None


def _now() -> datetime:
    return datetime.now(UTC)


def _unconfigured(now: datetime, days: float) -> dict:
    return {
        "configured": False,
        "days": days,
        "since": now - timedelta(days=days),
        "until": now,
        "problems": ["Analytics needs the app database (DATABASE_URL) and ANALYTICS_ENABLED."],
    }


@router.get("/fleet", response_model=FleetOut)
def get_fleet(days: Days = 7) -> FleetOut:
    s = get_settings()
    now = _now()
    store = _maybe_store(s)
    if store is None:
        return FleetOut(**_unconfigured(now, days))

    def build() -> FleetOut:
        repos = _repos(store)
        rows = store.pipelines(now - timedelta(days=max(30, days)))
        out, totals = report.fleet(rows, repos, now, days, link=_link(s))
        return FleetOut(
            days=days,
            since=now - timedelta(days=days),
            until=now,
            collecting_since=_collecting_since(store),
            repos=out,
            totals=totals,
        )

    return _cached(("fleet", days), build)


@router.get("/timing", response_model=TimingOut)
def get_timing(days: Days = 7, repo_id: Annotated[int | None, Query(ge=1)] = None) -> TimingOut:
    s = get_settings()
    now = _now()
    since = now - timedelta(days=days)
    bucket = 300 if days <= 1 else 900 if days <= 7 else 3600
    store = _maybe_store(s)
    if store is None:
        return TimingOut(**_unconfigured(now, days), concurrency=Concurrency(cap=s.woodpecker_slots, bucket_s=bucket))

    def build() -> TimingOut:
        repos = _repos(store)
        rows = store.pipelines(since - timedelta(hours=2))
        latest = store.latest_sample()
        wp = ((latest or {}).get("data") or {}).get("wp", {})
        # worker_count is the idle slots; capacity = idle + running.
        cap = ((wp.get("workers") or 0) + (wp.get("running") or 0)) or s.woodpecker_slots
        scoped = {repo_id: repos[repo_id]} if repo_id and repo_id in repos else repos
        rows_scoped = [p for p in rows if p["repo_id"] in scoped]
        queue, queue_daily = report.queue_points(rows_scoped, since, now)
        try:
            cache = report.cache_stats(store.traces(since - timedelta(hours=2)), rows, scoped, since)
        except Exception:  # noqa: BLE001, trace counts are an extra; never fail the page on them
            cache = CacheStats()
        return TimingOut(
            days=days,
            since=since,
            until=now,
            collecting_since=_collecting_since(store),
            distributions=report.distributions(rows_scoped, scoped, since),
            steps=report.step_timings(rows_scoped, scoped, since),
            queue=queue,
            queue_daily=queue_daily,
            # Slots are shared by every repo, so concurrency is always fleet-wide.
            concurrency=report.concurrency(rows, since, now, int(cap), bucket),
            cache=cache,
        )

    return _cached(("timing", days, repo_id), build)


@router.get("/lanes", response_model=LanesOut)
def get_lanes(days: Days = 7) -> LanesOut:
    s = get_settings()
    now = _now()
    since = now - timedelta(days=days)
    store = _maybe_store(s)
    if store is None:
        return LanesOut(**_unconfigured(now, days))

    def build() -> LanesOut:
        repos = _repos(store)
        st = store.state()
        problems = []
        gha_ok = bool(s.failsafe_app_id and s.failsafe_app_key_b64.get_secret_value())
        if not gha_ok:
            problems.append("GitHub Actions side needs the rr-ci-failsafe App (FAILSAFE_APP_ID + key).")
        return LanesOut(
            days=days,
            since=since,
            until=now,
            collecting_since=_collecting_since(store),
            problems=problems,
            gha_connected=gha_ok,
            gha_synced_at=st.get("gha_synced_at"),
            repos=report.lanes(store.pipelines(since), store.gha_runs(since), repos, since),
        )

    return _cached(("lanes", days), build)


@router.get("/engine", response_model=EngineOut)
def get_engine(hours: Annotated[int, Query(ge=1, le=168)] = 24) -> EngineOut:
    s = get_settings()
    now = _now()
    since = now - timedelta(hours=hours)
    store = _maybe_store(s)
    if store is None:
        return EngineOut(
            configured=False,
            hours=hours,
            since=since,
            until=now,
            problems=["Analytics needs the app database (DATABASE_URL) and ANALYTICS_ENABLED."],
        )

    def build() -> EngineOut:
        samples = store.samples(since - timedelta(minutes=2))
        pts, bucket, latest, peaks = report.engine_series(samples)
        problems = []
        if not s.engine_node_exporter_url:
            problems.append("ENGINE_NODE_EXPORTER_URL is not set: engine host metrics are not collected.")
        elif latest.at and latest.cpu_pct is None and latest.mem_total is None:
            problems.append("The latest sample has no host metrics: node-exporter did not answer.")
        return EngineOut(
            hours=hours,
            since=since,
            until=now,
            collecting_since=_collecting_since(store),
            source=s.engine_node_exporter_url or None,
            problems=problems,
            latest=latest,
            series=[p for p in pts if p.t >= since],
            bucket_s=bucket,
            workers=latest.workers or s.woodpecker_slots,
            peaks=peaks,
        )

    return _cached(("engine", hours), build)

"""Browser contract for the analytics pages (aggregates only, never raw
upstream objects, never logs)."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field


class Meta(BaseModel):
    configured: bool = True
    days: float
    since: datetime
    until: datetime
    collecting_since: datetime | None = None
    problems: list[str] = Field(default_factory=list)


class Quantiles(BaseModel):
    n: int = 0
    p50: float | None = None
    p95: float | None = None


# ----------------------------------------------------------------- fleet


class LastRun(BaseModel):
    number: int
    status: str
    event: str | None = None
    created: datetime | None = None
    duration_s: float | None = None
    url: str | None = None


class DayPoint(BaseModel):
    day: date
    runs: int = 0
    failed: int = 0
    ci_p50: float | None = None


class FleetRepo(BaseModel):
    repo_id: int
    repo: str
    name: str
    woodpecker_url: str | None = None
    last: LastRun | None = None
    runs: int = 0
    finished: int = 0
    success_rate: float | None = None
    success_rate_7d: float | None = None
    success_rate_30d: float | None = None
    ci: Quantiles = Field(default_factory=Quantiles)
    ci_cold: Quantiles = Field(default_factory=Quantiles)
    ci_warm: Quantiles = Field(default_factory=Quantiles)
    ci_cached: Quantiles = Field(default_factory=Quantiles)
    deploy: Quantiles = Field(default_factory=Quantiles)
    queue: Quantiles = Field(default_factory=Quantiles)
    failsafe_deploys: int = 0
    failsafe_deploys_30d: int = 0
    last_failsafe_deploy: datetime | None = None
    daily: list[DayPoint] = Field(default_factory=list)


class FleetTotals(BaseModel):
    runs: int = 0
    finished: int = 0
    success_rate: float | None = None
    ci: Quantiles = Field(default_factory=Quantiles)
    queue: Quantiles = Field(default_factory=Quantiles)
    failsafe_deploys: int = 0
    cold: int = 0
    warm: int = 0
    cached: int = 0


class FleetOut(Meta):
    repos: list[FleetRepo] = Field(default_factory=list)
    totals: FleetTotals = Field(default_factory=FleetTotals)


# ----------------------------------------------------------------- timing


class RunPoint(BaseModel):
    at: datetime
    v: float
    number: int
    status: str
    state: str | None = None  # cold | warm | cached | ran


class Distribution(BaseModel):
    repo_id: int
    repo: str
    name: str
    n: int = 0
    p10: float | None = None
    p25: float | None = None
    p50: float | None = None
    p75: float | None = None
    p90: float | None = None
    p95: float | None = None
    max: float | None = None
    points: list[RunPoint] = Field(default_factory=list)


class StepTiming(BaseModel):
    repo: str
    name: str
    workflow: str
    step: str
    n: int
    p50: float | None = None
    p95: float | None = None
    max: float | None = None
    share: float | None = None  # of the workflow's p50, for the per-repo breakdown


class QueuePoint(BaseModel):
    at: datetime
    v: float
    repo: str
    number: int


class QueueDay(BaseModel):
    day: date
    n: int
    p50: float | None = None
    p95: float | None = None


class ConcurrencyPoint(BaseModel):
    t: datetime
    running_max: int
    running_avg: float
    waiting_max: int


class Concurrency(BaseModel):
    cap: int
    bucket_s: int
    peak: int = 0
    peak_at: datetime | None = None
    at_cap_share: float | None = None
    busy_share: float | None = None
    waiting_peak: int = 0
    series: list[ConcurrencyPoint] = Field(default_factory=list)


class CacheRepo(BaseModel):
    repo: str
    name: str
    traces: int
    pipelines: int
    ops: int
    cached: int
    ratio: float | None = None


class CachePoint(BaseModel):
    at: datetime
    repo: str
    number: int
    ratio: float
    ops: int


class CacheStats(BaseModel):
    ratio: float | None = None
    ops: int = 0
    cached: int = 0
    traces: int = 0
    repos: list[CacheRepo] = Field(default_factory=list)
    points: list[CachePoint] = Field(default_factory=list)


class TimingOut(Meta):
    distributions: list[Distribution] = Field(default_factory=list)
    steps: list[StepTiming] = Field(default_factory=list)
    queue: list[QueuePoint] = Field(default_factory=list)
    queue_daily: list[QueueDay] = Field(default_factory=list)
    concurrency: Concurrency
    cache: CacheStats = Field(default_factory=CacheStats)


# ----------------------------------------------------------------- lanes


class LaneStats(BaseModel):
    n: int = 0
    finished: int = 0
    success_rate: float | None = None
    p50: float | None = None
    p95: float | None = None
    queue_p50: float | None = None
    workflows: list[str] = Field(default_factory=list)


class LaneRepo(BaseModel):
    repo: str
    name: str
    gha_ci: LaneStats = Field(default_factory=LaneStats)
    wp_ci: LaneStats = Field(default_factory=LaneStats)
    # Woodpecker runs that did work: a cached run (identical tree) takes seconds
    # and would flatter the comparison with GitHub Actions, which never caches a run.
    wp_ci_ran: LaneStats = Field(default_factory=LaneStats)
    wp_ci_cached: int = 0
    gha_deploy: LaneStats = Field(default_factory=LaneStats)
    wp_deploy: LaneStats = Field(default_factory=LaneStats)


class LanesOut(Meta):
    gha_connected: bool = False
    gha_synced_at: datetime | None = None
    repos: list[LaneRepo] = Field(default_factory=list)


# ----------------------------------------------------------------- engine


class EngineLatest(BaseModel):
    at: datetime | None = None
    cpu_pct: float | None = None
    iowait_pct: float | None = None
    mem_used: float | None = None
    mem_total: float | None = None
    disk_used: float | None = None
    disk_total: float | None = None
    load1: float | None = None
    ncpu: int | None = None
    engine_active: bool | None = None
    agents_active: int | None = None
    mirror_age_s: float | None = None
    cache_bytes: float | None = None
    uptime_s: float | None = None
    wp_running: int | None = None
    wp_pending: int | None = None
    workers: int | None = None


class EnginePoint(BaseModel):
    t: datetime
    cpu_pct: float | None = None
    mem_pct: float | None = None
    disk_used: float | None = None
    load1: float | None = None
    wp_running: float | None = None
    wp_pending: float | None = None


class EngineOut(BaseModel):
    configured: bool = True
    hours: float
    since: datetime
    until: datetime
    collecting_since: datetime | None = None
    source: str | None = None
    problems: list[str] = Field(default_factory=list)
    latest: EngineLatest = Field(default_factory=EngineLatest)
    series: list[EnginePoint] = Field(default_factory=list)
    bucket_s: int = 60
    workers: int | None = None
    peaks: dict[str, float | None] = Field(default_factory=dict)

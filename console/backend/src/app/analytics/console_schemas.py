"""Browser contract for the console pages (Now, Runs, Repo, Run story)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.analytics.schemas import DayPoint, LaneRepo, Quantiles, StepTiming
from app.schemas import PipelineSummary, QueueOut, RepoSummary, Step


class Typical(BaseModel):
    cls: str  # pr | main | deploy | step
    n: int = 0
    p50: float | None = None
    p95: float | None = None


class RepoHealth(BaseModel):
    state: str  # healthy | flaky | failing | idle
    success_rate_7d: float | None = None
    success_rate_30d: float | None = None
    failing_streak: int = 0
    last_main_number: int | None = None
    last_main_status: str | None = None
    last_main_at: datetime | None = None
    runs_7d: int = 0


class RunPointOut(BaseModel):
    number: int
    at: datetime
    duration_s: float
    ci_s: float | None = None
    deploy_s: float | None = None
    status: str
    kind: str
    cls: str
    ci_state: str | None = None


class DeployEvent(BaseModel):
    lane: str  # woodpecker | github-actions
    at: datetime
    sha: str | None = None
    outcome: str  # deployed | failed | canceled | running
    duration_s: float | None = None
    number: int | None = None  # Woodpecker pipeline
    run_id: int | None = None  # GitHub Actions run
    workflow: str | None = None
    trigger: str | None = None
    url: str | None = None


class FailsafeReadiness(BaseModel):
    ready: bool
    watched: bool
    deploy_workflows: list[str] = Field(default_factory=list)
    target: str | None = None
    switch: str | None = None  # on | off | None (unknown)
    switch_at: datetime | None = None
    lane: str | None = None  # github-actions | woodpecker
    mode: str | None = None
    interlock: str = "unarmed"  # armed | unarmed
    last_deploy_number: int | None = None
    last_deploy_at: datetime | None = None
    last_deploy_trigger: str | None = None
    deploys: int = 0
    gaps: list[str] = Field(default_factory=list)


class Attention(BaseModel):
    severity: str  # critical | warning | info
    key: str
    title: str
    detail: str | None = None
    route: str | None = None
    at: datetime | None = None
    repo_id: int | None = None
    repo: str | None = None  # full name, when the item is about one repo
    number: int | None = None  # the run, when the item is about one run


# ----------------------------------------------------------------- /api/now


class LiveRun(BaseModel):
    run: PipelineSummary
    elapsed_s: float | None = None
    typical_s: float | None = None  # p50 of this repo's successful runs of the same class
    typical_cls: str | None = None
    steps_total: int = 0
    steps_done: int = 0
    current_step: str | None = None
    current_workflow: str | None = None


class StripRun(BaseModel):
    number: int
    status: str
    duration_s: float | None = None
    kind: str | None = None
    at: datetime | None = None


class RepoTile(BaseModel):
    repo: RepoSummary
    health: RepoHealth
    ci_p50: float | None = None
    deploy_p50: float | None = None
    failsafe_deploys_30d: int = 0
    last_failsafe_deploy: datetime | None = None
    switch: str | None = None
    strip: list[StripRun] = Field(default_factory=list)


class Slots(BaseModel):
    cap: int
    running: int = 0
    pending: int = 0
    waiting_on_deps: int = 0
    agents_online: int | None = None
    agents_total: int | None = None
    paused: bool = False


class EngineGlance(BaseModel):
    at: datetime | None = None
    cpu_pct: float | None = None
    mem_pct: float | None = None
    disk_pct: float | None = None
    cache_bytes: float | None = None
    engine_active: bool | None = None


class PulsePoint(BaseModel):
    t: datetime  # hour start
    runs: int = 0
    failed: int = 0
    deployed: int = 0


class NowOut(BaseModel):
    generated_at: datetime
    configured: bool = True  # analytics store available
    slots: Slots
    queue: QueueOut | None = None
    live: list[LiveRun] = Field(default_factory=list)
    attention: list[Attention] = Field(default_factory=list)  # the CI system itself, right now
    failing: list[Attention] = Field(default_factory=list)  # red main lines + approvals, newest first
    repos: list[RepoTile] = Field(default_factory=list)
    activity: list[PipelineSummary] = Field(default_factory=list)
    engine: EngineGlance | None = None
    today: dict[str, int] = Field(default_factory=dict)
    pulse: list[PulsePoint] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------- /api/runs


class RunsOut(BaseModel):
    configured: bool = True
    runs: list[PipelineSummary] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    next_offset: int | None = None
    problems: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------- /api/repos/{id}/insights


class RepoInsightsOut(BaseModel):
    configured: bool = True
    days: int
    since: datetime
    until: datetime
    repo: RepoSummary
    health: RepoHealth
    ci_pr: Quantiles = Field(default_factory=Quantiles)
    ci_main: Quantiles = Field(default_factory=Quantiles)
    ci_cold: Quantiles = Field(default_factory=Quantiles)
    ci_warm: Quantiles = Field(default_factory=Quantiles)
    ci_cached: Quantiles = Field(default_factory=Quantiles)
    deploy: Quantiles = Field(default_factory=Quantiles)
    queue: Quantiles = Field(default_factory=Quantiles)
    runs: int = 0
    points: list[RunPointOut] = Field(default_factory=list)
    daily: list[DayPoint] = Field(default_factory=list)
    deploys: list[DeployEvent] = Field(default_factory=list)
    failsafe: FailsafeReadiness
    compare: LaneRepo | None = None
    steps: list[StepTiming] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------- /api/pipelines/{repo}/{n}/context


class GhaRun(BaseModel):
    run_id: int
    workflow: str
    kind: str
    event: str | None = None
    status: str | None = None
    conclusion: str | None = None
    duration_s: float | None = None
    url: str


class RunContextOut(BaseModel):
    configured: bool = True
    cls: str
    typical: Typical
    ci_typical: Typical
    deploy_typical: Typical
    steps: dict[str, Typical] = Field(default_factory=dict)
    previous: PipelineSummary | None = None
    gha: list[GhaRun] = Field(default_factory=list)
    readiness: FailsafeReadiness | None = None
    problems: list[str] = Field(default_factory=list)


__all__ = ["Step"]

"""Response models. These are the browser-facing contract, never upstream
passthrough, so nothing secret (agent tokens, PATs) can leak by accident."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class UpstreamStatus(BaseModel):
    key: str
    label: str
    state: Literal["connected", "error", "unconfigured", "demo"]
    detail: str | None = None
    latency_ms: int | None = None
    checked_at: datetime
    env_hint: list[str] = Field(default_factory=list)


class Problem(BaseModel):
    upstream: str
    reason: str
    detail: str


class User(BaseModel):
    email: str
    name: str | None = None
    picture: str | None = None
    admin: bool = False
    auth_mode: str = "none"


# ----------------------------------------------------------------- pipelines


class PipelineSummary(BaseModel):
    repo_id: int
    repo: str
    number: int
    status: str
    event: str | None = None
    # Target branch for pull requests (Woodpecker's `branch`), else the pushed branch.
    branch: str | None = None
    ref: str | None = None
    # Pull-request pipelines only: PR number and the head (source) branch.
    pr_number: int | None = None
    source_branch: str | None = None
    commit: str | None = None
    message: str | None = None
    author: str | None = None
    author_avatar: str | None = None
    created: datetime | None = None
    started: datetime | None = None
    finished: datetime | None = None
    duration_s: float | None = None
    forge_url: str | None = None
    commit_url: str | None = None
    woodpecker_url: str | None = None
    # What the run is (app.services.runkind): how it started and what it did.
    trigger: str | None = None  # webhook | watcher | reconcile | manual | cron | deployment
    kind: str | None = None  # first_deploy | deploy | watcher | reconcile | manual | cron | pr | push | tag
    # From the analytics collector once the run finished (None until then / without a DB).
    deploy_outcome: str | None = None  # deployed | skipped | off | failed | unknown
    ci_state: str | None = None  # cold | warm | cached | ran
    queue_s: float | None = None
    ci_s: float | None = None
    deploy_s: float | None = None


class RepoSummary(BaseModel):
    id: int
    full_name: str
    owner: str | None = None
    name: str | None = None
    forge_url: str | None = None
    active: bool = True
    last_pipeline: PipelineSummary | None = None
    # Failsafe lane: where this repo deploys and which GitHub workflow the watcher guards.
    target: str | None = None
    deploy_workflows: list[str] = Field(default_factory=list)
    watched: bool = False


class Step(BaseModel):
    id: int
    pid: int | None = None
    ppid: int | None = None
    name: str
    state: str
    type: str | None = None
    exit_code: int | None = None
    error: str | None = None
    started: datetime | None = None
    finished: datetime | None = None
    duration_s: float | None = None


class Workflow(BaseModel):
    id: int
    pid: int | None = None
    name: str
    state: str
    error: str | None = None
    started: datetime | None = None
    finished: datetime | None = None
    duration_s: float | None = None
    agent_id: int | None = None
    steps: list[Step] = Field(default_factory=list)


class PipelineDetail(PipelineSummary):
    workflows: list[Workflow] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class ReposOut(BaseModel):
    upstream: UpstreamStatus
    problem: Problem | None = None
    repos: list[RepoSummary] = Field(default_factory=list)


class PipelinesOut(BaseModel):
    upstream: UpstreamStatus
    problem: Problem | None = None
    repo: RepoSummary | None = None
    pipelines: list[PipelineSummary] = Field(default_factory=list)
    page: int = 1
    has_more: bool = False


class PipelineOut(BaseModel):
    upstream: UpstreamStatus
    problem: Problem | None = None
    repo: RepoSummary | None = None
    pipeline: PipelineDetail | None = None


class LogLine(BaseModel):
    line: int
    time: int | None = None
    text: str
    type: int | None = None


class StepLogsOut(BaseModel):
    problem: Problem | None = None
    lines: list[LogLine] = Field(default_factory=list)
    truncated: bool = False


class QueueOut(BaseModel):
    available: bool
    pending: int = 0
    waiting_on_deps: int = 0
    running: int = 0
    workers: int = 0
    paused: bool = False
    agents_online: int | None = None
    agents_total: int | None = None


# ----------------------------------------------------------------- traces


class TraceSummary(BaseModel):
    trace_id: str
    root_name: str | None = None
    service: str | None = None
    # `woodpecker.pipeline` resource attribute, when the producer stamped one.
    pipeline: str | None = None
    start: datetime | None = None
    duration_ms: float | None = None
    span_count: int | None = None


class SpanEvent(BaseModel):
    name: str
    offset_ms: float
    attributes: dict[str, str] = Field(default_factory=dict)


class Span(BaseModel):
    span_id: str
    parent_id: str | None = None
    name: str
    # Dagger call arguments decoded from `dagger.io/dag.call` (`["npm", "ci"]`).
    call: str | None = None
    service: str | None = None
    offset_ms: float
    duration_ms: float
    status: Literal["ok", "error", "unset"] = "unset"
    status_message: str | None = None
    cached: bool = False
    internal: bool = False
    passthrough: bool = False
    encapsulate: bool = False
    encapsulated: bool = False
    canceled: bool = False
    message: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    events: list[SpanEvent] = Field(default_factory=list)


class Trace(BaseModel):
    trace_id: str
    start: datetime
    duration_ms: float
    services: list[str] = Field(default_factory=list)
    resource: dict[str, str] = Field(default_factory=dict)
    spans: list[Span] = Field(default_factory=list)
    truncated: bool = False


class TraceSearchOut(BaseModel):
    upstream: UpstreamStatus
    problem: Problem | None = None
    query: str | None = None
    traces: list[TraceSummary] = Field(default_factory=list)


class TraceOut(BaseModel):
    upstream: UpstreamStatus
    problem: Problem | None = None
    trace: Trace | None = None


class SpanLog(BaseModel):
    span_id: str | None = None
    offset_ms: float | None = None
    stream: str | None = None
    text: str


class TraceLogsOut(BaseModel):
    upstream: UpstreamStatus
    problem: Problem | None = None
    logs: list[SpanLog] = Field(default_factory=list)
    truncated: bool = False


# ----------------------------------------------------------------- overview


class LaneHealth(BaseModel):
    key: Literal["pipelines"]
    state: Literal["healthy", "busy", "degraded", "down", "unconfigured"]
    headline: str
    detail: str | None = None


class Activity(BaseModel):
    lane: Literal["pipelines"]
    title: str
    repo: str | None = None
    status: str
    branch: str | None = None
    commit: str | None = None
    started: datetime | None = None
    finished: datetime | None = None
    duration_s: float | None = None
    route: str | None = None
    external_url: str | None = None


class PipelinesSummary(BaseModel):
    repos_active: int = 0
    running: int = 0
    pending: int = 0
    recent_success: int = 0
    recent_failed: int = 0
    recent_total: int = 0


class OverviewOut(BaseModel):
    upstreams: list[UpstreamStatus]
    lanes: list[LaneHealth]
    pipelines: PipelinesSummary | None = None
    queue: QueueOut | None = None
    activity: list[Activity] = Field(default_factory=list)
    generated_at: datetime


# ----------------------------------------------------------------- webhook health


class WebhookReconciler(BaseModel):
    role: str  # primary | secondary
    host: str
    alive: bool
    last_tick_at: datetime | None = None
    last_success_at: datetime | None = None
    github_ok: bool = False
    woodpecker_ok: bool = False
    standby: bool = False  # secondary waiting behind a live primary
    repos: int = 0


class WebhookRepoFailures(BaseModel):
    repo: str
    failed_24h: int
    deliveries_24h: int


class WebhookHealthOut(BaseModel):
    state: Literal["ok", "degraded", "down", "unknown", "unconfigured"]
    detail: str | None = None
    last_delivery_at: datetime | None = None
    deliveries_24h: int = 0
    failed_24h: int = 0
    redelivered_24h: int = 0
    reconciled_24h: int = 0
    missing_now: int = 0
    oldest_missing_s: int = 0
    reconcilers: list[WebhookReconciler] = Field(default_factory=list)
    failing_repos: list[WebhookRepoFailures] = Field(default_factory=list)


# ----------------------------------------------------------------- engines (Now page)


class EngineAgentOut(BaseModel):
    id: int
    name: str
    capacity: int = 0
    running: int = 0
    online: bool = False
    # Woodpecker "no_schedule": connected but taking no new work.
    paused: bool = False
    last_contact: datetime | None = None


class EngineTodayOut(BaseModel):
    pipelines: int = 0
    failed: int = 0
    # Busy slot minutes: every workflow's run time summed (parallel workflows each count).
    minutes: float = 0.0
    # Pipeline wall minutes: first workflow start to last workflow end, per pipeline.
    wall_minutes: float = 0.0
    # Workflows still running past engines.OPEN_WORKFLOW_MAX_S (capped there, not to now).
    hung: int = 0


class EngineHostOut(BaseModel):
    key: str
    label: str
    host: str
    nodename: str | None = None
    # False: the engine is known only from its Woodpecker agents (no node_exporter address).
    metrics: bool = True
    reachable: bool = False
    problem: str | None = None
    engine_active: bool | None = None
    engine_uptime_s: float | None = None
    # From the engine's textfile metrics, where the VM exports them.
    sessions: int | None = None
    execs: int | None = None
    engine_mem: float | None = None
    engine_mem_max: float | None = None
    oom_kills: int | None = None
    # Every kernel OOM kill on the VM (CI containers, engine, agents...) in the last 24 h / 7 d,
    # and the last one's unix time; None where the VM does not export them.
    vm_oom_kills_24h: int | None = None
    vm_oom_kills_7d: int | None = None
    last_oom_kill: float | None = None
    cache_entries: int | None = None
    agent_units: int | None = None
    cpu_pct: float | None = None
    iowait_pct: float | None = None
    ncpu: int | None = None
    load1: float | None = None
    mem_used: float | None = None
    mem_total: float | None = None
    disk_used: float | None = None
    disk_total: float | None = None
    # Engine cache size (exported metric, or its own mount's usage) and that mount's size.
    cache_bytes: float | None = None
    cache_total: float | None = None
    uptime_s: float | None = None
    agents: list[EngineAgentOut] = Field(default_factory=list)
    # Slots of this engine's online agents, and workflows running on them.
    slots: int = 0
    running: int = 0
    today: EngineTodayOut = Field(default_factory=EngineTodayOut)


class EngineQueueOut(BaseModel):
    available: bool = False
    pending: int = 0
    waiting_on_deps: int = 0
    running: int = 0
    idle_workers: int = 0
    capacity: int = 0
    paused: bool = False


class EnginesOut(BaseModel):
    generated_at: datetime
    since: datetime
    # ENGINE_HOSTS | ENGINE_NODE_EXPORTER_URL | unconfigured | demo
    source: str
    engines: list[EngineHostOut] = Field(default_factory=list)
    unassigned_agents: list[EngineAgentOut] = Field(default_factory=list)
    queue: EngineQueueOut = Field(default_factory=EngineQueueOut)
    today: EngineTodayOut = Field(default_factory=EngineTodayOut)
    problems: list[str] = Field(default_factory=list)

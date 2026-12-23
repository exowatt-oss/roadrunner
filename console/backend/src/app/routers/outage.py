"""Outage Monitor API: watcher state, timeline, backtest, and the SSO-gated override."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import User as PlatformUser
from app.config import Settings, get_settings
from app.deps import get_current_user
from app.roadrunner import QUIET_EVENT_KINDS
from app.watcher import notify
from app.watcher.backtest import RESULTS_PATH
from app.watcher.sources import now_utc
from app.watcher.store import Store
from app.watcher.tick import SIGNAL_LABELS, repo_configs, run_tick, watch_config

router = APIRouter(prefix="/outage", dependencies=[Depends(get_current_user)], tags=["outage"])

Mode = Literal["auto", "force_on", "force_off", "force_on_outage"]
# Expected waiting states (an app repo not named yet): kept in the store and /events, not on the Failsafe page.
QUIET = list(QUIET_EVENT_KINDS)


class SignalOut(BaseModel):
    key: str
    label: str
    state: Literal["ok", "bad", "unknown"]
    detail: str = ""


class RepoOut(BaseModel):
    repo: str
    deploy_workflow: str
    deploy_workflows: list[str] = []
    secret: str | None = None  # last value the watcher applied to ci_failsafe_deploy
    secret_applied_at: datetime | None = None
    # Default deploy lane (watch_repo_lanes): roadrunner_first repos are always switched on
    # and their GitHub Actions deploy is disabled unless they fell back (app.watcher.lanes).
    lane_mode: Literal["gha_first", "roadrunner_first"] = "gha_first"
    lane: Literal["github-actions", "roadrunner"] | None = None  # where a roadrunner_first repo deploys now


class WorkflowOut(BaseModel):
    """One row of the deploy-workflow ledger (watch_gha_workflows)."""

    repo: str
    workflow: str
    phase: Literal["window", "restore", "done", "pinned"]  # pinned: owned by a Roadrunner-first repo
    baseline_state: str  # GitHub state when the lane turned on; only 'active' is ever re-enabled
    baseline_at: datetime
    state: str | None = None
    state_at: datetime | None = None
    disabled_by: str | None = None  # agent (observed) | watcher (force_on_outage)
    disabled_at: datetime | None = None
    restored_at: datetime | None = None
    last_error: str | None = None


class EventOut(BaseModel):
    id: int
    at: datetime
    kind: str
    actor: str
    repo: str | None = None
    sha: str | None = None
    message: str
    notify: str | None = None  # disabled | dry_run | enabled


class Thresholds(BaseModel):
    trip_samples: int
    clear_minutes: float
    missing_run_minutes: float
    stuck_queued_minutes: float
    tick_seconds: int = 60


class SlackOut(BaseModel):
    mode: str
    channel: str | None = None


class OutageOut(BaseModel):
    configured: bool
    problems: list[str] = Field(default_factory=list)
    mode: Mode = "auto"
    mode_actor: str | None = None
    mode_reason: str | None = None
    mode_changed_at: datetime | None = None
    mode_expires_at: datetime | None = None  # an override returns to auto then
    override_max_hours: float = 3
    tripped: bool = False
    bad_streak: int = 0
    healthy_since: datetime | None = None
    auto_changed_at: datetime | None = None
    effective: bool = False
    effective_changed_at: datetime | None = None
    lane: Literal["github-actions", "woodpecker"] = "github-actions"
    last_sample_at: datetime | None = None
    stale: bool = True
    actuate: bool = False
    guard_until: datetime | None = None
    signals: list[SignalOut] = Field(default_factory=list)
    thresholds: Thresholds
    repos: list[RepoOut] = Field(default_factory=list)
    slack: SlackOut
    events: list[EventOut] = Field(default_factory=list)
    # Ledger rows worth a look: disabled during the window (pending or restored) or not
    # active at baseline (human-disabled, never re-enabled). Full ledger: /outage/workflows.
    workflows: list[WorkflowOut] = Field(default_factory=list)


class SampleOut(BaseModel):
    at: datetime
    bad: bool
    tripped: bool
    effective: bool
    mode: str
    states: dict[str, str]


class TimelineOut(BaseModel):
    since: datetime
    until: datetime
    samples: list[SampleOut]
    events: list[EventOut]


class OverrideIn(BaseModel):
    mode: Mode
    reason: str = Field(min_length=3, max_length=300)
    confirm: bool


@lru_cache
def _store(dsn: str) -> Store:
    s = Store(dsn)
    s.migrate()
    return s


def _maybe_store(settings: Settings) -> Store | None:
    dsn = settings.database_url.get_secret_value()
    return _store(dsn) if dsn else None


def _event_out(e: dict) -> EventOut:
    data = e.get("data") or {}
    if isinstance(data, str):
        data = json.loads(data)
    n = data.get("notify")
    return EventOut(
        id=e["id"],
        at=e["at"],
        kind=e["kind"],
        actor=e["actor"],
        repo=e.get("repo"),
        sha=e.get("sha"),
        message=e["message"],
        notify=n.get("mode") if isinstance(n, dict) else None,
    )


def _thresholds(s: Settings) -> Thresholds:
    c = watch_config(s)
    return Thresholds(
        trip_samples=c.trip_samples,
        clear_minutes=c.clear_after.total_seconds() / 60,
        missing_run_minutes=c.missing_run_after.total_seconds() / 60,
        stuck_queued_minutes=c.stuck_queued_after.total_seconds() / 60,
    )


@router.get("", response_model=OutageOut)
def get_outage() -> OutageOut:
    s = get_settings()
    slack = SlackOut(mode=notify.mode(s), channel=s.slack_channel or None)
    problems = []
    if not s.failsafe_app_key_b64.get_secret_value():
        problems.append("GitHub App key not set (probes unknown, no actuation)")
    if not s.woodpecker_token.get_secret_value():
        problems.append("Woodpecker token not set (no actuation)")
    repo_errors: list[str] = []
    configs = repo_configs(s, repo_errors)
    problems.extend(repo_errors)
    store = _maybe_store(s)
    if store is None:
        return OutageOut(
            configured=False,
            problems=["DATABASE_URL not set", *problems],
            thresholds=_thresholds(s),
            slack=slack,
            repos=[
                RepoOut(repo=r.repo, deploy_workflow=r.deploy_workflow, deploy_workflows=list(r.deploy_workflows))
                for r in configs
            ],
            actuate=s.watch_actuate,
            override_max_hours=s.watch_override_max_hours,
        )
    st = store.load()
    latest = store.latest_sample()
    now = now_utc()
    signals = [SignalOut(**sig) for sig in (latest["signals"] if latest else [])]
    if not signals:
        signals = [SignalOut(key=k, label=v, state="unknown", detail="no sample yet") for k, v in SIGNAL_LABELS.items()]
    repos = []
    lane_rows = {r["repo"]: r for r in store.lanes()}
    for r in configs:
        a = st.applied.get(r.repo) or {}
        lr = lane_rows.get(r.repo) or {}
        rf = lr.get("mode") == "roadrunner_first"
        repos.append(
            RepoOut(
                repo=r.repo,
                deploy_workflow=r.deploy_workflow,
                deploy_workflows=list(r.deploy_workflows),
                secret=a.get("value"),
                secret_applied_at=datetime.fromisoformat(a["at"]) if a.get("at") else None,
                lane_mode="roadrunner_first" if rf else "gha_first",
                lane=("github-actions" if lr.get("fallback_since") else "roadrunner") if rf else None,
            )
        )
    expires = None
    if st.mode != "auto" and st.mode_changed_at:
        expires = st.mode_changed_at + timedelta(hours=s.watch_override_max_hours)
    return OutageOut(
        configured=True,
        problems=problems,
        mode=st.mode,
        mode_actor=st.mode_actor,
        mode_reason=st.mode_reason,
        mode_changed_at=st.mode_changed_at,
        mode_expires_at=expires,
        override_max_hours=s.watch_override_max_hours,
        tripped=st.auto.tripped,
        bad_streak=st.auto.bad_streak,
        healthy_since=st.auto.healthy_since,
        auto_changed_at=st.auto.changed_at,
        effective=st.effective,
        effective_changed_at=st.effective_changed_at,
        lane="woodpecker" if st.effective else "github-actions",
        last_sample_at=latest["at"] if latest else None,
        stale=not latest or now - latest["at"] > timedelta(minutes=3),
        actuate=s.watch_actuate,
        guard_until=st.guard_until if st.guard_until and st.guard_until > now else None,
        signals=signals,
        thresholds=_thresholds(s),
        repos=repos,
        slack=slack,
        events=[_event_out(e) for e in store.events(limit=30, exclude=QUIET)],
        workflows=[
            WorkflowOut(**w)
            for w in store.ledger()
            if w["phase"] != "pinned" and (w["disabled_by"] or w["baseline_state"] != "active")
        ],
    )


@router.get("/workflows", response_model=list[WorkflowOut])
def get_workflows() -> list[WorkflowOut]:
    """The deploy-workflow ledger: what the watcher will re-enable (phase 'restore', or
    'window' with disabled_by) and what it never touches (baseline not 'active')."""
    store = _maybe_store(get_settings())
    return [WorkflowOut(**w) for w in store.ledger()] if store else []


@router.get("/timeline", response_model=TimelineOut)
def get_timeline(hours: Annotated[float, Query(gt=0, le=24 * 30)] = 24) -> TimelineOut:
    s = get_settings()
    now = now_utc()
    since = now - timedelta(hours=hours)
    store = _maybe_store(s)
    if store is None:
        return TimelineOut(since=since, until=now, samples=[], events=[])
    samples = [
        SampleOut(
            at=r["at"],
            bad=r["bad"],
            tripped=r["tripped"],
            effective=r["effective"],
            mode=r["mode"],
            states={sig["key"]: sig["state"] for sig in r["signals"]},
        )
        for r in store.samples(since, limit=int(hours * 60) + 10)
    ]
    return TimelineOut(
        since=since, until=now, samples=samples, events=[_event_out(e) for e in store.events(since, 500, exclude=QUIET)]
    )


@router.get("/events", response_model=list[EventOut])
def get_events(limit: Annotated[int, Query(ge=1, le=1000)] = 200) -> list[EventOut]:
    store = _maybe_store(get_settings())
    return [_event_out(e) for e in store.events(limit=limit)] if store else []


@router.get("/backtest")
def get_backtest() -> dict:
    return json.loads(RESULTS_PATH.read_text())


@router.post("/override", response_model=OutageOut)
def set_override(
    body: OverrideIn,
    background: BackgroundTasks,
    user: Annotated[PlatformUser, Depends(get_current_user)],
) -> OutageOut:
    if not body.confirm:
        raise HTTPException(400, "confirm must be true")
    if user.is_bot:
        raise HTTPException(403, "overrides need a signed-in person, not a bot identity")
    s = get_settings()
    store = _maybe_store(s)
    if store is None:
        raise HTTPException(503, "watcher database not configured")
    store.set_mode(body.mode, user.email, body.reason.strip(), now_utc())
    # Apply now instead of waiting for the next scheduled tick (the lease keeps it single).
    background.add_task(run_tick, s, store=store, trigger="override")
    return get_outage()

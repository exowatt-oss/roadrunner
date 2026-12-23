"""Roadrunner onboarding API (``app.roadrunner``): one idempotent call puts an
acme-org repo on Roadrunner; the list feeds the watcher and the Failsafe page.

    curl -fsS -X POST https://ci.example.com/api/roadrunner/repos \\
      -H "Authorization: Bearer $(gcloud auth print-identity-token)" \\
      -H 'Content-Type: application/json' -d '{"repo": "acme-org/<name>"}'
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import roadrunner
from app.auth import User as PlatformUser
from app.auth import is_admin
from app.config import get_settings
from app.deps import get_current_user
from app.routers.outage import _maybe_store
from app.routers.roadrunner_mode import start_drill
from app.watcher import lanes, primary_guard, primary_lanes
from app.watcher.sources import Woodpecker, WoodpeckerError, now_utc
from app.watcher.tick import repo_configs, run_tick

router = APIRouter(prefix="/roadrunner", dependencies=[Depends(get_current_user)], tags=["roadrunner"])


class OnboardIn(BaseModel):
    repo: str = Field(description="acme-org/<name> (or another ROADRUNNER_EXTRA_ORGS org)")
    mode: Literal["primary", "ci"] = Field(
        default="primary", description="primary: Roadrunner builds and deploys every push to main; ci: checks only"
    )
    deploy: bool = Field(default=True, description="primary: start a pipeline on main now (a new app's first deploy)")


class StepOut(BaseModel):
    name: str
    status: str
    detail: str = ""


class PipelineOut(BaseModel):
    number: int
    sha: str | None = None
    cicd_url: str
    woodpecker_url: str


class OnboardOut(BaseModel):
    repo: str
    mode: str
    branch: str
    woodpecker_repo_id: int
    forge_id: int
    hook_id: int | None = None
    deploy_workflows: str = ""
    pipeline: PipelineOut | None = None
    steps: list[StepOut]
    warnings: list[str] = []


class RoadrunnerRepoOut(BaseModel):
    repo: str
    mode: str
    branch: str
    woodpecker_repo_id: int | None = None
    deploy_workflows: str = ""
    created_by: str
    created_at: datetime
    updated_at: datetime
    last_check: dict[str, Any] = {}
    cicd_url: str | None = None


class OffboardOut(BaseModel):
    repo: str
    steps: list[StepOut]


def _clients():
    s = get_settings()
    store = _maybe_store(s)
    if store is None:
        raise HTTPException(503, "console database not configured")
    tok = s.github_bot_token.get_secret_value()
    wtok = s.woodpecker_token.get_secret_value()
    if not tok or not wtok or not s.woodpecker_url:
        raise HTTPException(503, "Roadrunner onboarding is not configured (GITHUB_BOT_TOKEN / WOODPECKER_TOKEN)")
    return s, store, tok, wtok


def _refusal(e: roadrunner.OnboardError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content={"detail": e.body()})


@router.post("/repos", response_model=OnboardOut, responses={409: {"description": "needs_admin_grant"}})
def onboard_repo(body: OnboardIn, user: Annotated[PlatformUser, Depends(get_current_user)]):
    """Put a repo on Roadrunner (idempotent). Needs rr-woodpecker-bot as a repo admin
    first, the 409 answer carries the exact ``gh`` command; the grant is removed again."""
    if user.is_bot:
        raise HTTPException(403, "onboarding needs a signed-in person, not a bot identity")
    s, store, tok, wtok = _clients()
    gh = roadrunner.BotGitHub(s.github_api_url, tok, timeout=15)
    wp = Woodpecker(s.woodpecker_url, wtok, timeout=20)
    try:
        return roadrunner.onboard(
            s, store, gh, wp, repo=body.repo, mode=body.mode, deploy=body.deploy, actor=user.email, now=now_utc()
        )
    except roadrunner.OnboardError as e:
        return _refusal(e)
    except roadrunner.BotGitHubError as e:
        return JSONResponse(status_code=502, content={"detail": {"error": "github", "message": str(e)}})
    except WoodpeckerError as e:
        return JSONResponse(status_code=502, content={"detail": {"error": "woodpecker", "message": str(e)}})
    finally:
        gh.close()
        wp.close()


@router.get("/repos", response_model=list[RoadrunnerRepoOut])
def list_repos() -> list[RoadrunnerRepoOut]:
    s = get_settings()
    store = _maybe_store(s)
    if store is None:
        return []
    out = []
    for r in store.roadrunner_repos():
        out.append(
            RoadrunnerRepoOut(
                repo=r["repo"],
                mode=r["mode"],
                branch=r["branch"],
                woodpecker_repo_id=r["wp_repo_id"],
                deploy_workflows=r["deploy_workflows"],
                created_by=r["created_by"],
                created_at=r["created_at"],
                updated_at=r["updated_at"],
                last_check=r["last_check"] or {},
                cicd_url=f"{s.public_url}/repos/{r['wp_repo_id']}" if r["wp_repo_id"] else None,
            )
        )
    return out


@router.delete("/repos/{owner}/{name}", response_model=OffboardOut)
def offboard_repo(owner: str, name: str, user: Annotated[PlatformUser, Depends(get_current_user)]):
    """Deactivate the repo in Woodpecker and drop it from the inventory (the person who
    onboarded it, or a Roadrunner admin)."""
    if user.is_bot:
        raise HTTPException(403, "offboarding needs a signed-in person, not a bot identity")
    s = get_settings()
    store = _maybe_store(s)
    wtok = s.woodpecker_token.get_secret_value()
    if store is None or not wtok or not s.woodpecker_url:
        raise HTTPException(503, "Roadrunner is not configured")
    wp = Woodpecker(s.woodpecker_url, wtok, timeout=20)
    tok = s.github_bot_token.get_secret_value()
    gh = roadrunner.BotGitHub(s.github_api_url, tok, timeout=15) if tok else None
    try:
        return roadrunner.offboard(
            s, store, wp, repo=f"{owner}/{name}", actor=user.email, now=now_utc(), gh=gh, admin=is_admin(user, s)
        )
    except roadrunner.OnboardError as e:
        return _refusal(e)
    except roadrunner.BotGitHubError as e:
        return JSONResponse(status_code=502, content={"detail": {"error": "github", "message": str(e)}})
    except WoodpeckerError as e:
        return JSONResponse(status_code=502, content={"detail": {"error": "woodpecker", "message": str(e)}})
    finally:
        wp.close()
        if gh is not None:
            gh.close()


# ---------------------------------------------------------------- Roadrunner-first watched repos
# app.watcher.lanes: a WATCH_REPOS repo whose default deploy lane is Roadrunner, with GitHub
# Actions as the automatic fallback. The next watcher tick applies a change (started here).


class LaneWorkflowOut(BaseModel):
    workflow: str
    phase: str
    baseline_state: str  # GitHub state when it was pinned; only 'active' is ever re-enabled
    state: str | None = None
    state_at: datetime | None = None
    disabled_at: datetime | None = None
    restored_at: datetime | None = None
    last_error: str | None = None


class LaneOut(BaseModel):
    repo: str
    mode: Literal["gha_first", "roadrunner_first"]
    lane: Literal["roadrunner", "github-actions"] | None = None  # roadrunner_first: where it deploys now
    reason: str | None = None
    updated_by: str
    updated_at: datetime
    armed_at: datetime | None = None
    fallback_since: datetime | None = None
    fallback_sha: str | None = None
    fallback_reason: str | None = None
    fallback_cause: str | None = None  # repo | outage | fleet | fleet_ci_red
    held: bool = False
    drill_until: datetime | None = None
    drill_by: str | None = None
    drill_kind: str | None = None
    last_check: dict[str, Any] = {}
    switch: str | None = None  # ci_failsafe_deploy as last applied
    workflows: list[LaneWorkflowOut] = []


class LaneCandidateOut(BaseModel):
    repo: str
    deploy_workflows: list[str]
    blocked: str | None = None  # why it cannot be Roadrunner-first (None = it can)


class RoadrunnerHealthOut(BaseModel):
    down: bool = False
    detail: str | None = None
    checked_at: datetime | None = None
    changed_at: datetime | None = None
    bad_streak: int = 0
    good_streak: int = 0
    bad_since: datetime | None = None
    platform_down: bool = False
    platform_detail: str | None = None
    platform_checked_at: datetime | None = None


class LaneThresholds(BaseModel):
    fallback_minutes: float
    stuck_minutes: float
    resume_minutes: float
    hold_after: int
    down_minutes: float
    down_samples: int
    up_samples: int
    drill_max_minutes: int


class FleetModeOut(BaseModel):
    mode: Literal["roadrunner", "gha"] = "roadrunner"
    reason: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None


class LanesOut(BaseModel):
    fleet: FleetModeOut = FleetModeOut()
    health: RoadrunnerHealthOut
    thresholds: LaneThresholds
    repos: list[LaneOut]
    candidates: list[LaneCandidateOut]


class LaneIn(BaseModel):
    mode: Literal["gha_first", "roadrunner_first"]
    reason: str = Field(min_length=3, max_length=300)
    confirm: bool


class DrillIn(BaseModel):
    minutes: int = Field(ge=0, le=480, description="0 ends a running drill")
    reason: str = Field(min_length=3, max_length=300)
    kind: Literal["deploy", "outage"] = Field(
        default="deploy",
        description="deploy: switch off, the next push must fall back; outage: simulated Roadrunner outage of "
        "this repo (fails over after ROADRUNNER_DOWN_MINUTES)",
    )


def _lane_out(row: dict, ledger: list[dict], applied: dict) -> LaneOut:
    rf = row["mode"] == lanes.ROADRUNNER_FIRST
    a = applied.get(row["repo"]) or {}
    return LaneOut(
        repo=row["repo"],
        mode=row["mode"],
        lane=("github-actions" if row["fallback_since"] else "roadrunner") if rf else None,
        reason=row["reason"],
        updated_by=row["updated_by"],
        updated_at=row["updated_at"],
        armed_at=row["armed_at"],
        fallback_since=row["fallback_since"],
        fallback_sha=row["fallback_sha"],
        fallback_reason=row["fallback_reason"],
        fallback_cause=row.get("fallback_cause"),
        held=row["held"],
        drill_until=row["drill_until"],
        drill_by=row["drill_by"],
        drill_kind=row.get("drill_kind"),
        last_check=row["last_check"] or {},
        switch=a.get("value"),
        workflows=[LaneWorkflowOut(**{k: w[k] for k in LaneWorkflowOut.model_fields}) for w in ledger],
    )


def _lanes_store():
    s = get_settings()
    store = _maybe_store(s)
    if store is None:
        raise HTTPException(503, "console database not configured")
    return s, store


@router.get("/lanes", response_model=LanesOut)
def list_lanes() -> LanesOut:
    """Every watched repo's default deploy lane, Roadrunner's health, and which repos may
    become Roadrunner-first."""
    s, store = _lanes_store()
    errs: list[str] = []
    configs = repo_configs(s, errs)
    rows = store.lanes()
    ledger: dict[str, list[dict]] = {}
    for w in store.ledger():
        ledger.setdefault(w["repo"], []).append(w)
    applied = store.load().applied
    primary = {r["repo"].lower() for r in store.roadrunner_repos()}
    rf = {r["repo"] for r in rows if r["mode"] == lanes.ROADRUNNER_FIRST}
    h = store.rr_health()
    f = store.fleet()
    return LanesOut(
        fleet=FleetModeOut(**{k: f.get(k) for k in FleetModeOut.model_fields if f.get(k) is not None}),
        health=RoadrunnerHealthOut(**{k: h.get(k) for k in RoadrunnerHealthOut.model_fields if h.get(k) is not None}),
        thresholds=LaneThresholds(
            fallback_minutes=s.roadrunner_first_fallback_minutes,
            stuck_minutes=s.roadrunner_first_stuck_minutes,
            resume_minutes=s.roadrunner_first_resume_minutes,
            hold_after=s.roadrunner_first_hold_after,
            down_minutes=s.roadrunner_down_minutes,
            down_samples=s.roadrunner_down_samples,
            up_samples=s.roadrunner_up_samples,
            drill_max_minutes=s.roadrunner_drill_max_minutes,
        ),
        repos=[_lane_out(r, [w for w in ledger.get(r["repo"], []) if w["phase"] == "pinned"], applied) for r in rows],
        candidates=[
            LaneCandidateOut(
                repo=rc.repo,
                deploy_workflows=list(rc.deploy_workflows),
                blocked=lanes.eligibility(rc, rc.repo.lower() in primary),
            )
            for rc in configs
            if rc.repo not in rf
        ],
    )


def _watched(s, repo: str):
    for rc in repo_configs(s, []):
        if rc.repo.lower() == repo.lower():
            return rc
    return None


@router.put("/lanes/{owner}/{name}", response_model=LaneOut)
def set_lane(
    owner: str,
    name: str,
    body: LaneIn,
    background: BackgroundTasks,
    user: Annotated[PlatformUser, Depends(get_current_user)],
) -> LaneOut:
    """Make a watched repo Roadrunner-first (or GitHub Actions-first again). Setting
    roadrunner_first on a repo that already is re-arms it (clears a hold)."""
    if not body.confirm:
        raise HTTPException(400, "confirm must be true")
    if user.is_bot:
        raise HTTPException(403, "changing a deploy lane needs a signed-in person, not a bot identity")
    s, store = _lanes_store()
    rc = _watched(s, f"{owner}/{name}")
    repo = rc.repo if rc else f"{owner}/{name}"
    if body.mode == lanes.ROADRUNNER_FIRST:
        primary = any(r["repo"].lower() == repo.lower() for r in store.roadrunner_repos())
        why = lanes.eligibility(rc, primary)
        if why:
            raise HTTPException(422, f"{repo} cannot be Roadrunner-first: {why}")
    elif store.lane(repo) is None:
        raise HTTPException(404, f"{repo} has no lane setting (it is GitHub Actions-first already)")
    store.lane_set_mode(repo, body.mode, user.email, body.reason.strip(), now_utc())
    background.add_task(run_tick, s, store=store, trigger="lane")
    row = store.lane(repo)
    return _lane_out(row, [w for w in store.ledger_repo(repo) if w["phase"] == "pinned"], store.load().applied)


@router.put("/primary-fallback/{owner}/{name}", response_model=LaneOut)
def set_primary_fallback(
    owner: str,
    name: str,
    body: LaneIn,
    background: BackgroundTasks,
    user: Annotated[PlatformUser, Depends(get_current_user)],
) -> LaneOut:
    """Explicit primary opt-in; manual emergency baseline and registry stay unchanged."""
    if not body.confirm:
        raise HTTPException(400, "confirm must be true")
    if user.is_bot:
        raise HTTPException(403, "changing primary fallback needs a signed-in person")
    s, store = _lanes_store()
    repo = f"{owner}/{name}"
    if repo not in primary_lanes.PRIMARY_REPOS:
        raise HTTPException(422, "outside the reviewed standalone-primary population")
    if body.mode == lanes.ROADRUNNER_FIRST:
        token = s.github_bot_token.get_secret_value()
        if not token or not s.woodpecker_url or not s.woodpecker_token.get_secret_value():
            raise HTTPException(503, "primary fallback evidence sources are not configured")
        source = roadrunner.BotGitHub(s.github_api_url, token, timeout=15)
        try:
            primary_lanes.enroll(
                store,
                source,
                repo,
                user.email,
                body.reason,
                now_utc(),
                confirm=True,
                authorize=primary_guard.authorize,
                watched=[rc.repo for rc in repo_configs(s, [])],
            )
        except primary_lanes.EnrollmentError as e:
            raise HTTPException(422, str(e)) from e
        except roadrunner.BotGitHubError as e:
            raise HTTPException(503, "primary fallback metadata could not be verified") from e
        finally:
            source.close()
    else:
        if store.lane(repo) is None:
            raise HTTPException(404, "primary fallback is not enrolled")
        store.lane_set_mode(repo, body.mode, user.email, body.reason.strip(), now_utc())
    background.add_task(run_tick, s, store=store, trigger="primary-fallback")
    return _lane_out(
        store.lane(repo),
        [w for w in store.ledger_repo(repo) if w["phase"] == "pinned"],
        store.load().applied,
    )


@router.post("/lanes/{owner}/{name}/drill", response_model=LaneOut)
def lane_drill(
    owner: str,
    name: str,
    body: DrillIn,
    background: BackgroundTasks,
    user: Annotated[PlatformUser, Depends(get_current_user)],
) -> LaneOut:
    """Failure drill (Roadrunner admins): for ``minutes`` the watcher sets the repo's
    ci_failsafe_deploy off, so Roadrunner deploys nothing and the GitHub Actions fallback must
    take over. ``minutes: 0`` ends it."""
    s, store = _lanes_store()
    if not is_admin(user, s):
        raise HTTPException(403, "failure drills are for Roadrunner admins (ROADRUNNER_ADMINS)")
    if f"{owner}/{name}" in primary_lanes.PRIMARY_REPOS:
        raise HTTPException(422, "standalone primary has no switch-gated failure drill")
    row = store.lane(f"{owner}/{name}")
    if row is None or row["mode"] != lanes.ROADRUNNER_FIRST:
        raise HTTPException(409, f"{owner}/{name} is not Roadrunner-first")
    if body.minutes > s.roadrunner_drill_max_minutes:
        raise HTTPException(422, f"at most {s.roadrunner_drill_max_minutes} minutes")
    row = start_drill(store, row, body.kind, body.minutes, body.reason.strip(), user.email, now_utc())
    background.add_task(run_tick, s, store=store, trigger="lane-drill")
    row = store.lane(row["repo"])
    return _lane_out(row, [w for w in store.ledger_repo(row["repo"]) if w["phase"] == "pinned"], store.load().applied)

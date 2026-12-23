"""Deploy mode: one switch per repo and one for the fleet (``gh rr mode``; Failsafe page).

    GET  /api/roadrunner/mode[?repo=Owner/name]           the fleet switch, health, every lane
    POST /api/roadrunner/mode {"scope": "repo"|"all", "repo": …, "mode": "gha"|"roadrunner",
                               "reason": …, "dry_run": false, "confirm": true}
    POST /api/roadrunner/mode/drill {"repo": …, "kind": "outage"|"deploy", "minutes": N, "reason": …}
    POST /api/roadrunner/mode/primary {"repo": …, "reason": …, "deploy": false}   onboard as Roadrunner-primary
    POST /api/roadrunner/mode/ci {"repo": …, "reason": …}   onboard as Roadrunner ci (checks only; a primary
                               repo downgrades: no more deploy checks, its leftover lanes retire)

Modes: ``gha`` = GitHub Actions deploys (its deploy workflow enabled, Roadrunner's deploy
switched off); ``roadrunner`` = Roadrunner-first (Roadrunner deploys, GitHub Actions is the
automatic fallback). Per repo this is ``watch_repo_lanes`` (the same rows as
``PUT /api/roadrunner/lanes``); fleet-wide it is ``watch_fleet``: ``gha`` puts every
Roadrunner-first lane on its GitHub Actions fallback and suppresses auto-resume until the fleet
switch is ``roadrunner`` again. Auth: ``app.mode_auth`` (GitHub token or SSO; admins write).
Every change is idempotent and logged (``lane_mode`` / ``fleet_mode`` events, actor + reason).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from app.config import get_settings
from app.mode_auth import Actor, mode_actor, require_admin
from app.routers.outage import _maybe_store
from app.watcher import lanes, primary_lanes
from app.watcher.sources import now_utc
from app.watcher.tick import repo_configs, run_tick

router = APIRouter(prefix="/roadrunner/mode", tags=["roadrunner-mode"])

Mode = Literal["gha", "roadrunner"]


class FleetOut(BaseModel):
    mode: Mode = "roadrunner"
    reason: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None


class ProbeOut(BaseModel):
    down: bool = False
    detail: str | None = None
    checked_at: datetime | None = None
    bad_since: datetime | None = None
    changed_at: datetime | None = None


class HealthOut(BaseModel):
    roadrunner: ProbeOut
    platform: ProbeOut  # shared deploy target: alert only, no failover


class FailoverOut(BaseModel):
    down_minutes: float
    min_samples: int
    up_samples: int
    resume_minutes: float
    platform_probed: bool
    active: bool  # Roadrunner down now: every Roadrunner-first lane is on GitHub Actions


class WorkflowOut(BaseModel):
    workflow: str
    baseline_state: str
    state: str | None = None


class RepoModeOut(BaseModel):
    repo: str
    setting: Literal["roadrunner_first", "gha_first", "primary", "none"]
    mode: Literal["roadrunner", "github-actions"]
    why: str
    fallback_cause: str | None = None
    fallback_since: datetime | None = None
    fallback_reason: str | None = None
    held: bool = False
    drill_until: datetime | None = None
    drill_kind: str | None = None
    eligible: str | None = None  # why it cannot be Roadrunner-first (None = it can)
    reason: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None
    head: dict[str, Any] = {}
    workflows: list[WorkflowOut] = []


class ModeOut(BaseModel):
    fleet: FleetOut
    health: HealthOut
    failover: FailoverOut
    counts: dict[str, int]
    repos: list[RepoModeOut]
    repo: RepoModeOut | None = None
    actor: dict[str, Any]


class ModeIn(BaseModel):
    scope: Literal["repo", "all"]
    repo: str | None = Field(default=None, description="Owner/name (scope=repo)")
    mode: Mode
    reason: str | None = Field(default=None, max_length=300)
    dry_run: bool = False
    confirm: bool = Field(default=False, description="required for scope=all (not for a dry run)")

    @model_validator(mode="after")
    def _check(self) -> ModeIn:
        if self.scope == "repo" and not (self.repo and "/" in self.repo):
            raise ValueError("scope=repo needs repo: Owner/name")
        if self.mode == "gha" and len((self.reason or "").strip()) < 3:
            raise ValueError("switching to GitHub Actions needs a reason (at least 3 characters)")
        return self


class PlanItem(BaseModel):
    repo: str
    action: str  # fall_back | resume | restore | arm | already | skipped | own_fallback
    detail: str


class ModeChangeOut(BaseModel):
    scope: str
    mode: Mode
    dry_run: bool
    changed: bool
    previous: str
    plan: list[PlanItem]
    skipped: list[PlanItem]
    warnings: list[str] = []
    fleet: FleetOut
    actor: str


class DrillIn(BaseModel):
    repo: str
    kind: Literal["outage", "deploy"] = "outage"
    minutes: int = Field(ge=0, le=480, description="0 ends a running drill")
    reason: str = Field(min_length=3, max_length=300)


def _store():
    s = get_settings()
    store = _maybe_store(s)
    if store is None:
        raise HTTPException(503, "console database not configured")
    return s, store


def _fleet(store) -> FleetOut:
    f = store.fleet()
    return FleetOut(**{k: f.get(k) for k in FleetOut.model_fields if f.get(k) is not None})


def _health(store) -> tuple[HealthOut, dict]:
    h = store.rr_health()
    rr = ProbeOut(
        down=bool(h.get("down")),
        detail=h.get("detail"),
        checked_at=h.get("checked_at"),
        bad_since=h.get("bad_since"),
        changed_at=h.get("changed_at"),
    )
    pf = ProbeOut(
        down=bool(h.get("platform_down")),
        detail=h.get("platform_detail"),
        checked_at=h.get("platform_checked_at"),
        bad_since=h.get("platform_bad_since"),
        changed_at=h.get("platform_changed_at"),
    )
    return HealthOut(roadrunner=rr, platform=pf), h


def _lane_mode(row: dict, fleet_gha: bool, now: datetime) -> tuple[str, str]:
    """(mode, why) of a lane row."""
    if row["mode"] != lanes.ROADRUNNER_FIRST:
        return "github-actions", "set to GitHub Actions-first (" + (row.get("reason") or "no reason") + ")"
    if row.get("fallback_since"):
        cause = row.get("fallback_cause") or lanes.CAUSE_REPO
        held = ", held until re-armed" if row.get("held") else ""
        return "github-actions", f"Roadrunner-first, on its GitHub Actions fallback ({cause}){held}: " + (
            row.get("fallback_reason") or ""
        )
    if fleet_gha:
        return "github-actions", "Roadrunner-first; the fleet switch is moving it to GitHub Actions"
    if row.get("drill_until") and row["drill_until"] > now:
        return "roadrunner", f"Roadrunner-first; {row.get('drill_kind') or 'deploy'} drill running"
    return "roadrunner", "Roadrunner-first: Roadrunner deploys every push; GitHub Actions is the automatic fallback"


def _repo_out(row: dict | None, repo: str, ledger: list[dict], fleet_gha: bool, now: datetime, **kw) -> RepoModeOut:
    wfs = [WorkflowOut(workflow=w["workflow"], baseline_state=w["baseline_state"], state=w["state"]) for w in ledger]
    if row is None:
        return RepoModeOut(repo=repo, workflows=wfs, **kw)
    mode, why = _lane_mode(row, fleet_gha, now)
    return RepoModeOut(
        repo=row["repo"],
        setting=row["mode"],
        mode=mode,
        why=why,
        fallback_cause=row.get("fallback_cause"),
        fallback_since=row.get("fallback_since"),
        fallback_reason=row.get("fallback_reason"),
        held=bool(row.get("held")),
        drill_until=row.get("drill_until"),
        drill_kind=row.get("drill_kind"),
        reason=row.get("reason"),
        updated_by=row.get("updated_by"),
        updated_at=row.get("updated_at"),
        head=row.get("last_check") or {},
        workflows=wfs,
        eligible=kw.get("eligible"),
    )


def _watched(s, repo: str):
    for rc in repo_configs(s, []):
        if rc.repo.lower() == repo.lower():
            return rc
    return None


def _describe(s, store, repo: str, fleet_gha: bool, now: datetime) -> RepoModeOut:
    rc = _watched(s, repo)
    registry = store.roadrunner_repo(repo)
    row = store.lane(repo)
    name = row["repo"] if row else rc.repo if rc else registry["repo"] if registry else repo
    ledger = [w for w in store.ledger_repo(name) if w["phase"] == "pinned"]
    eligible = lanes.eligibility(rc, registry is not None)
    if row is not None:
        return _repo_out(row, name, ledger, fleet_gha, now, eligible=eligible)
    if registry is not None:
        return _repo_out(
            None,
            name,
            ledger,
            fleet_gha,
            now,
            setting="primary",
            mode="roadrunner",
            why=f"Roadrunner-{registry['mode']} (roadrunner_repos): Roadrunner deploys every push to main; "
            "no automatic GitHub Actions fallback (at most a manual emergency deploy)"
            if registry["mode"] == "primary"
            else "Roadrunner ci (roadrunner_repos): checks only; Roadrunner deploys nothing",
            eligible=eligible,
            head=registry.get("last_check") or {},
        )
    if rc is not None:
        return _repo_out(
            None,
            name,
            ledger,
            fleet_gha,
            now,
            setting="gha_first",
            mode="github-actions",
            why="watched, GitHub Actions-first (never flipped): Roadrunner deploys only as the outage failsafe",
            eligible=eligible,
        )
    return _repo_out(
        None,
        name,
        ledger,
        fleet_gha,
        now,
        setting="none",
        mode="github-actions",
        why="not watched (not in WATCH_REPOS) and not Roadrunner-primary",
        eligible=eligible,
    )


@router.get("", response_model=ModeOut)
def get_mode(
    actor: Annotated[Actor, Depends(mode_actor)],
    repo: str | None = Query(default=None, description="Owner/name: that repo's mode too"),
) -> ModeOut:
    s, store = _store()
    now = now_utc()
    fleet = _fleet(store)
    fleet_gha = fleet.mode == "gha"
    health, h = _health(store)
    ledger: dict[str, list[dict]] = {}
    for w in store.ledger("pinned"):
        ledger.setdefault(w["repo"], []).append(w)
    rows = store.lanes()
    repos = [_repo_out(r, r["repo"], ledger.get(r["repo"], []), fleet_gha, now) for r in rows]
    rf = [r for r in repos if r.setting == "roadrunner_first"]
    counts = {
        "roadrunner_first": len(rf),
        "on_roadrunner": sum(r.mode == "roadrunner" for r in rf),
        "on_github_actions": sum(r.mode == "github-actions" for r in rf),
        "held": sum(r.held for r in rf),
        "gha_first": sum(r.setting == "gha_first" for r in repos),
    }
    return ModeOut(
        fleet=fleet,
        health=health,
        failover=FailoverOut(
            down_minutes=s.roadrunner_down_minutes,
            min_samples=s.roadrunner_down_samples,
            up_samples=s.roadrunner_up_samples,
            resume_minutes=s.roadrunner_first_resume_minutes,
            platform_probed=bool(s.deploy_target_health_url),
            active=bool(h.get("down")),
        ),
        counts=counts,
        repos=repos,
        repo=_describe(s, store, repo, fleet_gha, now) if repo else None,
        actor={"id": actor.id, "admin": actor.admin, "via": actor.via},
    )


def _plan_fleet(store, mode: str, health_down: bool) -> tuple[list[PlanItem], list[PlanItem], list[str]]:
    plan: list[PlanItem] = []
    skipped: list[PlanItem] = []
    warnings: list[str] = []
    for r in store.lanes():
        if r["mode"] != lanes.ROADRUNNER_FIRST:
            continue
        repo, cause = r["repo"], r.get("fallback_cause") or lanes.CAUSE_REPO
        if mode == "gha":
            if r.get("fallback_since"):
                plan.append(PlanItem(repo=repo, action="already", detail=f"already on GitHub Actions ({cause})"))
            else:
                plan.append(
                    PlanItem(
                        repo=repo,
                        action="fall_back",
                        detail="Roadrunner switch off; GitHub Actions deploy workflow re-enabled (after any "
                        "Roadrunner deploy in flight finishes); an undeployed HEAD is dispatched once",
                    )
                )
            continue
        verdict = (r.get("last_check") or {}).get("verdict")
        if r.get("held"):
            skipped.append(
                PlanItem(
                    repo=repo,
                    action="skipped",
                    detail=f"held on GitHub Actions ({cause}: {r.get('fallback_reason') or ''}), "
                    f"re-arm it on its own: gh rr mode roadrunner -R {repo}",
                )
            )
        elif r.get("fallback_since") and cause == lanes.CAUSE_FLEET and verdict == "blocked_ci":
            skipped.append(
                PlanItem(
                    repo=repo,
                    action="skipped",
                    detail=f"main CI red ({(r.get('last_check') or {}).get('detail') or verdict}), held on "
                    f"GitHub Actions; re-arm it on its own: gh rr mode roadrunner -R {repo}",
                )
            )
        elif r.get("fallback_since") and cause == lanes.CAUSE_FLEET:
            plan.append(
                PlanItem(
                    repo=repo,
                    action="resume",
                    detail="back to Roadrunner at the next tick where HEAD is deployed, its Roadrunner CI is "
                    "not red and no GitHub Actions deploy is running (red CI: held and reported)",
                )
            )
        elif r.get("fallback_since"):
            plan.append(
                PlanItem(
                    repo=repo,
                    action="own_fallback",
                    detail=f"stays in its own fallback ({cause}); resumes by the usual rules",
                )
            )
        else:
            plan.append(PlanItem(repo=repo, action="already", detail="on Roadrunner"))
    if mode == "roadrunner" and health_down:
        warnings.append(
            "Roadrunner is down right now: lanes stay on GitHub Actions (automatic failover) until it has been "
            "healthy for the resume period"
        )
    return plan, skipped, warnings


def _hold_ci_red(store, skipped: list[PlanItem], now: datetime) -> None:
    for item in skipped:
        row = store.lane(item.repo)
        if row and not row.get("held") and row.get("fallback_cause") == lanes.CAUSE_FLEET:
            store.lane_update(
                row["repo"],
                held=True,
                fallback_cause=lanes.CAUSE_FLEET_CI_RED,
                fallback_reason="main CI red when the fleet switch returned to Roadrunner",
            )


@router.post("", response_model=ModeChangeOut)
def set_mode(
    body: ModeIn,
    background: BackgroundTasks,
    actor: Annotated[Actor, Depends(mode_actor)],
) -> ModeChangeOut:
    """Flip one repo, or the fleet, between GitHub Actions and Roadrunner(-first). Idempotent;
    ``dry_run`` answers what would happen and changes nothing (readers may dry-run)."""
    if not body.dry_run:
        require_admin(actor)
    if body.scope == "all" and not body.dry_run and not body.confirm:
        raise HTTPException(400, {"error": "needs_confirm", "message": "a fleet-wide switch needs confirm: true"})
    s, store = _store()
    now = now_utc()
    reason = (body.reason or "").strip() or "switched back to Roadrunner"
    if body.scope == "all":
        return _set_fleet(s, store, body, reason, actor, now, background)
    return _set_repo(s, store, body, reason, actor, now, background)


def _set_fleet(s, store, body: ModeIn, reason: str, actor: Actor, now, background) -> ModeChangeOut:
    prev = store.fleet().get("mode") or "roadrunner"
    plan, skipped, warnings = _plan_fleet(store, body.mode, bool(store.rr_health().get("down")))
    changed = prev != body.mode
    if not body.dry_run:
        if body.mode == "roadrunner":
            _hold_ci_red(store, skipped, now)
        store.fleet_set(
            body.mode,
            actor.id,
            reason,
            now,
            data={
                "via": actor.via,
                "plan": {a: sum(p.action == a for p in plan) for a in {p.action for p in plan}},
                "skipped": [p.repo for p in skipped],
            },
        )
        if changed:
            background.add_task(run_tick, s, store=store, trigger="fleet-mode")
    return ModeChangeOut(
        scope="all",
        mode=body.mode,
        dry_run=body.dry_run,
        changed=changed,
        previous=prev,
        plan=plan,
        skipped=skipped,
        warnings=warnings,
        fleet=_fleet(store),
        actor=actor.id,
    )


def _set_repo(s, store, body: ModeIn, reason: str, actor: Actor, now, background) -> ModeChangeOut:
    assert body.repo
    fleet = _fleet(store)
    rc = _watched(s, body.repo)
    row = store.lane(body.repo)
    repo = row["repo"] if row else rc.repo if rc else body.repo
    registry = store.roadrunner_repo(repo)
    warnings: list[str] = []
    prev = row["mode"] if row else "gha_first"
    if body.mode == "gha":
        if row is None or row["mode"] != lanes.ROADRUNNER_FIRST:
            item = PlanItem(repo=repo, action="already", detail="already GitHub Actions-first")
            return _repo_answer(body, False, prev, [item], [], warnings, fleet, actor)
        head = row.get("last_check") or {}
        if head.get("verdict") not in lanes.DEPLOYED and head.get("sha"):
            warnings.append(
                f"HEAD {str(head['sha'])[:7]} is not deployed yet ({head.get('verdict')}): a Roadrunner deploy "
                "already past its switch finishes; GitHub Actions does not deploy this HEAD by itself, "
                f"`gh workflow run <deploy workflow> -R {repo} --ref main` if that deploy fails"
            )
        item = PlanItem(
            repo=repo,
            action="restore",
            detail="its deploy workflows that were active before are re-enabled exactly (ledger); "
            "ci_failsafe_deploy follows the outage lane again (off)",
        )
        if not body.dry_run:
            store.lane_set_mode(repo, lanes.GHA_FIRST, actor.id, reason, now)
            background.add_task(run_tick, s, store=store, trigger="mode")
        return _repo_answer(body, True, prev, [item], [], warnings, fleet, actor)
    # → roadrunner
    if repo in primary_lanes.PRIMARY_REPOS:
        raise HTTPException(
            422,
            {
                "error": "primary_fallback",
                "message": f"{repo} is standalone Roadrunner-primary: enroll its fallback with "
                "PUT /api/roadrunner/primary-fallback (verifies the manual emergency workflow)",
            },
        )
    why = lanes.eligibility(rc, registry is not None)
    if why:
        raise HTTPException(422, {"error": "not_eligible", "message": f"{repo} cannot be Roadrunner-first: {why}"})
    if fleet.mode == "gha":
        warnings.append("the fleet switch is on GitHub Actions: this repo stays there until the fleet switch returns")
    if row and row["mode"] == lanes.ROADRUNNER_FIRST and not row.get("fallback_since") and not row.get("held"):
        item = PlanItem(repo=repo, action="already", detail="already Roadrunner-first and on Roadrunner")
        return _repo_answer(body, False, prev, [item], [], warnings, fleet, actor)
    detail = (
        "re-armed: fallback/hold cleared; its GitHub Actions deploy workflow is disabled again (a run in "
        "progress finishes) and ci_failsafe_deploy turned on"
        if row and row["mode"] == lanes.ROADRUNNER_FIRST
        else "Roadrunner-first: ci_failsafe_deploy on; its deploy workflows pinned off (baseline recorded, "
        "restored exactly on switch-back)"
    )
    if not body.dry_run:
        store.lane_set_mode(repo, lanes.ROADRUNNER_FIRST, actor.id, reason, now)
        background.add_task(run_tick, s, store=store, trigger="mode")
    item = PlanItem(repo=repo, action="arm", detail=detail)
    return _repo_answer(body, True, prev, [item], [], warnings, fleet, actor)


def _repo_answer(body, changed, prev, plan, skipped, warnings, fleet, actor) -> ModeChangeOut:
    return ModeChangeOut(
        scope="repo",
        mode=body.mode,
        dry_run=body.dry_run,
        changed=changed,
        previous=prev,
        plan=plan,
        skipped=skipped,
        warnings=warnings,
        fleet=fleet,
        actor=actor.id,
    )


def start_drill(store, repo_row: dict, kind: str, minutes: int, reason: str, actor: str, now: datetime) -> dict:
    """Start (or end, minutes=0) a failure drill on one Roadrunner-first repo. ``deploy``: its
    switch goes off, so the next push misses its Roadrunner deploy. ``outage``: a simulated
    Roadrunner outage of just this repo, through the real debounce (fails over after
    ROADRUNNER_DOWN_MINUTES) and the sustained-health resume after it ends."""
    repo = repo_row["repo"]
    if minutes:
        until = now + timedelta(minutes=minutes)
        store.lane_update(repo, drill_until=until, drill_by=actor, drill_kind=kind, drill_since=now)
        msg = f"{kind} drill until {until:%H:%M:%S}Z: {reason}"
    else:
        running = repo_row.get("drill_until") and repo_row["drill_until"] > now
        if repo_row.get("drill_kind") == "outage" and running:
            store.lane_update(repo, drill_until=now)  # its end is "health back" for the resume gate
        else:
            store.lane_update(repo, drill_until=None, drill_by=None)
        msg = f"drill ended: {reason}"
    store.event("lane_drill", msg, actor=actor, repo=repo, at=now, data={"minutes": minutes, "kind": kind})
    return store.lane(repo)


@router.post("/drill", response_model=RepoModeOut)
def mode_drill(
    body: DrillIn,
    background: BackgroundTasks,
    actor: Annotated[Actor, Depends(mode_actor)],
) -> RepoModeOut:
    """Failover drill on one Roadrunner-first repo (Roadrunner admins; see ``start_drill``)."""
    require_admin(actor)
    s, store = _store()
    row = store.lane(body.repo)
    if body.repo in primary_lanes.PRIMARY_REPOS:
        raise HTTPException(422, "standalone primary has no switch-gated failure drill")
    if row is None or row["mode"] != lanes.ROADRUNNER_FIRST:
        raise HTTPException(409, f"{body.repo} is not Roadrunner-first")
    if body.minutes > s.roadrunner_drill_max_minutes:
        raise HTTPException(422, f"at most {s.roadrunner_drill_max_minutes} minutes")
    now = now_utc()
    row = start_drill(store, row, body.kind, body.minutes, body.reason.strip(), actor.id, now)
    background.add_task(run_tick, s, store=store, trigger="lane-drill")
    ledger = [w for w in store.ledger_repo(row["repo"]) if w["phase"] == "pinned"]
    return _repo_out(row, row["repo"], ledger, store.fleet().get("mode") == "gha", now)


class PrimaryIn(BaseModel):
    repo: str = Field(description="Owner/name (an org Roadrunner onboards)")
    reason: str = Field(min_length=3, max_length=300)
    deploy: bool = Field(default=False, description="also start a pipeline on main now (unless HEAD has one)")


class CiIn(BaseModel):
    repo: str = Field(description="Owner/name (an org Roadrunner onboards)")
    reason: str = Field(min_length=3, max_length=300)


def _onboard_as(actor: Actor, repo: str, mode: str, deploy: bool, reason: str, kind: str, label: str) -> JSONResponse:
    """Run the onboarding of ``POST /api/roadrunner/repos`` for a Roadrunner admin (GitHub token or SSO) and log
    ``kind`` with the actor and reason. Refusals keep their status and code; upstream errors are a 502."""
    require_admin(actor)
    from app import roadrunner
    from app.routers.roadrunner import _clients
    from app.watcher.sources import Woodpecker, WoodpeckerError

    s, store, tok, wtok = _clients()
    gh = roadrunner.BotGitHub(s.github_api_url, tok, timeout=15)
    wp = Woodpecker(s.woodpecker_url, wtok, timeout=20)
    now = now_utc()
    try:
        out = roadrunner.onboard(s, store, gh, wp, repo=repo, mode=mode, deploy=deploy, actor=actor.id, now=now)
    except roadrunner.OnboardError as e:
        return JSONResponse(status_code=e.status, content={"detail": e.body()})
    except (roadrunner.BotGitHubError, WoodpeckerError) as e:
        return JSONResponse(status_code=502, content={"detail": {"error": "upstream", "message": str(e)}})
    finally:
        gh.close()
        wp.close()
    store.event(
        kind,
        f"{out['repo']} → {label} by {actor.id}: {reason.strip()}",
        actor=actor.id,
        repo=out["repo"],
        at=now,
        data={"via": actor.via, "steps": [x["name"] for x in out["steps"]], "warnings": out["warnings"]},
    )
    return JSONResponse(content=jsonable_encoder(out))


@router.post("/primary")
def set_primary(body: PrimaryIn, actor: Annotated[Actor, Depends(mode_actor)]) -> JSONResponse:
    """Make a repo Roadrunner-primary: the onboarding of ``POST /api/roadrunner/repos`` (mode primary) for Roadrunner
    admins with a GitHub token too. A repo that was watched must have left WATCH_REPOS; its lane retires."""
    return _onboard_as(
        actor, body.repo, "primary", body.deploy, body.reason, "roadrunner_primary_set", "Roadrunner-primary"
    )


@router.post("/ci")
def set_ci(body: CiIn, actor: Annotated[Actor, Depends(mode_actor)]) -> JSONResponse:
    """Make a repo Roadrunner ci (checks only, no deploys): the onboarding of ``POST /api/roadrunner/repos``
    (mode ci) for Roadrunner admins. A primary repo downgrades: the watcher stops expecting its deploys and any
    deploy lane left on it retires (step ``primary_retired``)."""
    return _onboard_as(actor, body.repo, "ci", False, body.reason, "roadrunner_ci_set", "Roadrunner ci (checks only)")

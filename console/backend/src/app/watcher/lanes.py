"""Roadrunner-first: watched repos whose *default* deploy lane is Roadrunner.

A WATCH_REPOS repo set to ``roadrunner_first`` (table ``watch_repo_lanes``; API
``PUT /api/roadrunner/lanes/{owner}/{name}``; Failsafe page) is deployed by Roadrunner on
every push to main. The watcher keeps its ``ci_failsafe_deploy`` switch ``on`` and its GitHub
Actions deploy workflow(s) disabled through the deploy-workflow ledger (rows in phase
``pinned``), so switching the repo back restores exactly the workflows that were active. The
ci-dagger interlock still prevents double deploys.

**Fallback to GitHub Actions**, per repo, when

* main's HEAD has no Roadrunner deploy (``ci/failsafe-deploy`` success)
  ``ROADRUNNER_FIRST_FALLBACK_MINUTES`` (10) after the push, its Roadrunner deploy failed, or
  it has been pending ``ROADRUNNER_FIRST_STUCK_MINUTES`` (20); or
* Roadrunner is down, Woodpecker unreachable, no agent online, or no Dagger engine up, for
  ``ROADRUNNER_DOWN_SAMPLES`` ticks in a row (:func:`check_health`):

the watcher re-enables the deploy workflow(s), dispatches the first one for HEAD when HEAD
is not deployed and has no GitHub run yet (``workflow_dispatch``, never in the tick that
enabled it, see ``ENABLE_SETTLE``; a workflow without that trigger gets its latest run
re-run), and raises a ``roadrunner_fallback`` alert. Pushes made
during the fallback trigger GitHub Actions themselves (and Roadrunner, whose interlock then
yields). It disables the workflows again (``roadrunner_resumed``) once Roadrunner is healthy,
no failure drill is running, HEAD is deployed, no GitHub deploy run is active and
``ROADRUNNER_FIRST_RESUME_MINUTES`` (15) have passed, unless the repo fell back
``ROADRUNNER_FIRST_HOLD_AFTER`` (3) times in 24 h: then it stays on GitHub Actions ("held")
until a person re-arms it.

These repos are not part of the global GitHub Actions trip: no probe, hand-off, guard or
outage-window ledger. A GitHub Actions outage while Roadrunner is up changes nothing for them.

**Failure drill** (``POST …/lanes/{owner}/{name}/drill``, Roadrunner admins): until it ends the
watcher sets that repo's ``ci_failsafe_deploy`` to ``off``, so Roadrunner runs CI but deploys
nothing and the fallback has to take over, the end-to-end test of this path.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from app.config import Settings
from app.watcher import rules
from app.watcher.rules import Head, RepoConfig, Run
from app.watcher.sources import GitHubError, WoodpeckerError, ghost_runs
from app.watcher.store import Store

ROADRUNNER_FIRST = "roadrunner_first"
GHA_FIRST = "gha_first"
MODES = (GHA_FIRST, ROADRUNNER_FIRST)
# Fleet-wide switch (watch_fleet): "gha" puts every Roadrunner-first lane on its GitHub Actions
# fallback and suppresses auto-resume until it is "roadrunner" again.
FLEET_RR = "roadrunner"
FLEET_GHA = "gha"
# fallback_cause: why a lane is on GitHub Actions. Only "repo" fallbacks (this repo's deploy
# missed, failed or got stuck) count toward the hold; an outage or the fleet switch never do.
CAUSE_REPO, CAUSE_OUTAGE, CAUSE_FLEET, CAUSE_FLEET_CI_RED = "repo", "outage", "fleet", "fleet_ci_red"
# primary_verdict → watch_heads.settled_by (tick.FINAL_SETTLED: no more reads for the HEAD)
SETTLED_BY = {"deployed": "failsafe", "deployed_gha": "run_ok", "skipped": "skip"}
SETTLED_VERDICT = {v: k for k, v in SETTLED_BY.items()}  # "run" (a run exists) is not final
DEPLOYED = frozenset(SETTLED_BY)
FALLBACK_VERDICTS = frozenset({"missing", "failed", "stuck"})
# A HEAD pushed while GitHub Actions is already enabled gets GitHub's own push run; only
# dispatch it if none showed up after this long.
PUSH_RUN_GRACE = timedelta(minutes=2)
# Re-read a pinned workflow's real GitHub state this often (someone may have flipped it).
REVERIFY = timedelta(minutes=10)
AGENT_ONLINE = timedelta(seconds=90)
# Dispatch no sooner than this after (re-)enabling a workflow (never in the same tick): a
# dispatch 2-4 s after the enable made GitHub create runs that never get a job (ghosts,
# :func:`sources.ghost_runs`). Measured on the wall clock (``_Ctx.time``), not tick starts.
ENABLE_SETTLE = timedelta(seconds=30)
DISABLED = "disabled_manually"


def eligibility(rc: RepoConfig | None, primary: bool = False) -> str | None:
    """Why a watched repo cannot be Roadrunner-first (None = it can)."""
    if primary:
        return "already Roadrunner-primary (roadrunner_repos)"
    if rc is None:
        return "not in WATCH_REPOS (it needs a drilled switch-gated Roadrunner deploy)"
    supported_after = {
        "acme-org/build-matrix-service": ("status:ci/woodpecker/push/ci",),
        "acme-org/network-service": ("tests.yml", "quality.yml", "security-scan.yml"),
    }
    if rc.after and rc.after != supported_after.get(rc.repo.casefold()):
        return "its workflow_run deployment prerequisites have not been reviewed for gate parity"
    return None


# ---------------------------------------------------------------- Roadrunner health


@dataclass
class Health:
    down: bool
    detail: str
    healthy_now: bool | None  # this tick's raw check (None = unknown)
    changed: str | None = None  # "down" | "up" when it flipped this tick
    up_since: datetime | None = None  # last down → up flip (sustained-health resume gate)
    platform_down: bool = False  # deploy target down 5 min: alert only, no new fallbacks
    platform_detail: str = ""


# A gap this long between two samples breaks "continuously unhealthy" (the watcher itself
# was not running): the bad streak starts over.
SAMPLE_GAP = timedelta(minutes=3)


def debounce(
    ok: bool | None,
    now: datetime,
    *,
    down: bool,
    bad: int,
    good: int,
    bad_since: datetime | None,
    last_at: datetime | None,
    down_after: timedelta,
    min_bad: int,
    up_after: int,
) -> tuple[bool, int, int, datetime | None, str | None]:
    """One health sample → (down, bad streak, good streak, bad since, "down"|"up"|None).

    Down only after *every* sample failed for ``down_after`` (and at least ``min_bad`` of
    them): one blip or a flapping service never trips it. Up after ``up_after`` good samples
    in a row. ``None`` (unknown) keeps the streaks; a gap of SAMPLE_GAP restarts a bad one."""
    if ok is True:
        bad, good, bad_since = 0, good + 1, None
    elif ok is False:
        if bad_since is None or bad == 0 or (last_at is not None and now - last_at > SAMPLE_GAP):
            bad, bad_since = 0, now
        bad, good = bad + 1, 0
    changed = None
    if not down and ok is False and bad >= min_bad and bad_since is not None and now - bad_since >= down_after:
        down, changed = True, "down"
    elif down and good >= up_after:
        down, changed = False, "up"
    return down, bad, good, bad_since, changed


def probe_platform(settings: Settings, http: httpx.Client | None = None) -> tuple[bool | None, str]:
    """Is the shared deploy target (DEPLOY_TARGET_HEALTH_URL) answering its health check?"""
    url = getattr(settings, "deploy_target_health_url", "") or ""
    if not url:
        return None, "deploy target not probed"
    own = http is None
    http = http or httpx.Client(timeout=5.0)
    try:
        r = http.get(url)
        if r.status_code != 200:
            return False, f"deploy target health HTTP {r.status_code}"
        try:
            status = (r.json() or {}).get("status")
        except ValueError:
            status = None
        if status not in (None, "ok"):
            return False, f"deploy target health status {str(status)[:40]}"
        return True, "deploy target healthy"
    except httpx.HTTPError as e:
        return False, f"deploy target unreachable ({type(e).__name__})"
    finally:
        if own:
            http.close()


def _contact(a: dict) -> float:
    v = a.get("last_contact")
    if isinstance(v, int | float):
        return float(v)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def probe(settings: Settings, wp, now: datetime, http: httpx.Client | None = None) -> tuple[bool | None, str]:
    """Is Roadrunner up right now? Woodpecker answers, ≥1 agent online with capacity, and:
    when ENGINE_HOSTS lists the engine VMs, ≥1 Dagger engine reachable and up."""
    if wp is None:
        return None, "Woodpecker not configured"
    try:
        agents = wp.agents()
        # An agent whose every slot is busy stops polling, so its last_contact ages while it
        # works: running a workflow counts as online too.
        busy = wp.busy_agents()
    except WoodpeckerError as e:
        return False, f"Woodpecker unreachable ({e})"
    cutoff = (now - AGENT_ONLINE).timestamp()
    # An agent with a required label (`!tier=macos`: the macOS agent) only takes workflows that
    # ask for it, so it is no capacity for the deploy lane and must not keep Roadrunner "up".
    agents = [
        a
        for a in agents
        if isinstance(a, dict) and not any(str(k).startswith("!") for k in (a.get("custom_labels") or {}))
    ]
    online = [
        a
        for a in agents
        if (_contact(a) >= cutoff or a.get("id") in busy) and not a.get("no_schedule") and (a.get("capacity") or 0) > 0
    ]
    if not online:
        return False, f"no Woodpecker agent online ({len(agents)} registered)"
    detail = f"{len(online)} of {len(agents)} agents online"
    from app.services.engines import host_sample, parse_engine_hosts  # light import, pure helpers

    # health=0 engines (a shared host's VM, which yields to other work): never what keeps the lanes up.
    specs = [s for s in (parse_engine_hosts(settings.engine_hosts) if settings.engine_hosts else []) if s.health]
    if not specs:
        return True, detail
    own = http is None
    http = http or httpx.Client(timeout=4.0)
    up, problems = 0, []
    try:
        for sp in specs:
            try:
                r = http.get(sp.url)
                r.raise_for_status()
                if host_sample(r.text).get("engine_active"):
                    up += 1
                else:
                    problems.append(f"{sp.label}: engine not active")
            except httpx.HTTPError as e:
                problems.append(f"{sp.label}: {type(e).__name__}")
    finally:
        if own:
            http.close()
    if not up:
        return False, f"{detail}; no Dagger engine up ({'; '.join(problems)})"
    return True, f"{detail}; {up} of {len(specs)} Dagger engines up"


def _mins(d: timedelta) -> str:
    return f"{int(d.total_seconds() // 60)} min"


def check_health(
    settings: Settings, store: Store, wp, now: datetime, emit, prober=None, platform_prober=None
) -> Health:
    """One health sample of Roadrunner and of the apps platform, debounced (``debounce``;
    ``watch_roadrunner_health``). Roadrunner down → automatic failover of every
    Roadrunner-first lane; deploy target down → alert only (GitHub Actions deploys through
    it too, so failing over cannot help)."""
    ok, detail = (prober or probe)(settings, wp, now)
    row = store.rr_health()
    down_after = timedelta(minutes=float(getattr(settings, "roadrunner_down_minutes", 5)))
    min_bad = int(getattr(settings, "roadrunner_down_samples", 2))
    up_after = int(getattr(settings, "roadrunner_up_samples", 3))
    last_at = row.get("checked_at")
    down, bad, good, bad_since, changed = debounce(
        ok,
        now,
        down=bool(row.get("down")),
        bad=int(row.get("bad_streak") or 0),
        good=int(row.get("good_streak") or 0),
        bad_since=row.get("bad_since"),
        last_at=last_at,
        down_after=down_after,
        min_bad=min_bad,
        up_after=up_after,
    )
    fields: dict[str, Any] = {
        "down": down,
        "bad_streak": bad,
        "good_streak": good,
        "bad_since": bad_since,
        "checked_at": now,
        "detail": detail,
    }
    if changed:
        fields["changed_at"] = now

    pok, pdetail = (platform_prober or probe_platform)(settings)
    p_last = row.get("platform_checked_at")
    pdown, _pbad, pgood, pbad_since, pchanged = debounce(
        pok,
        now,
        down=bool(row.get("platform_down")),
        bad=1 if row.get("platform_bad_since") else 0,
        good=int(row.get("platform_good_streak") or 0),
        bad_since=row.get("platform_bad_since"),
        last_at=p_last,
        down_after=down_after,
        min_bad=1,
        up_after=up_after,
    )
    fields |= {
        "platform_down": pdown,
        "platform_bad_since": pbad_since,
        "platform_good_streak": pgood,
        "platform_checked_at": now,
        "platform_detail": pdetail,
    }
    if pchanged:
        fields["platform_changed_at"] = now
    store.rr_health_save(**fields)
    if changed == "down":
        emit(
            "roadrunner_down",
            f"Roadrunner unhealthy for {_mins(now - bad_since) if bad_since else '?'} ({bad} checks in a row): "
            f"{detail}. Automatic failover: every Roadrunner-first repo falls back to GitHub Actions.",
            now,
            title="Roadrunner down, failing over to GitHub Actions",
            level="warn",
            data={"bad_since": bad_since.isoformat() if bad_since else None, "checks": bad},
        )
    elif changed == "up":
        emit(
            "roadrunner_up",
            f"Roadrunner healthy again ({good} checks): {detail}. Roadrunner-first repos return "
            f"after {settings.roadrunner_first_resume_minutes:g} min of sustained health"
            + (" (not while the fleet switch is on GitHub Actions)" if store.fleet().get("mode") == "gha" else ""),
            now,
            title="Roadrunner up",
            level="ok",
        )
    if pchanged == "down":
        emit(
            "apps_platform_down",
            f"Apps platform deploy target unhealthy for {_mins(now - pbad_since) if pbad_since else '?'}: "
            f"{pdetail}. No failover: GitHub Actions deploys through the same target. "
            "Deploys on both lanes fail until it is back; no new per-repo fallback starts meanwhile.",
            now,
            title="Apps platform down: deploys blocked on both lanes",
            level="warn",
        )
    elif pchanged == "up":
        emit(
            "apps_platform_up",
            f"Apps platform deploy target healthy again: {pdetail}",
            now,
            title="Apps platform up",
            level="ok",
        )
    up_since = None if down else (now if changed == "up" else row.get("changed_at"))
    return Health(
        down=down,
        detail=detail,
        healthy_now=ok,
        changed=changed,
        up_since=up_since,
        platform_down=pdown,
        platform_detail=pdetail,
    )


# ---------------------------------------------------------------- per-repo pass


@dataclass
class _Ctx:
    settings: Settings
    store: Store
    gh: Any
    now: datetime
    health: Health
    shas: dict[str, str]
    settled: dict[str, str]
    emit: Callable[..., None]
    errors: list[str]
    actions: list[str] = field(default_factory=list)
    wp: Any = None
    adapter: Any = None  # standalone-primary metadata/authorization; watched default unchanged
    fleet: dict = field(default_factory=lambda: {"mode": "roadrunner"})
    clock: Callable[[], datetime] | None = None

    def time(self) -> datetime:
        """Wall time now: ``now`` is the tick's start, and a tick can read for minutes first."""
        return self.clock() if self.clock is not None else self.now

    @property
    def fleet_gha(self) -> bool:
        return self.fleet.get("mode") == FLEET_GHA

    @property
    def fallback_after(self) -> timedelta:
        return timedelta(minutes=self.settings.roadrunner_first_fallback_minutes)

    @property
    def stuck_after(self) -> timedelta:
        return timedelta(minutes=self.settings.roadrunner_first_stuck_minutes)

    @property
    def ghost_after(self) -> timedelta:
        return timedelta(minutes=self.settings.watch_stuck_queued_minutes)


def lane_repos(store: Store) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """(rows by repo of every lane setting, pinned ledger rows by repo). A repo with either
    a ``roadrunner_first`` row or pinned rows is handled here and kept out of the global
    WATCH_REPOS logic (pinned rows of a repo switched back are restored here first)."""
    rows = {r["repo"]: r for r in store.lanes()}
    pinned: dict[str, list[dict]] = {}
    for r in store.ledger("pinned"):
        pinned.setdefault(r["repo"], []).append(r)
    return rows, pinned


def managed(rows: dict[str, dict], pinned: dict[str, list[dict]]) -> set[str]:
    return {r for r, row in rows.items() if row["mode"] == ROADRUNNER_FIRST} | set(pinned)


def switch_value(row: dict | None, now: datetime, fleet_gha: bool = False) -> str:
    """ci_failsafe_deploy for a Roadrunner-first repo: on, except during a failure drill or
    while the fleet switch says GitHub Actions (Roadrunner then deploys nothing at all; a
    deploy already past the switch finishes, and the lane waits for it before handing over)."""
    if row and row.get("drill_until") and row["drill_until"] > now:
        return "off"
    if fleet_gha:
        return "off"
    return "on"


def outage_drill(row: dict, now: datetime) -> bool:
    """A failover drill of kind ``outage`` is running for this repo."""
    return bool(row.get("drill_kind") == "outage" and row.get("drill_until") and row["drill_until"] > now)


def repo_health(c: _Ctx, row: dict) -> Health:
    """The health this lane acts on: the real sample, or, during an ``outage`` failover drill
    of this one repo, a simulated outage that started with the drill and goes through the same
    debounce (down once it lasted roadrunner_down_minutes), with health back when it ends."""
    h = c.health
    kind, since, until = row.get("drill_kind"), row.get("drill_since"), row.get("drill_until")
    if kind != "outage" or not since or not until:
        return h
    down_after = timedelta(minutes=float(getattr(c.settings, "roadrunner_down_minutes", 5)))
    if until > c.now:
        down = c.now - since >= down_after
        return Health(
            down=down or h.down,
            detail=f"failover drill: simulated Roadrunner outage since {since:%H:%M}Z"
            + ("" if down else f" (fails over at {(since + down_after):%H:%M}Z)"),
            healthy_now=False,
            platform_down=h.platform_down,
            platform_detail=h.platform_detail,
        )
    # Drill over: "up" at its end, so the sustained-health resume gate counts from there.
    up = max(x for x in (h.up_since, until) if x is not None)
    return Health(
        down=h.down,
        detail=h.detail,
        healthy_now=h.healthy_now,
        up_since=None if h.down else up,
        platform_down=h.platform_down,
        platform_detail=h.platform_detail,
    )


def run_pass(
    settings: Settings,
    store: Store,
    gh,
    now: datetime,
    health: Health,
    rows: dict[str, dict],
    pinned: dict[str, list[dict]],
    configs: dict[str, RepoConfig],
    errors: list[str],
    actions: list[str],
    emit: Callable[..., None],
    pmap: Callable,
    wp=None,
    adapter=None,
    clock: Callable[[], datetime] | None = None,
) -> None:
    """Every Roadrunner-first repo (and every repo switched back with pinned rows)."""
    names = sorted(managed(rows, pinned))
    if not names or gh is None:
        return
    rf = [configs[n] for n in names if n in configs and rows.get(n, {}).get("mode") == ROADRUNNER_FIRST]
    shas: dict[str, str] = {}
    settled: dict[str, str] = {}
    if rf:
        try:
            shas = gh.main_shas(rf)
            settled = store.settled_heads(list(shas.items()))
        except GitHubError as e:
            errors.append(f"roadrunner-first: {e}")
    ctx = _Ctx(settings, store, gh, now, health, shas, settled, emit, errors, wp=wp, adapter=adapter, clock=clock)
    if hasattr(store, "fleet"):  # every real Store; minimal test doubles have no fleet switch
        ctx.fleet = store.fleet()

    def one(name: str) -> None:
        rc = configs.get(name) or RepoConfig(
            repo=name, deploy_workflows=tuple(r["workflow"] for r in pinned.get(name, []))
        )
        row = rows.get(name)
        if row is None or row["mode"] != ROADRUNNER_FIRST or name not in configs:
            why = "switched back to GitHub Actions-first" if name in configs else "no longer in WATCH_REPOS"
            _restore(ctx, rc, pinned.get(name, []), why)
            return
        _repo(ctx, row, rc, pinned.get(name, []))

    for name, err in pmap(one, names, settings.watch_gh_workers):
        if isinstance(err, GitHubError | WoodpeckerError):
            errors.append(f"{name}: roadrunner-first: {err}")
        elif isinstance(err, BaseException):
            raise err
    # Dispatch returns 204 before its run is necessarily queryable. Reconcile later
    # and record the actual run/commit separately from the requested HEAD.
    for event in store.events(since=now - timedelta(minutes=20), limit=200, kinds=["lane_gha_dispatch_requested"]):
        repo, requested = event.get("repo"), event.get("sha")
        if repo not in configs or (event.get("data") or {}).get("how") != "dispatch":
            continue
        # Per request: a ghost retry is observed on its own, after the first send's observation.
        if any(
            o.get("repo") == repo and o.get("sha") == requested
            for o in store.events(since=event["at"], limit=200, kinds=["lane_gha_dispatch_observed"])
        ):
            continue
        try:
            runs = gh.deploy_runs(configs[repo])
            found = [
                r
                for r in runs
                if r.event == "workflow_dispatch"
                and r.created_at >= event["at"] - timedelta(seconds=30)
                and r.head_branch in ("", configs[repo].deploy_branch)
                and (adapter is None or adapter.matches_run(configs[repo], event, r))
            ]
            if found:
                actual = min(found, key=lambda r: r.created_at)
                store.event(
                    "lane_gha_dispatch_observed",
                    "observed actual GitHub fallback run",
                    repo=repo,
                    sha=requested,
                    data={
                        "run": actual.id,
                        "run_sha": actual.head_sha,
                        "requested_sha": requested,
                        "superseded": actual.head_sha != requested,
                    },
                    at=now,
                )
        except GitHubError as e:
            errors.append(f"{repo}: fallback dispatch reconciliation: {e}")
    actions.extend(ctx.actions)


def _restore(c: _Ctx, rc: RepoConfig, pinned: list[dict], why: str) -> None:
    """Leave Roadrunner-first: re-enable every pinned workflow that was active at pin time.

    A workflow whose file was deleted from the repo (GitHub state ``deleted``, or no such
    workflow) has nothing to re-enable: GitHub refuses the enable, and retrying it every
    tick would keep the repo managed forever. Close its ledger row instead."""
    for row in pinned:
        wf = row["workflow"]
        if row["baseline_state"] == "active":
            state = c.gh.workflow_state(rc, wf)
            if state in ("deleted", "not_found"):
                c.store.ledger_update(
                    rc.repo, wf, phase="done", state=state, state_at=c.now, restored_at=c.now, last_error=None
                )
                c.store.event(
                    "lane_restored",
                    f"{wf} no longer exists in the repo ({state}): nothing to re-enable ({why})",
                    repo=rc.repo,
                    data={"workflow": wf, "state": state},
                    at=c.now,
                )
                c.actions.append(f"{rc.repo}: {wf} {state}, nothing to re-enable ({why})")
                continue
            c.gh.set_workflow(rc, wf, enabled=True)
            c.store.ledger_update(
                rc.repo, wf, phase="done", state="active", state_at=c.now, restored_at=c.now, last_error=None
            )
            c.store.event("lane_restored", f"re-enabled {wf} ({why})", repo=rc.repo, data={"workflow": wf}, at=c.now)
            c.actions.append(f"{rc.repo}: re-enabled {wf} ({why})")
        else:
            c.store.ledger_update(
                rc.repo, wf, phase="done", last_error=f"{row['baseline_state']} before: not re-enabled"
            )


def _pin(c: _Ctx, rc: RepoConfig, pinned: list[dict]) -> dict[str, dict]:
    """Pinned ledger rows by workflow, creating the missing ones (baseline = GitHub's state
    now, or the baseline of an open outage window, which the watcher itself may have disabled)."""
    have = {r["workflow"]: r for r in pinned}
    missing = [wf for wf in rc.deploy_workflows if wf not in have]
    if missing:
        existing = {r["workflow"]: r for r in c.store.ledger_repo(rc.repo)}
        for wf in missing:
            ex = existing.get(wf)
            if ex and ex["phase"] in ("window", "restore"):
                base, state = ex["baseline_state"], None
            else:
                base = state = c.gh.workflow_state(rc, wf)
            c.store.ledger_pin(rc.repo, wf, base, state, c.now)
            note = "" if base == "active" else f"; it was {base}: never re-enabled, so no GitHub Actions fallback"
            c.store.event(
                "lane_pinned",
                f"{wf} is now owned by Roadrunner-first (baseline {base}){note}",
                repo=rc.repo,
                data={"workflow": wf, "baseline_state": base},
                at=c.now,
            )
        have = {r["workflow"]: r for r in c.store.ledger_repo(rc.repo) if r["phase"] == "pinned"}
    return have


def _apply(c: _Ctx, rc: RepoConfig, pinned: dict[str, dict], enabled: bool) -> set[str]:
    """Pinned workflows active at baseline → enabled (fallback) or disabled (Roadrunner).
    Returns the workflows it enabled on GitHub this tick."""
    if c.adapter is not None:
        c.adapter.apply(c, rc, pinned, enabled)
        return set()
    done: set[str] = set()
    want = "active" if enabled else DISABLED
    for wf, row in pinned.items():
        if row["baseline_state"] != "active":
            continue
        believed, at = row.get("state"), row.get("state_at")
        stale = not at or c.now - at >= REVERIFY
        if believed == want and not stale:
            continue
        actual = c.gh.workflow_state(rc, wf) if believed == want else believed
        if actual == want:
            c.store.ledger_update(rc.repo, wf, state=want, state_at=c.now, last_error=None)
            continue
        try:
            c.gh.set_workflow(rc, wf, enabled=enabled)
        except GitHubError as e:
            c.store.ledger_update(rc.repo, wf, last_error=str(e)[:300])
            raise
        if enabled:
            done.add(wf)  # restored_at: when GitHub took the enable, for ENABLE_SETTLE
            c.store.ledger_update(rc.repo, wf, state=want, state_at=c.now, restored_at=c.time(), last_error=None)
        else:
            c.store.ledger_update(
                rc.repo,
                wf,
                state=want,
                state_at=c.now,
                disabled_by="roadrunner_first",
                disabled_at=c.now,
                last_error=None,
            )
        verb = "enabled" if enabled else "disabled"
        if believed == want:  # someone flipped it behind the watcher's back
            msg = f"{wf} was {actual}; {verb} it again (lane: {'GitHub Actions fallback' if enabled else 'Roadrunner'})"
        else:
            msg = f"{verb} {wf} ({'GitHub Actions fallback' if enabled else 'Roadrunner deploys'})"
        c.store.event(f"lane_workflow_{verb}", msg, repo=rc.repo, data={"workflow": wf}, at=c.now)
        c.actions.append(f"{rc.repo}: {msg}")
    return done


def _first_wf(rc: RepoConfig, pinned: dict[str, dict]) -> str | None:
    return next((w for w in rc.deploy_workflows if (pinned.get(w) or {}).get("baseline_state") == "active"), None)


def _dispatch(
    c: _Ctx,
    rc: RepoConfig,
    pinned: dict[str, dict],
    head: Head,
    runs: list[Run],
    ghost_at: datetime | None = None,
) -> None:
    """``ghost_at``: HEAD's only exact-SHA runs are ghosts, the newest created then. The held
    claim is taken once more only if that ghost came from it (created after the request)."""
    retry = ghost_at is not None
    if c.adapter is not None:
        c.adapter.dispatch(c, rc, pinned, head, runs)
        return
    wf = _first_wf(rc, pinned)
    if wf is None:
        return
    # GitHub only accepts branch/tag refs. Check the requested SHA is still current,
    # but do not pretend this eliminates the branch-advance race during dispatch.
    current = c.gh.main_head(rc)
    if current.sha != head.sha:
        c.store.event(
            "lane_gha_superseded",
            "branch advanced before fallback dispatch; re-evaluate HEAD",
            repo=rc.repo,
            sha=head.sha,
            data={"current_sha": current.sha},
            at=c.now,
        )
        return
    claimed = retry and c.store.reclaim_lane_dispatch(
        rc.repo, head.sha, wf, c.now, requested_by=ghost_at + timedelta(seconds=30)
    )
    if not claimed and not c.store.claim_lane_dispatch(rc.repo, head.sha, wf, c.now):
        return  # an earlier send may have succeeded before a transport/lease failure
    c.store.event(
        "lane_gha_dispatch_requested",
        "claimed fallback request before external send" + (" (retry: earlier run is a ghost)" if retry else ""),
        repo=rc.repo,
        sha=head.sha,
        data={"workflow": wf, "how": "dispatch"},
        at=c.now,
    )
    how, data = "dispatch", {"workflow": wf, "requested_sha": head.sha, "ref": rc.deploy_branch}
    if not c.gh.dispatch(rc, wf, rc.deploy_branch):
        last = next(
            (
                r
                for r in runs
                if r.head_sha == head.sha
                and r.workflow_path.split("@")[0].rsplit("/", 1)[-1] == wf
                and r.status == "completed"
                and r.event in rules.AUTO_DEPLOY_EVENTS | {"workflow_dispatch"}
            ),
            None,
        )
        if last is None:
            c.store.release_lane_dispatch(rc.repo, head.sha)
            raise GitHubError(f"{wf} has no workflow_dispatch trigger and no exact-SHA run to re-run")
        c.gh.rerun(rc, last.id)
        how, data = "rerun", {"workflow": wf, "run": last.id, "run_sha": last.head_sha, "requested_sha": head.sha}
    if how == "dispatch":
        observed = [
            r
            for r in c.gh.deploy_runs(rc)
            if r.event == "workflow_dispatch" and r.created_at >= c.now - timedelta(seconds=30)
        ]
        if observed:
            actual = max(observed, key=lambda r: r.created_at)
            data.update(run=actual.id, run_sha=actual.head_sha)
            if actual.head_sha != head.sha:
                c.store.event(
                    "lane_gha_superseded",
                    "branch advanced during fallback dispatch; run targets newer HEAD",
                    repo=rc.repo,
                    sha=head.sha,
                    data={"run": actual.id, "run_sha": actual.head_sha},
                    at=c.now,
                )
    what = "dispatched" if how == "dispatch" else f"re-ran run {data['run']} ({str(data['run_sha'])[:7]})"
    if retry:
        what += " again (the earlier run never got a job)"
        data["retry"] = True
    c.store.event(
        "lane_gha_dispatched",
        f"GitHub Actions {wf} {what} for {head.sha[:7]} (fallback)",
        repo=rc.repo,
        sha=head.sha,
        data={**data, "how": how},
        at=c.now,
    )
    c.actions.append(f"{rc.repo}: GitHub Actions {how} {wf} for {head.sha[:7]}")


def _main_ci_red(c: _Ctx, rc: RepoConfig, head: Head) -> bool | None:
    """Did Roadrunner's CI fail for HEAD (newest push/manual pipeline of the commit)? None =
    unreadable. A failed deploy workflow is not CI: only non-deploy workflows count."""
    if c.wp is None:
        return False
    try:
        wid = rc.woodpecker_repo_id or c.wp.repo_id(rc.repo)
        mine = [
            p
            for p in c.wp.pipelines(wid)
            if p.get("commit") == head.sha and p.get("event", "push") in ("push", "manual") and p.get("number")
        ]
        if not mine:
            return False
        newest = max(mine, key=lambda p: p["number"])
        if newest.get("status") in ("running", "pending"):
            return None
        if newest.get("status") not in ("failure", "error", "killed"):
            return False
        flows = (c.wp.pipeline(wid, newest["number"]) or {}).get("workflows") or []
        ci = [w for w in flows if not str(w.get("name", "")).startswith("deploy")]
        if not ci:
            return True
        return any(w.get("state") in ("failure", "error", "killed") for w in ci)
    except WoodpeckerError as e:
        c.errors.append(f"{rc.repo}: Roadrunner CI of {head.sha[:7]}: {e}")
        return None


def _repo(c: _Ctx, row: dict, rc: RepoConfig, pinned_rows: list[dict]) -> None:
    s, store, gh, now, repo = c.settings, c.store, c.gh, c.now, rc.repo
    pinned = c.adapter.baseline(c, rc) if c.adapter is not None else _pin(c, rc, pinned_rows)
    has_gha = any(r["baseline_state"] == "active" for r in pinned.values())
    fallback = row["fallback_since"] is not None
    drill = bool(row["drill_until"] and row["drill_until"] > now)
    health = repo_health(c, row)
    down = health.down
    fleet = c.fleet_gha
    cause = row.get("fallback_cause")
    resume_wait = timedelta(minutes=s.roadrunner_first_resume_minutes)
    # Sustained health: back to Roadrunner only resume_wait after Roadrunner came back up (and,
    # except after a fleet switch-back, resume_wait after the fallback started). Never while the
    # fleet switch says GitHub Actions.
    sustained = health.up_since is None or now - health.up_since >= resume_wait
    resume_ok = (
        fallback
        and not down
        and not drill
        and not fleet
        and sustained
        and (cause == CAUSE_FLEET or now - row["fallback_since"] >= resume_wait)
    )

    # ---- HEAD: cheap when settled and nothing hinges on it
    sha = c.shas.get(repo)
    runs: list[Run] | None = None
    fs = None
    ci_ready = True
    if (
        sha
        and c.settled.get(repo) in SETTLED_VERDICT
        and not rc.status_contexts
        and not down
        and (not fallback or resume_ok)
    ):
        verdict = SETTLED_VERDICT[c.settled[repo]]
        detail = f"{sha[:7]} {'skipped' if verdict == 'skipped' else 'deployed'}"
        head = Head(repo=repo, sha=sha, first_seen_at=now)
    else:
        mh = gh.main_head(rc)
        head = Head(
            repo=repo,
            sha=mh.sha,
            first_seen_at=store.first_seen(repo, mh.sha, now),
            message=mh.message,
            files=mh.files,
            actions_bot=mh.actions_bot,
        )
        fs = gh.failsafe_state(rc, mh.sha)
        if fs != "success" and rc.deploy_workflows:
            runs = gh.deploy_runs(rc, head_sha=mh.sha) if rc.status_contexts else gh.deploy_runs(rc)
        gha_ok = any(
            r.head_sha == head.sha
            and r.conclusion == "success"
            and (
                not rc.after
                or (getattr(gh, "deployment_succeeded", None) is not None and gh.deployment_succeeded(rc, r))
            )
            for r in runs or []
        )
        verdict, detail = rules.primary_verdict(head, fs, gha_ok, now, c.fallback_after, c.stuck_after)
        if verdict in ("waiting", "missing") and not rules.deploy_expected(head, rc.paths_ignore, rc.paths):
            # The GitHub Actions deploy would not run for it either (its paths filter).
            verdict, detail = "skipped", f"{head.sha[:7]} touches no path its deploy workflow runs for"
        if verdict == "deployed_gha":
            detail = f"{head.sha[:7]} deployed by GitHub Actions"
        if rc.after and verdict not in DEPLOYED:
            # Deployment authorization is separate from the global outage probe's OR
            # signal. The source verifies all configured gates for the exact branch SHA.
            gate = getattr(gh, "required_ci_state", None)
            ci = {"state": "waiting", "detail": "required CI gate support is not verified", "ready_at": None}
            if gate is not None:
                try:
                    ci = gate(rc, head.sha)
                except GitHubError as e:
                    c.errors.append(f"{repo}: required CI: {e}")
                    ci["detail"] = "required CI gate could not be read"
            ready_at = ci.get("ready_at")
            ci_ready = ci.get("state") == "ready" and isinstance(ready_at, datetime) and ready_at <= now
            if not ci_ready:
                verdict = "blocked_ci" if ci.get("state") == "failed" else "waiting_ci"
                detail = f"{head.sha[:7]}: {ci.get('detail') or 'waiting for verified required CI'}"
            else:
                # A long-running prerequisite is not missing/stuck deploy infrastructure.
                # Start the deploy grace only after every actual required gate qualified.
                ci_head = Head(
                    repo=repo,
                    sha=head.sha,
                    first_seen_at=max(head.first_seen_at, ready_at),
                    message=head.message,
                )
                verdict, detail = rules.primary_verdict(ci_head, fs, gha_ok, now, c.fallback_after, c.stuck_after)
        if (
            rc.status_contexts
            and verdict not in DEPLOYED
            and any(r.head_sha == head.sha and r.deployment == "unknown" for r in runs or [])
        ):
            verdict, detail = "waiting_ci", f"{head.sha[:7]}: deployment live-SHA proof unreadable"
            ci_ready = False
        if verdict in SETTLED_BY:
            store.settle_head(repo, head.sha, SETTLED_BY[verdict], now)

    # A pending deployment is not abandoned merely because HEAD is old. Confirm
    # Roadrunner's deploy workflow is terminal before enabling the one-way fallback.
    if fs == "pending" and c.wp is not None and verdict not in DEPLOYED:
        try:
            wid = rc.woodpecker_repo_id or c.wp.repo_id(repo)
            matches = [p for p in c.wp.pipelines(wid) if p.get("commit") == head.sha]
            if not matches or any(p.get("status") in ("running", "pending") for p in matches):
                verdict, detail = "deploying", "Roadrunner deployment ownership is live or unconfirmed"
                ci_ready = False
        except WoodpeckerError:
            verdict, detail = "deploying", "Roadrunner deployment ownership cannot be confirmed terminal"
            ci_ready = False

    if c.adapter is not None and verdict not in DEPLOYED:
        authorization = c.adapter.authorize(c, rc, head, fs)
        if authorization.state != "allowed":
            ci_ready = False
            verdict = "blocked_ci" if authorization.state == "blocked" else "waiting_ci"
            detail = f"{head.sha[:7]}: {authorization.reason}"

    # ---- the apps platform is down: GitHub Actions deploys through it too, so a missed/failed
    # Roadrunner deploy does not start a fallback now (it would fail the same way and count
    # toward the hold); it is re-evaluated once the deploy target is back.
    platform_hold = not fallback and not down and not fleet and health.platform_down and verdict in FALLBACK_VERDICTS
    if platform_hold:
        detail = f"{detail}; apps platform down: no fallback (GitHub Actions deploys through it too)"

    # ---- enter the fallback
    entered = False
    if not fallback and (
        (down and ci_ready) or (fleet and ci_ready) or (verdict in FALLBACK_VERDICTS and not platform_hold)
    ):
        if fleet:
            cause = CAUSE_FLEET
            who = c.fleet.get("updated_by") or "?"
            reason = f"fleet switch: GitHub Actions (by {who}: {c.fleet.get('reason') or 'no reason'})"
        elif down:
            cause, reason = CAUSE_OUTAGE, f"Roadrunner down: {health.detail}"
        else:
            cause, reason = CAUSE_REPO, detail + (" (failure drill)" if drill else "")
        store.lane_update(repo, fallback_since=now, fallback_sha=head.sha, fallback_reason=reason, fallback_cause=cause)
        fallback, entered = True, True
        msg = (
            f"{repo}: {reason}; GitHub Actions deploys it"
            + (" until the fleet switch returns to Roadrunner" if fleet else " until Roadrunner is back")
            + ("" if has_gha else ", but its deploy workflow was not active before, so nothing can deploy it")
        )
        if fleet:  # one fleet_mode event covers every repo; log per repo quietly
            store.event("roadrunner_fleet_fallback", msg, repo=repo, sha=head.sha, data={"reason": reason}, at=now)
        elif down and not outage_drill(row, now):  # one roadrunner_down alert covers every repo
            store.event("roadrunner_outage_fallback", msg, repo=repo, sha=head.sha, data={"reason": reason}, at=now)
        elif down:
            c.emit(
                "roadrunner_outage_fallback",
                msg,
                now,
                title=f"Failover drill: {repo} on GitHub Actions",
                level="info",
                repo=repo,
                sha=head.sha,
                data={"reason": reason, "drill": True},
            )
        else:
            c.emit(
                "roadrunner_fallback",
                msg,
                now,
                title=f"Roadrunner-first fallback: {repo}",
                level="warn",
                repo=repo,
                sha=head.sha,
                data={"reason": reason, "verdict": verdict},
            )
        c.actions.append(f"{repo}: fallback to GitHub Actions ({reason})")

    # ---- workflows follow the lane
    enabled_now = _apply(c, rc, pinned, enabled=fallback)

    # A run GitHub never gave a job (queued ≥ M min, 0 jobs) is not an active deploy.
    ghost_cache: dict[str, frozenset[int]] = {}

    def ghosts() -> frozenset[int]:
        if "ids" not in ghost_cache:
            ghost_cache["ids"] = ghost_runs(gh, rc, runs or [], now, c.ghost_after)
        return ghost_cache["ids"]

    # ---- dispatch an undeployed HEAD that GitHub Actions will not pick up by itself
    if fallback and has_gha and ci_ready and verdict not in DEPLOYED and verdict != "deploying":
        runs = runs if runs is not None else gh.deploy_runs(rc)
        live = [r for r in runs if r.id not in ghosts()]
        # Never in the tick that (re-)enabled the workflow, nor within ENABLE_SETTLE of it.
        wf = _first_wf(rc, pinned)
        restored = (pinned.get(wf) or {}).get("restored_at") if wf else None
        settling = c.adapter is None and (
            wf in enabled_now or (isinstance(restored, datetime) and c.time() - restored < ENABLE_SETTLE)
        )
        # HEAD's only runs are ghosts: one more send. The claim's retried_at makes it once,
        # whether or not the earlier send's lane_gha_dispatched audit event was written.
        ghost_at = (
            max((r.created_at for r in runs if r.head_sha == head.sha and r.id in ghosts()), default=None)
            if c.adapter is None and not any(r.head_sha == head.sha for r in live)
            else None
        )
        retry = ghost_at is not None
        # The HEAD that triggered the fallback was pushed while the workflow was disabled:
        # GitHub will never run it. A later push gets GitHub's own push run, give it a moment.
        trigger_sha = head.sha if entered else row["fallback_sha"]
        young = (
            head.sha != trigger_sha
            and now - head.first_seen_at < PUSH_RUN_GRACE
            and not (c.adapter is not None and c.adapter.manual_only)
        )
        if (
            (rc.after or not any(r.head_sha == head.sha for r in live))
            and not any(r.status != "completed" for r in live)
            and not young
            and not settling
            and store.count_events("lane_gha_dispatched", repo, head.sha) < (2 if retry else 1)
        ):
            if rc.after and gh.main_head(rc).sha != head.sha:
                verdict = "waiting_ci"
                detail = f"{head.sha[:7]}: deploy branch advanced; waiting for the new HEAD's required CI"
            else:
                _dispatch(c, rc, pinned, head, runs, ghost_at=ghost_at)

    # ---- leave the fallback
    if fallback and not entered and resume_ok and not row["held"] and verdict in DEPLOYED:
        runs = runs if runs is not None else gh.deploy_runs(rc)
        active = [r for r in runs if r.status != "completed" and r.id not in ghosts()]
        red = _main_ci_red(c, rc, head) if not active and cause == CAUSE_FLEET else False
        if red is None:
            active = ["unknown CI"]  # Roadrunner CI of HEAD unreadable: decide next tick
        elif red:
            why = f"main CI red at {head.sha[:7]} when the fleet switch returned to Roadrunner"
            store.lane_update(repo, held=True, fallback_cause=CAUSE_FLEET_CI_RED, fallback_reason=why)
            c.emit(
                "lane_fleet_skipped",
                f"{repo}: not re-armed, {why}; it stays on GitHub Actions until someone re-arms it "
                f"(gh rr mode roadrunner -R {repo})",
                now,
                title=f"Fleet switch-back skipped {repo} (main CI red)",
                level="warn",
                repo=repo,
                sha=head.sha,
            )
            active = ["held"]
        if not active:
            since = max(now - timedelta(hours=24), row["armed_at"] or now - timedelta(hours=24))
            n = store.count_events_since("roadrunner_fallback", repo, since)
            if n >= s.roadrunner_first_hold_after:
                if not row["held"]:
                    store.lane_update(repo, held=True)
                    c.emit(
                        "roadrunner_fallback_held",
                        f"{repo}: fell back to GitHub Actions {n} times in 24 h; it stays on GitHub Actions until "
                        "someone re-arms Roadrunner-first (Failsafe page)",
                        now,
                        title=f"Roadrunner-first held on GitHub Actions: {repo}",
                        level="warn",
                        repo=repo,
                    )
            else:
                store.lane_update(
                    repo, fallback_since=None, fallback_sha=None, fallback_reason=None, fallback_cause=None
                )
                fallback = False
                _apply(c, rc, pinned, enabled=False)
                c.emit(
                    "roadrunner_resumed",
                    f"{repo}: Roadrunner deploys it again ({head.sha[:7]} deployed; "
                    + (
                        "manual emergency baseline unchanged)"
                        if c.adapter is not None
                        else "GitHub Actions deploy disabled)"
                    ),
                    now,
                    title=f"Roadrunner-first resumed: {repo}",
                    level="ok",
                    repo=repo,
                    sha=head.sha,
                )
                c.actions.append(f"{repo}: back on Roadrunner")

    chk = {
        "sha": head.sha,
        "verdict": verdict,
        "detail": detail,
        "at": now.isoformat(),
        "lane": "github-actions" if fallback else "roadrunner",
        "failsafe_state": fs,
    }
    last = row.get("last_check") or {}
    if (last.get("sha"), last.get("verdict"), last.get("lane")) != (chk["sha"], verdict, chk["lane"]):
        store.lane_update(repo, last_check=chk)

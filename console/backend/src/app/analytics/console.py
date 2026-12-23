"""Pure aggregations for the console pages (Now, Runs, Repo, Run story). Unit-tested.

Inputs are collector rows (``an_pipelines`` / ``an_gha_runs`` dicts) plus live
Woodpecker summaries; outputs are the schemas in :mod:`app.analytics.console_schemas`.
Conventions follow :mod:`app.analytics.report` (window by *created*, success rate
over finished runs, deploy duration only for runs whose interlock deployed).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from app.analytics import classify
from app.analytics.console_schemas import (
    Attention,
    DeployEvent,
    FailsafeReadiness,
    PulsePoint,
    RepoHealth,
    RunPointOut,
    Typical,
)
from app.analytics.report import BAD, FINISHED, OK, PR_EVENTS, q, rate
from app.util import quantile, seconds_between

# ----------------------------------------------------------------- run classes

PR = "pr"
MAIN = "main"
DEPLOY = "deploy"


def run_class(event: str | None, deploy_outcome: str | None) -> str:
    """Which runs a run should be compared with: PR checks, main-line CI, or a real deploy."""
    if deploy_outcome == classify.DEPLOYED:
        return DEPLOY
    if (event or "").lower() in PR_EVENTS:
        return PR
    return MAIN


def typical(rows: list[dict], repo_id: int, cls: str, exclude: int | None = None) -> Typical:
    """p50/p95 total duration of this repo's successful runs of the same class."""
    xs = [
        r["duration_s"]
        for r in rows
        if r["repo_id"] == repo_id
        and r["status"] in OK
        and r.get("duration_s") is not None
        and r["number"] != exclude
        and run_class(r.get("event"), r.get("deploy_outcome")) == cls
    ]
    return Typical(cls=cls, n=len(xs), p50=quantile(xs, 0.5), p95=quantile(xs, 0.95))


def step_typicals(rows: list[dict], repo_id: int, exclude: int | None = None) -> dict[str, Typical]:
    """``workflow/step`` → p50/p95 of successful step runs (this repo, any class)."""
    acc: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r["repo_id"] != repo_id or r["number"] == exclude or r["status"] not in OK:
            continue
        for w in r.get("workflows") or []:
            for s in w.get("steps") or []:
                if s.get("s") == "success" and s.get("a") is not None and s.get("f") is not None:
                    acc[f"{w.get('n')}/{s.get('n')}"].append(float(s["f"] - s["a"]))
    return {k: Typical(cls="step", n=len(v), p50=quantile(v, 0.5), p95=quantile(v, 0.95)) for k, v in acc.items()}


# ----------------------------------------------------------------- repo health


def health(rows: list[dict], repo_id: int, now: datetime) -> RepoHealth:
    """One word for a repo: failing (main is red), flaky, healthy, or idle."""
    mine = sorted(
        (r for r in rows if r["repo_id"] == repo_id),
        key=lambda r: (r.get("created") or now, r["number"]),
    )
    main = [r for r in mine if (r.get("event") or "") not in PR_EVENTS and r["status"] in FINISHED]
    last_main = main[-1] if main else None
    since7, since30 = now - timedelta(days=7), now - timedelta(days=30)

    def sr(since: datetime) -> float | None:
        fin = [r for r in mine if r["status"] in FINISHED and (r.get("created") or now) >= since]
        return rate(sum(r["status"] in OK for r in fin), len(fin))

    s7, s30 = sr(since7), sr(since30)
    streak = 0
    for r in reversed(main):
        if r["status"] in BAD:
            streak += 1
        else:
            break
    recent = [r for r in mine if (r.get("created") or now) >= since7]
    if last_main and last_main["status"] in BAD:
        state = "failing"
    elif not recent:
        state = "idle"
    elif s7 is not None and s7 < 0.8:
        state = "flaky"
    else:
        state = "healthy"
    return RepoHealth(
        state=state,
        success_rate_7d=s7,
        success_rate_30d=s30,
        failing_streak=streak,
        last_main_number=last_main["number"] if last_main else None,
        last_main_status=last_main["status"] if last_main else None,
        last_main_at=(last_main.get("finished") or last_main.get("created")) if last_main else None,
        runs_7d=len(recent),
    )


def points(rows: list[dict], repo_id: int, since: datetime, firsts: dict[int, int]) -> list[RunPointOut]:
    from app.services import runkind

    out = []
    for r in rows:
        if r["repo_id"] != repo_id or not r.get("created") or r["created"] < since:
            continue
        if r.get("duration_s") is None or r["status"] not in FINISHED:
            continue
        trig = r.get("trigger") or runkind.trigger(r.get("event"))
        out.append(
            RunPointOut(
                number=r["number"],
                at=r["created"],
                duration_s=r["duration_s"],
                ci_s=r.get("ci_s"),
                deploy_s=r.get("deploy_s"),
                status=r["status"],
                kind=runkind.kind(r.get("event"), trig, r.get("deploy_outcome"), firsts.get(repo_id) == r["number"]),
                cls=run_class(r.get("event"), r.get("deploy_outcome")),
                ci_state=r.get("ci_state"),
            )
        )
    out.sort(key=lambda p: p.at)
    return out


# ----------------------------------------------------------------- deploys timeline


def deploy_events(
    rows: list[dict],
    gha: list[dict],
    repo_id: int,
    full_name: str,
    since: datetime,
    link=lambda repo_id, number=None: None,
    github_url: str = "https://github.com",
) -> list[DeployEvent]:
    """Every production deploy attempt in the window, both lanes, newest first."""
    out: list[DeployEvent] = []
    for r in rows:
        if r["repo_id"] != repo_id or not r.get("created") or r["created"] < since:
            continue
        if r.get("deploy_outcome") not in (classify.DEPLOYED, classify.FAILED):
            continue
        out.append(
            DeployEvent(
                lane="woodpecker",
                at=r.get("finished") or r["created"],
                sha=r.get("commit"),
                outcome="deployed" if r["deploy_outcome"] == classify.DEPLOYED else "failed",
                duration_s=r.get("deploy_s"),
                number=r["number"],
                trigger=r.get("trigger"),
                url=link(repo_id, r["number"]),
            )
        )
    for g in gha:
        if (g.get("repo") or "").lower() != full_name.lower() or g.get("kind") != "deploy":
            continue
        if g.get("event") in PR_EVENTS or not g.get("created_at") or g["created_at"] < since:
            continue
        concl = g.get("conclusion")
        if g.get("status") != "completed":
            outcome = "running"
        elif concl == "success":
            outcome = "deployed"
        elif concl in ("cancelled", "skipped", "neutral"):
            outcome = "canceled"
        else:
            outcome = "failed"
        out.append(
            DeployEvent(
                lane="github-actions",
                at=g.get("updated_at") or g["created_at"],
                sha=g.get("head_sha"),
                outcome=outcome,
                duration_s=seconds_between(g.get("run_started_at"), g.get("updated_at"))
                if g.get("status") == "completed"
                else None,
                run_id=g.get("run_id"),
                workflow=g.get("workflow"),
                url=f"{github_url}/{g['repo']}/actions/runs/{g['run_id']}",
            )
        )
    out.sort(key=lambda e: e.at, reverse=True)
    return out


# ----------------------------------------------------------------- failsafe readiness


def readiness(
    *,
    watched: bool,
    deploy_workflows: list[str],
    target: str | None,
    outage: Any | None,
    full_name: str,
    rows: list[dict],
    repo_id: int,
    app_key: bool,
) -> FailsafeReadiness:
    """Could this repo deploy through the failsafe lane right now, and when did it last prove it?"""
    drills = [r for r in rows if r["repo_id"] == repo_id and r.get("deploy_outcome") == classify.DEPLOYED]
    last = max(drills, key=lambda r: r.get("finished") or r.get("created")) if drills else None
    switch = None
    switch_at = None
    lane = None
    mode = None
    if outage is not None and getattr(outage, "configured", False):
        lane = outage.lane
        mode = outage.mode
        for rp in outage.repos or []:
            if rp.repo.lower() == full_name.lower():
                switch = rp.secret
                switch_at = rp.secret_applied_at
    ready = bool(watched and target and app_key and last)
    gaps = []
    if not watched:
        gaps.append("Not in WATCH_REPOS: the outage watcher won't flip this repo's switch.")
    if not target:
        gaps.append("No failsafe deploy target known for this repo.")
    if not app_key:
        gaps.append("GitHub App key missing: the interlock can't check GitHub Actions.")
    if not last:
        gaps.append("No failsafe deploy in the collector's history (no drill on record).")
    return FailsafeReadiness(
        ready=ready,
        watched=watched,
        deploy_workflows=deploy_workflows,
        target=target,
        switch=switch,
        switch_at=switch_at,
        lane=lane,
        mode=mode,
        interlock="armed" if watched and app_key else "unarmed",
        last_deploy_number=last["number"] if last else None,
        last_deploy_at=(last.get("finished") or last.get("created")) if last else None,
        last_deploy_trigger=last.get("trigger") if last else None,
        deploys=len(drills),
        gaps=gaps,
    )


# ----------------------------------------------------------------- attention


def _ago(t: datetime | None, now: datetime) -> str:
    if not t:
        return ""
    s = (now - t).total_seconds()
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} d ago"


def attention(
    *,
    now: datetime,
    live: list[Any],
    outage: Any | None,
    queue: Any | None,
    engine: dict | None,
    upstreams: list[Any],
) -> list[Attention]:
    """What is wrong with the CI *system* right now: lane, watcher, upstreams, stuck runs, agents,
    queue, engine. Severity, then recency. A repo's red build is not system trouble: see failing()."""
    out: list[Attention] = []

    # Lane in control / watcher health.
    if outage is not None and getattr(outage, "configured", False):
        if outage.lane == "woodpecker":
            out.append(
                Attention(
                    severity="critical",
                    key="lane",
                    title="Failsafe lane in control",
                    detail="Deploys run on Woodpecker + Dagger"
                    + (
                        " (forced on)" if outage.mode in ("force_on", "force_on_outage") else " (GitHub Actions outage)"
                    ),
                    route="/outage",
                    at=outage.effective_changed_at,
                )
            )
        elif outage.tripped:
            out.append(
                Attention(
                    severity="warning",
                    key="tripped",
                    title="Outage watcher tripped",
                    detail="GitHub Actions signals are bad; the switch follows the override.",
                    route="/outage",
                )
            )
        if outage.stale:
            out.append(
                Attention(
                    severity="warning",
                    key="watcher-stale",
                    title="Outage watcher is not ticking",
                    detail=f"Last sample {_ago(outage.last_sample_at, now) or 'never'}",
                    route="/outage",
                    at=outage.last_sample_at,
                )
            )
        for rp in outage.repos or []:
            # roadrunner_first repos are always switched on (docs/roadrunner.md): expected, not a problem.
            if (
                outage.lane != "woodpecker"
                and rp.secret == "on"
                and getattr(rp, "lane_mode", "gha_first") != "roadrunner_first"
            ):
                out.append(
                    Attention(
                        severity="warning",
                        key=f"switch:{rp.repo}",
                        title=f"{rp.repo.split('/')[-1]}: failsafe switch is on",
                        detail="GitHub Actions is in control, but this repo's ci_failsafe_deploy is on.",
                        route="/outage",
                        at=rp.secret_applied_at,
                    )
                )

    # Upstreams down.
    for u in upstreams:
        if getattr(u, "state", None) == "error":
            out.append(
                Attention(
                    severity="critical" if u.key == "woodpecker" else "warning",
                    key=f"upstream:{u.key}",
                    title=f"{u.label} unreachable",
                    detail=(u.detail or "")[:160],
                )
            )

    # Live trouble: long waits and zombies.
    for p in live:
        status = getattr(p, "status", None)
        created = getattr(p, "created", None)
        started = getattr(p, "started", None)
        name = (getattr(p, "repo", "") or "").split("/")[-1]
        if status == "pending" and created and now - created > timedelta(minutes=5):
            out.append(
                Attention(
                    severity="warning",
                    key=f"pending:{p.repo_id}:{p.number}",
                    title=f"{name} #{p.number} waiting for an agent",
                    detail=f"queued {_ago(created, now)}",
                    route=f"/pipelines/{p.repo_id}/{p.number}",
                    at=created,
                    repo_id=p.repo_id,
                    repo=getattr(p, "repo", None),
                    number=p.number,
                )
            )
        if status == "running" and started and now - started > timedelta(minutes=45):
            out.append(
                Attention(
                    severity="warning",
                    key=f"long:{p.repo_id}:{p.number}",
                    title=f"{name} #{p.number} running for {int((now - started).total_seconds() // 60)} min",
                    detail="Longer than the 45 min repo timeout, possibly a zombie workflow.",
                    route=f"/pipelines/{p.repo_id}/{p.number}",
                    at=started,
                    repo_id=p.repo_id,
                    repo=getattr(p, "repo", None),
                    number=p.number,
                )
            )

    # Capacity.
    if queue is not None and getattr(queue, "available", False):
        if queue.agents_total and (queue.agents_online or 0) < queue.agents_total:
            out.append(
                Attention(
                    severity="critical" if not queue.agents_online else "warning",
                    key="agents",
                    title=f"{(queue.agents_total or 0) - (queue.agents_online or 0)} Woodpecker agent(s) offline",
                    detail=f"{queue.agents_online or 0} of {queue.agents_total} agents checked in",
                )
            )
        if queue.paused:
            out.append(Attention(severity="warning", key="paused", title="Woodpecker queue is paused"))

    # Engine host headroom.
    if engine:
        disk_used, disk_total = engine.get("disk_used"), engine.get("disk_total")
        if disk_used and disk_total and disk_used / disk_total > 0.85:
            out.append(
                Attention(
                    severity="warning",
                    key="engine-disk",
                    title=f"Dagger engine disk {round(disk_used / disk_total * 100)}% full",
                    detail="Engine host: cache GC runs near capacity; a full disk fails every build.",
                    route="/engine",
                )
            )
        if engine.get("engine_active") is False:
            out.append(
                Attention(
                    severity="critical",
                    key="engine-down",
                    title="Dagger engine is not running",
                    detail="dagger-engine.service is inactive.",
                    route="/engine",
                )
            )

    rank = {"critical": 0, "warning": 1, "info": 2}
    epoch = datetime.min.replace(tzinfo=UTC)
    out.sort(key=lambda a: (rank.get(a.severity, 3), -(a.at or epoch).timestamp()))
    return out


def _first_line(s: str | None) -> str:
    return next((ln.strip() for ln in (s or "").splitlines() if ln.strip()), "")


def failing(*, now: datetime, rows: list[dict], repos: dict[int, str], live: list[Any]) -> list[Attention]:
    """Builds that failed or wait on a person, newest first: red main lines (the newest finished
    non-PR run of a repo failed, within 3 days) and pipelines held for approval. Not system
    trouble (see attention()). The console marks these read per browser; the key carries the run
    number, so a newer failure of the same repo comes back unread."""
    out: list[Attention] = []

    by_repo: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        if r["repo_id"] in repos and (r.get("event") or "") not in PR_EVENTS and r["status"] in FINISHED:
            by_repo[r["repo_id"]].append(r)
    for rid, rs in by_repo.items():
        rs.sort(key=lambda r: (r.get("created") or now, r["number"]))
        last = rs[-1]
        if last["status"] not in BAD or (last.get("created") or now) < now - timedelta(days=3):
            continue
        streak = 0
        for r in reversed(rs):
            if r["status"] not in BAD:
                break
            streak += 1
        failed_deploy = last.get("deploy_outcome") == classify.FAILED
        name = repos[rid].split("/")[-1]
        parts = [f"#{last['number']} {last['status']}"]
        if streak > 1:
            parts.append(f"{streak} in a row")
        if msg := _first_line(last.get("message")):
            parts.append(msg)
        out.append(
            Attention(
                severity="critical" if failed_deploy else "warning",
                key=f"red:{rid}:{last['number']}",
                title=f"{name}: {'failsafe deploy failed' if failed_deploy else 'main is red'}",
                detail=" · ".join(parts),
                route=f"/pipelines/{rid}/{last['number']}",
                at=last.get("finished") or last.get("created"),
                repo_id=rid,
                repo=repos[rid],
                number=last["number"],
            )
        )

    for p in live:
        if getattr(p, "status", None) != "blocked":
            continue
        name = (getattr(p, "repo", "") or "").split("/")[-1]
        out.append(
            Attention(
                severity="info",
                key=f"blocked:{p.repo_id}:{p.number}",
                title=f"{name} #{p.number} needs approval",
                detail="Woodpecker holds this pipeline until someone approves it.",
                route=f"/pipelines/{p.repo_id}/{p.number}",
                at=getattr(p, "created", None),
                repo_id=p.repo_id,
                repo=getattr(p, "repo", None),
                number=p.number,
            )
        )

    epoch = datetime.min.replace(tzinfo=UTC)
    out.sort(key=lambda a: (a.at or epoch, a.key), reverse=True)
    return out


def pulse(rows: list[dict], now: datetime, hours: int = 24) -> list[PulsePoint]:
    """Runs started per hour over the last ``hours`` (oldest first), with failures and deploys."""
    top = now.replace(minute=0, second=0, microsecond=0)
    start = top - timedelta(hours=hours - 1)
    buckets = [PulsePoint(t=start + timedelta(hours=i)) for i in range(hours)]
    for r in rows:
        c = r.get("created")
        if not c or c < start:
            continue
        i = int((c - start).total_seconds() // 3600)
        if 0 <= i < hours:
            b = buckets[i]
            b.runs += 1
            b.failed += r["status"] in BAD
            b.deployed += r.get("deploy_outcome") == classify.DEPLOYED
    return buckets


def recent_strip(rows: list[dict], repo_id: int, n: int = 24) -> list[dict]:
    """The repo's last ``n`` finished runs, oldest → newest, for sparkline strips."""
    mine = [r for r in rows if r["repo_id"] == repo_id and r["status"] in FINISHED]
    mine.sort(key=lambda r: (r.get("created") or datetime.min.replace(tzinfo=UTC), r["number"]))
    return mine[-n:]


__all__ = [
    "attention",
    "deploy_events",
    "failing",
    "health",
    "points",
    "q",
    "readiness",
    "recent_strip",
    "run_class",
    "step_typicals",
    "typical",
]

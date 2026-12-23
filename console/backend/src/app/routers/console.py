"""Console endpoints: the fleet right now, cross-repo runs, per-repo insights and a
run's context (how it compares with this repo's typical run).

Live state comes from Woodpecker (feed, queue, running pipelines); history and
verdicts (deploy outcome, cold/warm/cached, trigger) from the analytics
collector's Postgres. Without a database the live parts still work.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.analytics import console as C
from app.analytics import report
from app.analytics.console_schemas import (
    EngineGlance,
    GhaRun,
    LiveRun,
    NowOut,
    RepoInsightsOut,
    RepoTile,
    RunContextOut,
    RunsOut,
    Slots,
    StripRun,
    Typical,
)
from app.analytics.schemas import Quantiles
from app.deps import get_current_user, get_hub
from app.routers.analytics import _link, _maybe_store
from app.schemas import PipelineSummary, QueueOut, RepoSummary
from app.services import pipelines as P
from app.services import runkind
from app.services.status import probe_all
from app.upstreams.base import UpstreamError
from app.upstreams.hub import Hub
from app.util import as_int, parse_time, seconds_between

router = APIRouter(dependencies=[Depends(get_current_user)])
HubDep = Annotated[Hub, Depends(get_hub)]

HISTORY_DAYS = 30
ACTIVE = {"running", "pending", "blocked"}

_CACHE: dict[tuple, tuple[float, Any]] = {}


def _memo(key: tuple, ttl: float, fn):
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and hit[0] > now:
        return hit[1]
    val = fn()
    _CACHE[key] = (now + ttl, val)
    if len(_CACHE) > 128:
        for k in [k for k, v in _CACHE.items() if v[0] <= now]:
            _CACHE.pop(k, None)
    return val


def _history(store, days: int = HISTORY_DAYS) -> dict[str, Any]:
    """Everything the console aggregates over, read once per 15 s per process."""

    def load() -> dict[str, Any]:
        now = datetime.now(UTC)
        since = now - timedelta(days=days)
        return {
            "rows": store.pipelines(since),
            "gha": store.gha_runs(since),
            "repos": {rid: r["full_name"] for rid, r in sorted(store.repos().items())},
            "firsts": store.first_deploys(),
            "samples": store.samples(now - timedelta(minutes=6)),
        }

    return _memo(("history", id(store), days), 15.0, load)


async def _history_async(hub: Hub) -> dict[str, Any] | None:
    store = _maybe_store(hub.settings)
    if store is None:
        return None
    try:
        return await asyncio.to_thread(_history, store)
    except Exception:  # noqa: BLE001, history is an enhancement; live views must still render
        return None


async def _outage():
    from app.routers.outage import get_outage

    try:
        return await asyncio.to_thread(get_outage)
    except Exception:  # noqa: BLE001
        return None


def _messages(rows: list[dict]) -> dict[str, str]:
    """commit → message of a webhook pipeline that built it (for manual runs of the same commit)."""
    out: dict[str, str] = {}
    for r in sorted(rows, key=lambda r: r.get("created") or datetime.max.replace(tzinfo=UTC), reverse=True):
        if r.get("commit") and r.get("message") and not P.is_manual_message(r["message"]):
            out[r["commit"]] = r["message"]
    return out


def summary_from_row(
    hub: Hub, r: dict, firsts: dict[int, int], messages: dict[str, str] | None = None
) -> PipelineSummary:
    """A collector row → the same summary the live lists return."""
    p = {
        "number": r["number"],
        "status": r["status"],
        "event": r.get("event"),
        "branch": r.get("branch"),
        "ref": r.get("ref"),
        "refspec": r.get("refspec"),
        "commit": r.get("commit"),
        "message": r.get("message"),
        "author": r.get("author"),
        "author_avatar": r.get("avatar"),
        "created": r.get("created"),
        "started": r.get("started"),
        "finished": r.get("finished"),
    }
    s = P.to_summary(hub, p, r["repo_id"], r["repo"])
    if s.pr_number:
        s.forge_url = f"{hub.settings.github_url}/{r['repo']}/pull/{s.pr_number}"
    else:
        s.forge_url = s.commit_url
    if r.get("trigger"):
        s.trigger = r["trigger"]
    if messages and s.commit and P.is_manual_message(s.message) and messages.get(s.commit):
        s.message = messages[s.commit]
    return P.apply_row(s, r, firsts.get(r["repo_id"]))


def _engine_latest(samples: list[dict] | None):
    if not samples:
        return None
    return report.engine_series(samples, limit=1)[2]


def _engine(samples: list[dict] | None) -> EngineGlance | None:
    latest = _engine_latest(samples)
    if latest is None or latest.at is None:
        return None

    def pct(a, b):
        return round(a / b * 100, 1) if a is not None and b else None

    return EngineGlance(
        at=latest.at,
        cpu_pct=latest.cpu_pct,
        mem_pct=pct(latest.mem_used, latest.mem_total),
        disk_pct=pct(latest.disk_used, latest.disk_total),
        cache_bytes=latest.cache_bytes,
        engine_active=latest.engine_active,
    )


# ----------------------------------------------------------------- /api/now


@router.get("/now", response_model=NowOut)
async def get_now(hub: HubDep) -> NowOut:
    now = datetime.now(UTC)
    statuses, repos_out, hist, outage = await asyncio.gather(
        probe_all(hub), P.list_repos(hub), _history_async(hub), _outage()
    )
    problems: list[str] = []
    feed: list[PipelineSummary] = []
    queue: QueueOut | None = None
    if not repos_out.problem:
        feed_res, queue_res = await asyncio.gather(P.feed(hub), P.queue_info(hub), return_exceptions=True)
        if isinstance(feed_res, list):
            feed = feed_res
        else:
            feed = [r.last_pipeline for r in repos_out.repos if r.last_pipeline]
        if isinstance(queue_res, QueueOut):
            queue = queue_res
    else:
        problems.append(f"Woodpecker: {repos_out.problem.detail}")

    epoch = datetime.min.replace(tzinfo=UTC)
    feed.sort(key=lambda p: p.created or p.started or epoch, reverse=True)
    feed = await P.enrich(hub, feed)
    rows = hist["rows"] if hist else []
    firsts = hist["firsts"] if hist else {}

    # Live runs, with step progress from each pipeline's detail.
    active = [p for p in feed if p.status in ACTIVE]

    async def detail(p: PipelineSummary):
        try:
            return await hub.woodpecker.get_json(f"/api/repos/{p.repo_id}/pipelines/{p.number}")
        except UpstreamError:
            return None

    details = await asyncio.gather(*(detail(p) for p in active[:12]))
    live: list[LiveRun] = []
    for p, raw in zip(active[:12], details, strict=False):
        if isinstance(raw, dict):
            d = P.to_detail(hub, raw, p.repo_id, p.repo)
            p.trigger = runkind.trigger(raw.get("event"), raw.get("variables"))
            p.kind = runkind.kind(p.event, p.trigger, p.deploy_outcome, False)
            steps = [s for w in d.workflows for s in w.steps if s.type != "clone" and s.name != "clone"]
            running = next((s for s in steps if s.state == "running"), None)
            wf = next((w for w in d.workflows if any(s is running for s in w.steps)), None) if running else None
            done = sum(1 for s in steps if s.state in ("success", "failure", "error", "skipped", "killed"))
        else:
            steps, running, wf, done = [], None, None, 0
        cls = C.run_class(p.event, None)
        typ = C.typical(rows, p.repo_id, cls) if rows else None
        live.append(
            LiveRun(
                run=p,
                elapsed_s=seconds_between(p.started, now) if p.started else None,
                typical_s=typ.p50 if typ else None,
                typical_cls=cls,
                steps_total=len(steps),
                steps_done=done,
                current_step=running.name if running else None,
                current_workflow=wf.name if wf else None,
            )
        )

    # Woodpecker's worker_count is the *idle* worker slots; capacity = idle + running.
    cap = hub.settings.woodpecker_slots
    if queue and queue.available and (queue.workers or queue.running):
        cap = max(queue.workers + queue.running, 1)
    slots = Slots(
        cap=cap,
        running=queue.running if queue and queue.available else sum(1 for p in active if p.status == "running"),
        pending=queue.pending if queue and queue.available else sum(1 for p in active if p.status == "pending"),
        waiting_on_deps=queue.waiting_on_deps if queue and queue.available else 0,
        agents_online=queue.agents_online if queue else None,
        agents_total=queue.agents_total if queue else None,
        paused=bool(queue.paused) if queue else False,
    )

    # Repo tiles.
    switches = {r.repo.lower(): r.secret for r in (outage.repos if outage and outage.configured else [])}
    tiles: list[RepoTile] = []
    fleet_by_id = {}
    if rows:
        fl, _tot = report.fleet(rows, {r.id: r.full_name for r in repos_out.repos}, now, 7)
        fleet_by_id = {f.repo_id: f for f in fl}
    # One pass over the 30-day history: health() and recent_strip() filter by repo, and calling
    # them with every row for each of ~380 repos scanned ~10k rows 760 times (~0.25 s per /now).
    rows_by_repo: dict[int, list[dict]] = defaultdict(list)
    for x in rows:
        rows_by_repo[x["repo_id"]].append(x)
    for r in repos_out.repos:
        f = fleet_by_id.get(r.id)
        mine = rows_by_repo.get(r.id, [])
        strip = [
            StripRun(
                number=x["number"],
                status=x["status"],
                duration_s=x.get("duration_s"),
                at=x.get("created"),
                kind=runkind.kind(
                    x.get("event"),
                    x.get("trigger") or runkind.trigger(x.get("event")),
                    x.get("deploy_outcome"),
                    firsts.get(r.id) == x["number"],
                ),
            )
            for x in C.recent_strip(mine, r.id)
        ]
        tiles.append(
            RepoTile(
                repo=r,
                health=C.health(mine, r.id, now),
                ci_p50=f.ci.p50 if f else None,
                deploy_p50=f.deploy.p50 if f else None,
                failsafe_deploys_30d=f.failsafe_deploys_30d if f else 0,
                last_failsafe_deploy=f.last_failsafe_deploy if f else None,
                switch=switches.get(r.full_name.lower()),
                strip=strip,
            )
        )
    rank = {"failing": 0, "flaky": 1, "healthy": 2, "idle": 3}
    tiles.sort(
        key=lambda t: (
            rank.get(t.health.state, 4),
            -((t.repo.last_pipeline.created or epoch).timestamp() if t.repo.last_pipeline else 0),
        )
    )

    engine = _engine(hist["samples"]) if hist else None
    latest = _engine_latest(hist["samples"]) if hist else None
    sample_engine = latest.model_dump() if latest and latest.at else None
    attention = C.attention(
        now=now,
        live=active,
        outage=outage,
        queue=queue,
        engine=sample_engine,
        upstreams=statuses,
    )
    failing = C.failing(now=now, rows=rows, repos={r.id: r.full_name for r in repos_out.repos}, live=active)

    day_ago = now - timedelta(days=1)
    recent = [x for x in rows if (x.get("created") or epoch) >= day_ago]
    today = {
        "runs": len(recent),
        "failed": sum(x["status"] in report.BAD for x in recent),
        "deploys": sum(x.get("deploy_outcome") == "deployed" for x in recent),
        "cached": sum(x.get("ci_state") == "cached" for x in recent),
    }
    return NowOut(
        generated_at=now,
        configured=hist is not None,
        slots=slots,
        queue=queue,
        live=live,
        attention=attention,
        failing=failing,
        repos=tiles,
        activity=[p for p in feed if p.status not in ACTIVE][:30],
        engine=engine,
        today=today,
        pulse=C.pulse(rows, now),
        problems=problems,
    )


# ----------------------------------------------------------------- /api/runs

KIND_FILTERS = {
    "deploys": {runkind.DEPLOY, runkind.FIRST_DEPLOY},
    "pr": {runkind.PR},
    "push": {runkind.PUSH, runkind.TAG},
    "manual": {runkind.MANUAL, runkind.WATCHER, runkind.RECONCILE, runkind.CRON},
}


@router.get("/runs", response_model=RunsOut)
async def get_runs(
    hub: HubDep,
    repo_id: Annotated[int | None, Query(ge=1)] = None,
    kind: Annotated[str | None, Query(max_length=20)] = None,
    status: Annotated[str | None, Query(max_length=20)] = None,
    days: Annotated[int, Query(ge=1, le=30)] = 14,
    offset: Annotated[int, Query(ge=0, le=5000)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
) -> RunsOut:
    hist = await _history_async(hub)
    if hist is None:
        try:
            feed = await P.feed(hub)
        except UpstreamError as exc:
            return RunsOut(configured=False, problems=[exc.detail])
        feed = [p for p in feed if repo_id is None or p.repo_id == repo_id]
        return RunsOut(configured=False, runs=feed[:limit], problems=["History needs the app database."])
    since = datetime.now(UTC) - timedelta(days=days)
    rows = [r for r in hist["rows"] if (r.get("created") or since) >= since]
    if repo_id is not None:
        rows = [r for r in rows if r["repo_id"] == repo_id]
    rows.sort(key=lambda r: (r.get("created") or since, r["repo_id"], r["number"]), reverse=True)
    messages = _messages(hist["rows"])
    runs = [summary_from_row(hub, r, hist["firsts"], messages) for r in rows]

    # Replace unfinished history rows with live state (and add runs the collector hasn't seen).
    try:
        live = await P.enrich(hub, [p for p in await P.feed(hub) if p.status in ACTIVE])
    except UpstreamError:
        live = []
    live = [p for p in live if repo_id is None or p.repo_id == repo_id]
    by_key = {(p.repo_id, p.number): p for p in live}
    runs = [by_key.pop((r.repo_id, r.number), r) for r in runs]
    runs = list(by_key.values()) + runs

    counts = {"all": len(runs)}
    for k, kinds in KIND_FILTERS.items():
        counts[k] = sum(1 for r in runs if r.kind in kinds)
    counts["failed"] = sum(1 for r in runs if r.status in report.BAD)
    if kind in KIND_FILTERS:
        runs = [r for r in runs if r.kind in KIND_FILTERS[kind]]
    if status == "failed":
        runs = [r for r in runs if r.status in report.BAD]
    elif status == "active":
        runs = [r for r in runs if r.status in ACTIVE]
    page = runs[offset : offset + limit]
    return RunsOut(runs=page, counts=counts, next_offset=offset + limit if len(runs) > offset + limit else None)


# ----------------------------------------------------------------- /api/repos/{id}/insights


@router.get("/repos/{repo_id}/insights", response_model=RepoInsightsOut)
async def get_repo_insights(
    hub: HubDep, repo_id: int, days: Annotated[int, Query(ge=1, le=30)] = 30
) -> RepoInsightsOut:
    now = datetime.now(UTC)
    since = now - timedelta(days=days)
    try:
        raw = await hub.woodpecker.get_json(f"/api/repos/{repo_id}", ttl=30)
        repo = P.to_repo(hub, raw if isinstance(raw, dict) else {"id": repo_id})
    except UpstreamError:
        repo = None
    hist, outage = await asyncio.gather(_history_async(hub), _outage())
    if repo is None:
        name = (hist or {}).get("repos", {}).get(repo_id, f"repo-{repo_id}")
        repo = RepoSummary(id=repo_id, full_name=name, **P.lane_info(hub.settings, name))
    app_key = bool(hub.settings.failsafe_app_key_b64.get_secret_value())
    if hist is None:
        return RepoInsightsOut(
            configured=False,
            days=days,
            since=since,
            until=now,
            repo=repo,
            health=C.health([], repo_id, now),
            failsafe=C.readiness(
                watched=repo.watched,
                deploy_workflows=repo.deploy_workflows,
                target=repo.target,
                outage=outage,
                full_name=repo.full_name,
                rows=[],
                repo_id=repo_id,
                app_key=app_key,
            ),
            problems=["History needs the app database (DATABASE_URL)."],
        )
    rows, gha, firsts = hist["rows"], hist["gha"], hist["firsts"]
    mine = [r for r in rows if r["repo_id"] == repo_id]
    win = report.in_window(mine, since)
    ok = [r for r in win if r["status"] in report.OK]
    ok_ci = [r for r in ok if r.get("ci_s") is not None]
    fl, _ = report.fleet(mine, {repo_id: repo.full_name}, now, days)
    link = _link(hub.settings)
    lanes = report.lanes(mine, gha, {repo_id: repo.full_name}, since)
    return RepoInsightsOut(
        days=days,
        since=since,
        until=now,
        repo=repo,
        health=C.health(mine, repo_id, now),
        ci_pr=report.q(r["ci_s"] for r in ok_ci if C.run_class(r.get("event"), r.get("deploy_outcome")) == C.PR),
        ci_main=report.q(r["ci_s"] for r in ok_ci if C.run_class(r.get("event"), r.get("deploy_outcome")) != C.PR),
        ci_cold=fl[0].ci_cold if fl else Quantiles(),
        ci_warm=fl[0].ci_warm if fl else Quantiles(),
        ci_cached=fl[0].ci_cached if fl else Quantiles(),
        deploy=fl[0].deploy if fl else Quantiles(),
        queue=report.q(r.get("queue_s") for r in win),
        runs=len(win),
        points=C.points(mine, repo_id, since, firsts),
        daily=fl[0].daily if fl else [],
        deploys=C.deploy_events(
            mine, gha, repo_id, repo.full_name, since, link=link, github_url=hub.settings.github_url
        )[:40],
        failsafe=C.readiness(
            watched=repo.watched,
            deploy_workflows=repo.deploy_workflows,
            target=repo.target,
            outage=outage,
            full_name=repo.full_name,
            rows=mine,
            repo_id=repo_id,
            app_key=app_key,
        ),
        compare=lanes[0] if lanes else None,
        steps=report.step_timings(mine, {repo_id: repo.full_name}, since),
    )


# ----------------------------------------------------------------- /api/pipelines/{repo}/{n}/context


@router.get("/pipelines/{repo_id}/{number}/context", response_model=RunContextOut)
async def get_run_context(hub: HubDep, repo_id: int, number: int) -> RunContextOut:
    hist, outage = await asyncio.gather(_history_async(hub), _outage())
    try:
        raw = await hub.woodpecker.get_json(f"/api/repos/{repo_id}/pipelines/{number}")
    except UpstreamError:
        raw = None
    raw = raw if isinstance(raw, dict) else {}
    rows = hist["rows"] if hist else []
    me = next((r for r in rows if r["repo_id"] == repo_id and r["number"] == number), None)
    event = raw.get("event") or (me or {}).get("event")
    cls = C.run_class(event, (me or {}).get("deploy_outcome"))
    empty = Typical(cls=cls)
    if hist is None:
        return RunContextOut(
            configured=False,
            cls=cls,
            typical=empty,
            ci_typical=Typical(cls="ci"),
            deploy_typical=Typical(cls="deploy"),
            problems=["History needs the app database (DATABASE_URL)."],
        )
    mine = [r for r in rows if r["repo_id"] == repo_id]
    ok = [r for r in mine if r["status"] in report.OK and r["number"] != number]
    ci_cls = [r for r in ok if C.run_class(r.get("event"), r.get("deploy_outcome")) == cls]
    ci_xs = [r["ci_s"] for r in ci_cls if r.get("ci_s") is not None]
    dep_xs = [r["deploy_s"] for r in ok if r.get("deploy_outcome") == "deployed" and r.get("deploy_s") is not None]
    from app.util import quantile

    # Previous run of the same branch / PR.
    full = (me or {}).get("repo") or hist["repos"].get(repo_id, "")
    ref = raw.get("ref") or (me or {}).get("ref")
    prev_row = None
    for r in sorted(mine, key=lambda r: r["number"], reverse=True):
        if r["number"] < number and (r.get("ref") == ref if ref else r.get("branch") == raw.get("branch")):
            if r["status"] in report.FINISHED:
                prev_row = r
                break
    sha = raw.get("commit") or (me or {}).get("commit")
    gha = []
    for g in hist["gha"]:
        if sha and g.get("head_sha") == sha and (g.get("repo") or "").lower() == full.lower():
            gha.append(
                GhaRun(
                    run_id=g["run_id"],
                    workflow=g["workflow"],
                    kind=g["kind"],
                    event=g.get("event"),
                    status=g.get("status"),
                    conclusion=g.get("conclusion"),
                    duration_s=seconds_between(g.get("run_started_at"), g.get("updated_at"))
                    if g.get("status") == "completed"
                    else None,
                    url=f"{hub.settings.github_url}/{g['repo']}/actions/runs/{g['run_id']}",
                )
            )
    wfs = P.lane_repos(hub.settings).get(full.lower(), [])
    return RunContextOut(
        cls=cls,
        typical=C.typical(rows, repo_id, cls, exclude=number),
        ci_typical=Typical(cls="ci", n=len(ci_xs), p50=quantile(ci_xs, 0.5), p95=quantile(ci_xs, 0.95)),
        deploy_typical=Typical(cls="deploy", n=len(dep_xs), p50=quantile(dep_xs, 0.5), p95=quantile(dep_xs, 0.95)),
        steps=C.step_typicals(rows, repo_id, exclude=number),
        previous=summary_from_row(hub, prev_row, hist["firsts"], _messages(mine)) if prev_row else None,
        gha=gha,
        readiness=C.readiness(
            watched=bool(wfs),
            deploy_workflows=wfs,
            target=runkind.target(full, wfs, runkind.parse_targets(hub.settings.repo_targets)),
            outage=outage,
            full_name=full,
            rows=mine,
            repo_id=repo_id,
            app_key=bool(hub.settings.failsafe_app_key_b64.get_secret_value()),
        ),
    )


__all__ = ["as_int", "parse_time"]

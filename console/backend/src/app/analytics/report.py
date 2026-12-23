"""Pure aggregations over collector rows → analytics responses (unit-tested).

Conventions, kept identical across pages so numbers agree:

* A run counts in a window by its **created** time.
* **Success rate** = success / (success + failure + error + killed); skipped,
  declined, blocked and unfinished runs are left out.
* **CI duration** = the non-deploy workflows' wall time (first start → last
  finish) of runs that succeeded; **deploy duration** only counts runs whose
  deploy step actually deployed (``interlock: deployed``), the switch-off
  no-op takes seconds and would drown the real number.
* **Queue wait** = pipeline created → first workflow started.
* **Cold / warm / cached** come from the CI steps' Dagger output
  (``dep cache: miss`` / ``hit`` / every call ``CACHED``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

from app.analytics import classify
from app.analytics.schemas import (
    CachePoint,
    CacheRepo,
    CacheStats,
    Concurrency,
    ConcurrencyPoint,
    DayPoint,
    Distribution,
    EngineLatest,
    EnginePoint,
    FleetRepo,
    FleetTotals,
    LaneRepo,
    LaneStats,
    LastRun,
    Quantiles,
    QueueDay,
    QueuePoint,
    RunPoint,
    StepTiming,
)
from app.util import quantile, seconds_between

OK = {"success"}
BAD = {"failure", "error", "killed"}
FINISHED = OK | BAD
GHA_BAD = {"failure", "timed_out", "startup_failure"}
GHA_FINISHED = {"success"} | GHA_BAD
PR_EVENTS = {"pull_request", "pull_request_target", "merge_group"}


def short(repo: str) -> str:
    return repo.rsplit("/", 1)[-1]


def q(values: Iterable[float | None]) -> Quantiles:
    xs = [v for v in values if v is not None]
    return Quantiles(n=len(xs), p50=quantile(xs, 0.5), p95=quantile(xs, 0.95))


def rate(ok: int, finished: int) -> float | None:
    return ok / finished if finished else None


def days_between(since: datetime, until: datetime) -> list[date]:
    d0, d1 = since.astimezone(UTC).date(), until.astimezone(UTC).date()
    out = []
    while d0 <= d1:
        out.append(d0)
        d0 += timedelta(days=1)
    return out


def _created(p: dict) -> datetime | None:
    return p.get("created") or p.get("started")


def in_window(rows: Iterable[dict], since: datetime, key=_created) -> list[dict]:
    return [r for r in rows if (k := key(r)) is not None and k >= since]


# ----------------------------------------------------------------- fleet


def fleet(
    pipelines: list[dict],
    repos: dict[int, str],
    now: datetime,
    days: int,
    link=lambda repo_id, number=None: None,
) -> tuple[list[FleetRepo], FleetTotals]:
    """``pipelines`` must cover at least 30 days (for the 7d/30d columns)."""
    since = now - timedelta(days=days)
    since7, since30 = now - timedelta(days=7), now - timedelta(days=30)
    by_repo: dict[int, list[dict]] = defaultdict(list)
    for p in pipelines:
        by_repo[p["repo_id"]].append(p)
    out: list[FleetRepo] = []
    day_list = days_between(since, now)
    for rid, full in repos.items():
        rows = sorted(by_repo.get(rid, []), key=lambda p: (p.get("created") or now, p["number"]))
        win = in_window(rows, since)
        fin = [p for p in win if p["status"] in FINISHED]

        def sr(ps: list[dict]) -> float | None:
            f = [p for p in ps if p["status"] in FINISHED]
            return rate(sum(p["status"] in OK for p in f), len(f))

        ok_ci = [p for p in win if p["status"] in OK and p.get("ci_s") is not None]
        deployed = [p for p in win if p.get("deploy_outcome") == classify.DEPLOYED]
        deployed30 = [p for p in in_window(rows, since30) if p.get("deploy_outcome") == classify.DEPLOYED]
        last = rows[-1] if rows else None
        daily = []
        per_day: dict[date, list[dict]] = defaultdict(list)
        for p in win:
            if p.get("created"):
                per_day[p["created"].astimezone(UTC).date()].append(p)
        for d in day_list:
            ps = per_day.get(d, [])
            daily.append(
                DayPoint(
                    day=d,
                    runs=len(ps),
                    failed=sum(p["status"] in BAD for p in ps),
                    ci_p50=quantile([p["ci_s"] for p in ps if p["status"] in OK and p.get("ci_s") is not None], 0.5),
                )
            )
        out.append(
            FleetRepo(
                repo_id=rid,
                repo=full,
                name=short(full),
                woodpecker_url=link(rid),
                last=LastRun(
                    number=last["number"],
                    status=last["status"],
                    event=last.get("event"),
                    created=last.get("created"),
                    duration_s=last.get("duration_s"),
                    url=link(rid, last["number"]),
                )
                if last
                else None,
                runs=len(win),
                finished=len(fin),
                success_rate=sr(win),
                success_rate_7d=sr(in_window(rows, since7)),
                success_rate_30d=sr(in_window(rows, since30)),
                ci=q(p["ci_s"] for p in ok_ci),
                ci_cold=q(p["ci_s"] for p in ok_ci if p.get("ci_state") == classify.COLD),
                ci_warm=q(p["ci_s"] for p in ok_ci if p.get("ci_state") in (classify.WARM, classify.RAN)),
                ci_cached=q(p["ci_s"] for p in ok_ci if p.get("ci_state") == classify.CACHED),
                deploy=q(p.get("deploy_s") for p in deployed),
                queue=q(p.get("queue_s") for p in win),
                failsafe_deploys=len(deployed),
                failsafe_deploys_30d=len(deployed30),
                last_failsafe_deploy=max((p.get("finished") or p.get("created") for p in deployed30), default=None),
                daily=daily,
            )
        )
    allwin = [p for p in in_window(pipelines, since) if p["repo_id"] in repos]
    allfin = [p for p in allwin if p["status"] in FINISHED]
    states = [p.get("ci_state") for p in allwin if p["status"] in OK]
    totals = FleetTotals(
        runs=len(allwin),
        finished=len(allfin),
        success_rate=rate(sum(p["status"] in OK for p in allfin), len(allfin)),
        ci=q(p.get("ci_s") for p in allwin if p["status"] in OK),
        queue=q(p.get("queue_s") for p in allwin),
        failsafe_deploys=sum(p.get("deploy_outcome") == classify.DEPLOYED for p in allwin),
        cold=states.count(classify.COLD),
        warm=states.count(classify.WARM) + states.count(classify.RAN),
        cached=states.count(classify.CACHED),
    )
    # Most active first, then by name; repos with no runs at the end.
    out.sort(key=lambda r: (-(r.runs > 0), -(r.last.created.timestamp() if r.last and r.last.created else 0)))
    return out, totals


# ----------------------------------------------------------------- timing


def distributions(pipelines: list[dict], repos: dict[int, str], since: datetime) -> list[Distribution]:
    by_repo: dict[int, list[dict]] = defaultdict(list)
    for p in in_window(pipelines, since):
        if p.get("ci_s") is not None and p["status"] in FINISHED:
            by_repo[p["repo_id"]].append(p)
    out = []
    for rid, full in repos.items():
        ps = by_repo.get(rid, [])
        ok = [p["ci_s"] for p in ps if p["status"] in OK]
        out.append(
            Distribution(
                repo_id=rid,
                repo=full,
                name=short(full),
                n=len(ok),
                p10=quantile(ok, 0.1),
                p25=quantile(ok, 0.25),
                p50=quantile(ok, 0.5),
                p75=quantile(ok, 0.75),
                p90=quantile(ok, 0.9),
                p95=quantile(ok, 0.95),
                max=max(ok) if ok else None,
                points=[
                    RunPoint(
                        at=p["created"], v=p["ci_s"], number=p["number"], status=p["status"], state=p.get("ci_state")
                    )
                    for p in ps
                    if p.get("created")
                ],
            )
        )
    out.sort(key=lambda d: (d.p50 is None, -(d.p50 or 0)))
    return out


def step_timings(pipelines: list[dict], repos: dict[int, str], since: datetime) -> list[StepTiming]:
    acc: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    for p in in_window(pipelines, since):
        if p["status"] not in OK or p["repo_id"] not in repos:
            continue
        for w in p.get("workflows") or []:
            for s in w.get("steps") or []:
                if s.get("s") != "success" or s.get("a") is None or s.get("f") is None:
                    continue
                acc[(p["repo"], w.get("n") or "workflow", s.get("n") or "step")].append(float(s["f"] - s["a"]))
    out = []
    for (repo, wf, step), xs in acc.items():
        out.append(
            StepTiming(
                repo=repo,
                name=short(repo),
                workflow=wf,
                step=step,
                n=len(xs),
                p50=quantile(xs, 0.5),
                p95=quantile(xs, 0.95),
                max=max(xs),
            )
        )
    out.sort(key=lambda s: (s.name.lower(), s.workflow != "ci", s.workflow, -(s.p50 or 0)))
    return out


def queue_points(pipelines: list[dict], since: datetime, until: datetime) -> tuple[list[QueuePoint], list[QueueDay]]:
    pts = [
        QueuePoint(at=p["created"], v=p["queue_s"], repo=p["repo"], number=p["number"])
        for p in in_window(pipelines, since)
        if p.get("queue_s") is not None and p.get("created")
    ]
    per_day: dict[date, list[float]] = defaultdict(list)
    for pt in pts:
        per_day[pt.at.astimezone(UTC).date()].append(pt.v)
    days = [
        QueueDay(
            day=d,
            n=len(per_day.get(d, [])),
            p50=quantile(per_day.get(d, []), 0.5),
            p95=quantile(per_day.get(d, []), 0.95),
        )
        for d in days_between(since, until)
    ]
    return pts, days


def _sweep(intervals: list[tuple[float, float]], t0: float, t1: float, bucket: float):
    """Bucketed (max, time-weighted mean) of the number of open intervals."""
    events: list[tuple[float, int]] = []
    for a, b in intervals:
        a, b = max(a, t0), min(b, t1)
        if b > a:
            events.append((a, 1))
            events.append((b, -1))
    events.sort()
    n_buckets = max(1, int((t1 - t0 + bucket - 1) // bucket))
    mx = [0] * n_buckets
    area = [0.0] * n_buckets
    cur = 0
    t = t0
    i = 0
    # time-at-level accounting for shares
    level_time: dict[int, float] = defaultdict(float)

    def advance(to: float) -> None:
        nonlocal t
        while t < to:
            b = min(int((t - t0) // bucket), n_buckets - 1)
            edge = min(to, t0 + (b + 1) * bucket)
            if edge <= t:
                edge = to
            area[b] += cur * (edge - t)
            level_time[cur] += edge - t
            mx[b] = max(mx[b], cur)
            t = edge

    while i < len(events):
        et = events[i][0]
        advance(et)
        while i < len(events) and events[i][0] == et:
            cur += events[i][1]
            i += 1
        b = min(int((et - t0) // bucket), n_buckets - 1) if et < t1 else n_buckets - 1
        mx[b] = max(mx[b], cur)
    advance(t1)
    avg = [area[k] / bucket for k in range(n_buckets)]
    return mx, avg, level_time


def concurrency(pipelines: list[dict], since: datetime, until: datetime, cap: int, bucket_s: int) -> Concurrency:
    t0, t1 = since.timestamp(), until.timestamp()
    run: list[tuple[float, float]] = []
    wait: list[tuple[float, float]] = []
    for p in pipelines:
        created = p.get("created")
        first_start = None
        for w in p.get("workflows") or []:
            a, f = w.get("a"), w.get("f")
            if a is None:
                continue
            if f is None:
                f = t1 if p["status"] in ("running", "pending") else a
            run.append((float(a), float(f)))
            first_start = a if first_start is None else min(first_start, a)
        if created is not None:
            end = first_start if first_start is not None else (t1 if p["status"] == "pending" else None)
            if end is not None:
                wait.append((created.timestamp(), float(end)))
    mx, avg, levels = _sweep(run, t0, t1, bucket_s)
    wmx, _wavg, _ = _sweep(wait, t0, t1, bucket_s)
    total = sum(levels.values()) or 1.0
    series = [
        ConcurrencyPoint(
            t=datetime.fromtimestamp(t0 + k * bucket_s, tz=UTC),
            running_max=mx[k],
            running_avg=round(avg[k], 3),
            waiting_max=wmx[k] if k < len(wmx) else 0,
        )
        for k in range(len(mx))
    ]
    peak = max(mx) if mx else 0
    peak_at = series[mx.index(peak)].t if peak else None
    return Concurrency(
        cap=cap,
        bucket_s=bucket_s,
        peak=peak,
        peak_at=peak_at,
        at_cap_share=sum(v for k, v in levels.items() if k >= cap) / total,
        busy_share=sum(v for k, v in levels.items() if k > 0) / total,
        waiting_peak=max(wmx) if wmx else 0,
        series=series,
    )


def cache_stats(traces: list[dict], pipelines: list[dict], repos: dict[int, str], since: datetime) -> CacheStats:
    """Dagger op cache hits per CI run: cached ops / all ops of the run's CI traces."""
    name_to_repo = {short(full).lower(): full for full in repos.values()}
    created = {(p["repo"], p["number"]): p.get("created") for p in pipelines}
    per_run: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0, 0])
    for t in traces:
        if not t.get("ops") or not str(t.get("pipeline") or "").isdigit():
            continue
        if classify.is_deploy_step(str(t.get("workflow") or "")):
            continue
        full = name_to_repo.get(str(t.get("repo") or "").rsplit("/", 1)[-1].lower())
        if not full:
            continue
        key = (full, int(t["pipeline"]))
        acc = per_run[key]
        acc[0] += int(t["ops"])
        acc[1] += int(t.get("cached") or 0)
        acc[2] += 1
    by_repo: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    points = []
    for (full, num), (ops, cached, n) in per_run.items():
        at = created.get((full, num))
        if at is None or at < since:
            continue
        r = by_repo[full]
        r[0] += ops
        r[1] += cached
        r[2] += n
        r[3] += 1
        points.append(CachePoint(at=at, repo=full, number=num, ratio=cached / ops, ops=ops))
    points.sort(key=lambda p: p.at)
    rows = [
        CacheRepo(
            repo=full, name=short(full), ops=v[0], cached=v[1], traces=v[2], pipelines=v[3], ratio=rate(v[1], v[0])
        )
        for full, v in by_repo.items()
    ]
    rows.sort(key=lambda r: (r.ratio is None, r.ratio or 0))
    ops = sum(r.ops for r in rows)
    cached = sum(r.cached for r in rows)
    return CacheStats(
        ratio=rate(cached, ops), ops=ops, cached=cached, traces=sum(r.traces for r in rows), repos=rows, points=points
    )


# ----------------------------------------------------------------- lanes


def _lane(n_rows: list[dict], durations: list[float], ok: int, finished: int, queues: list[float]) -> LaneStats:
    return LaneStats(
        n=len(n_rows),
        finished=finished,
        success_rate=rate(ok, finished),
        p50=quantile(durations, 0.5),
        p95=quantile(durations, 0.95),
        queue_p50=quantile(queues, 0.5),
    )


def lanes(pipelines: list[dict], gha: list[dict], repos: dict[int, str], since: datetime) -> list[LaneRepo]:
    out = []
    pw = in_window(pipelines, since)
    gw = [r for r in gha if r.get("created_at") and r["created_at"] >= since]
    for rid, full in repos.items():
        wp = [p for p in pw if p["repo_id"] == rid]
        wp_ci = [p for p in wp if p.get("ci_s") is not None]
        wp_ci_fin = [p for p in wp_ci if p["status"] in FINISHED]
        wp_dep = [p for p in wp if p.get("deploy_outcome") == classify.DEPLOYED]
        gh = [r for r in gw if r["repo"].lower() == full.lower()]
        gh_ci = [r for r in gh if r["kind"] == "ci"]
        gh_dep = [r for r in gh if r["kind"] == "deploy" and r.get("event") not in PR_EVENTS]

        def gh_lane(rows: list[dict]) -> LaneStats:
            done = [r for r in rows if r.get("status") == "completed"]
            fin = [r for r in done if r.get("conclusion") in GHA_FINISHED]
            ok = sum(r.get("conclusion") == "success" for r in fin)
            durs = [
                seconds_between(r.get("run_started_at"), r.get("updated_at"))
                for r in done
                if r.get("conclusion") == "success"
            ]
            queues = [seconds_between(r.get("created_at"), r.get("run_started_at")) for r in rows]
            st = _lane(rows, [d for d in durs if d is not None], ok, len(fin), [x for x in queues if x is not None])
            st.workflows = sorted({r["workflow"] for r in rows})
            return st

        out.append(
            LaneRepo(
                repo=full,
                name=short(full),
                gha_ci=gh_lane(gh_ci),
                gha_deploy=gh_lane(gh_dep),
                wp_ci=_lane(
                    wp_ci,
                    [p["ci_s"] for p in wp_ci if p["status"] in OK],
                    sum(p["status"] in OK for p in wp_ci_fin),
                    len(wp_ci_fin),
                    [p["queue_s"] for p in wp_ci if p.get("queue_s") is not None],
                ),
                wp_ci_ran=_lane(
                    [p for p in wp_ci if p.get("ci_state") != classify.CACHED],
                    [p["ci_s"] for p in wp_ci if p["status"] in OK and p.get("ci_state") != classify.CACHED],
                    sum(p["status"] in OK for p in wp_ci_fin if p.get("ci_state") != classify.CACHED),
                    len([p for p in wp_ci_fin if p.get("ci_state") != classify.CACHED]),
                    [
                        p["queue_s"]
                        for p in wp_ci
                        if p.get("queue_s") is not None and p.get("ci_state") != classify.CACHED
                    ],
                ),
                wp_ci_cached=sum(p.get("ci_state") == classify.CACHED for p in wp_ci),
                wp_deploy=_lane(
                    wp_dep,
                    [p["deploy_s"] for p in wp_dep if p.get("deploy_s") is not None],
                    sum(p["status"] in OK for p in wp_dep),
                    len([p for p in wp_dep if p["status"] in FINISHED]),
                    [],
                ),
            )
        )
    out.sort(key=lambda r: r.name.lower())
    return out


# ----------------------------------------------------------------- engine


def engine_series(samples: list[dict], limit: int = 360) -> tuple[list[EnginePoint], int, EngineLatest, dict]:
    """Per-minute samples → CPU % from counter deltas, bucketed to ≤ ``limit`` points."""
    pts: list[EnginePoint] = []
    ios: list[float | None] = []
    prev = None
    for s in samples:
        d = s.get("data") or {}
        node = d.get("node") or {}
        wp = d.get("wp") or {}
        cpu = io = None
        if prev and node.get("cpu_total") is not None and prev.get("cpu_total") is not None:
            dt = node["cpu_total"] - prev["cpu_total"]
            if dt > 0:
                cpu = max(0.0, min(100.0, 100 * (1 - (node["cpu_idle"] - prev["cpu_idle"]) / dt)))
                io = max(0.0, 100 * (node.get("cpu_iowait", 0) - prev.get("cpu_iowait", 0)) / dt)
        if node.get("cpu_total") is not None:
            prev = node
        mem_pct = None
        if node.get("mem_total"):
            mem_pct = 100 * (1 - node.get("mem_avail", 0) / node["mem_total"])
        disk_used = None
        if node.get("disk_total") is not None and node.get("disk_avail") is not None:
            disk_used = node["disk_total"] - node["disk_avail"]
        pts.append(
            EnginePoint(
                t=s["at"],
                cpu_pct=cpu,
                mem_pct=mem_pct,
                disk_used=disk_used,
                load1=node.get("load1"),
                wp_running=wp.get("running"),
                wp_pending=wp.get("pending"),
            )
        )
        ios.append(io)
    latest = EngineLatest()
    peaks: dict[str, float | None] = {}
    if samples:
        s = samples[-1]
        d = s.get("data") or {}
        node, wp = d.get("node") or {}, d.get("wp") or {}
        last_i = next((i for i in range(len(pts) - 1, -1, -1) if pts[i].cpu_pct is not None), None)
        last_cpu = pts[last_i] if last_i is not None else None
        latest = EngineLatest(
            at=s["at"],
            cpu_pct=last_cpu.cpu_pct if last_cpu else None,
            iowait_pct=ios[last_i] if last_i is not None else None,
            mem_used=(node["mem_total"] - node.get("mem_avail", 0)) if node.get("mem_total") else None,
            mem_total=node.get("mem_total"),
            disk_used=(node["disk_total"] - node["disk_avail"])
            if node.get("disk_total") and node.get("disk_avail") is not None
            else None,
            disk_total=node.get("disk_total"),
            load1=node.get("load1"),
            ncpu=node.get("ncpu"),
            engine_active=bool(node.get("engine_active")) if node else None,
            agents_active=node.get("agents_active"),
            mirror_age_s=(s["at"].timestamp() - node["mirror_oldest"]) if node.get("mirror_oldest") else None,
            cache_bytes=node.get("cache_bytes"),
            uptime_s=(s["at"].timestamp() - node["boot"]) if node.get("boot") else None,
            wp_running=wp.get("running"),
            wp_pending=wp.get("pending"),
            # Woodpecker's worker_count counts idle slots: capacity = idle + running.
            workers=((wp.get("workers") or 0) + (wp.get("running") or 0)) or None,
        )
        peaks = {
            "cpu_pct": max((p.cpu_pct for p in pts if p.cpu_pct is not None), default=None),
            "mem_pct": max((p.mem_pct for p in pts if p.mem_pct is not None), default=None),
            "wp_running": max((p.wp_running for p in pts if p.wp_running is not None), default=None),
            "wp_pending": max((p.wp_pending for p in pts if p.wp_pending is not None), default=None),
            "load1": max((p.load1 for p in pts if p.load1 is not None), default=None),
        }
    bucket = 60
    if len(pts) > limit:
        span = (pts[-1].t - pts[0].t).total_seconds()
        bucket = max(60, int(span / limit / 60 + 1) * 60)
        pts = _bucket_engine(pts, bucket)
    return pts, bucket, latest, peaks


def _bucket_engine(pts: list[EnginePoint], bucket: int) -> list[EnginePoint]:
    t0 = pts[0].t.timestamp()
    groups: dict[int, list[EnginePoint]] = defaultdict(list)
    for p in pts:
        groups[int((p.t.timestamp() - t0) // bucket)].append(p)
    out = []

    def mx(xs: list[float | None]) -> float | None:
        v = [x for x in xs if x is not None]
        return max(v) if v else None

    def mean(xs: list[float | None]) -> float | None:
        v = [x for x in xs if x is not None]
        return sum(v) / len(v) if v else None

    for k in sorted(groups):
        g = groups[k]
        out.append(
            EnginePoint(
                t=datetime.fromtimestamp(t0 + k * bucket, tz=UTC),
                cpu_pct=mean([p.cpu_pct for p in g]),
                mem_pct=mx([p.mem_pct for p in g]),
                disk_used=mx([p.disk_used for p in g]),
                load1=mx([p.load1 for p in g]),
                wp_running=mx([p.wp_running for p in g]),
                wp_pending=mx([p.wp_pending for p in g]),
            )
        )
    return out

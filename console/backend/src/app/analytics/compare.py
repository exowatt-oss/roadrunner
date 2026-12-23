"""Lane vs GitHub Actions: one honest, fleet-wide answer (pure, unit-tested).

Per repository, over the same window (runs counted by creation time):

* **GitHub Actions CI**, the repo's CI workflows (``kind = 'ci'``), successful
  completed runs: run time = ``run_started_at → updated_at``, queue =
  ``created_at → run_started_at`` (first attempts only: a re-run keeps the
  original ``created_at``, so its "queue" would be the gap between attempts).
* **Lane CI**, Woodpecker pipelines whose CI workflows (every non-deploy
  workflow) all succeeded: run time = the CI workflows' wall time
  (``an_pipelines.ci_s``), queue = pipeline created → first CI workflow start.
  Split by the CI steps' Dagger output into *cold* (``dep cache: miss``),
  *warm* (checks ran on a warm dependency cache) and *cache hits* (every call
  ``CACHED``: an identical tree, a few seconds). Cache hits never count as warm
  and never enter the comparison; GitHub Actions has no equivalent.
* **Ratio** = (GHA run p50 + GHA queue p50) / (lane executed-run p50 + lane
  queue p50). > 1 means the lane is faster.
* **Deploy, merge → healthy**, GitHub Actions: successful non-PR runs of the
  deploy workflows, ``created_at → updated_at``. Lane: pipelines whose deploy
  step deployed (``interlock: deployed``), pipeline created → deploy workflow
  finished (``ci/failsafe-deploy`` success; provisioning reports success only
  once the health check passes).
* **Success rate**, raw: real test failures, flakes and infra failures alike.

Totals over repos with enough data (≥ ``MIN_RUNS`` successful runs on each
side):

* **Volume-weighted speedup** = Σ Nᵢ·GHA wallᵢ / Σ Nᵢ·lane wallᵢ, Nᵢ = the
  repo's GitHub Actions CI runs in the window, "what if every GitHub Actions CI
  run had run on the lane", each at its repo's p50.
* **Median of ratios**, the typical repo, unweighted.
* **Minutes/week**, the same Nᵢ at each side's p50 (machine time = run only,
  wall = run + queue); **GitHub Actions minutes avoided** = the run time of every
  completed CI and deploy run of these repos, priced at the org's Linux rate.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.analytics import classify
from app.analytics.schemas import Meta
from app.util import quantile, seconds_between

MIN_RUNS = 3
# GitHub billing API (/organizations/acme-org/settings/billing/usage, Oct 2026):
# SKU "Actions Linux", pricePerUnit 0.006 USD/min, the same in acme-apps.
GHA_USD_PER_MIN = 0.006
GHA_PRICE_SOURCE = "GitHub billing API, Actions Linux SKU, acme-org + acme-apps, Oct 2026"
# Ratios within this band of 1.0 read as "about even".
EVEN_BAND = 0.05

PR_EVENTS = {"pull_request", "pull_request_target", "merge_group"}
GHA_BAD = {"failure", "timed_out", "startup_failure"}
WP_BAD = {"failure", "error", "killed"}

WINDOWS: dict[str, int] = {"7d": 7, "30d": 30}
Window = Literal["7d", "30d"]


# ----------------------------------------------------------------- schemas


class Dist(BaseModel):
    n: int = 0
    p50: float | None = None
    p95: float | None = None


class GhaSide(BaseModel):
    runs: int = 0  # completed CI runs (any conclusion but skipped) = the weight
    success_rate: float | None = None
    run: Dist = Field(default_factory=Dist)
    queue: Dist = Field(default_factory=Dist)
    wall_p50: float | None = None
    workflows: list[str] = Field(default_factory=list)


class LaneSide(BaseModel):
    runs: int = 0  # finished pipelines with a CI workflow
    success_rate: float | None = None
    cold: Dist = Field(default_factory=Dist)
    warm: Dist = Field(default_factory=Dist)
    cache_hits: Dist = Field(default_factory=Dist)
    executed: Dist = Field(default_factory=Dist)  # cold + warm: what the ratio uses
    queue: Dist = Field(default_factory=Dist)
    wall_p50: float | None = None


class DeploySide(BaseModel):
    gha: Dist = Field(default_factory=Dist)
    lane: Dist = Field(default_factory=Dist)


class CompareRepo(BaseModel):
    repo: str
    name: str
    repo_id: int
    gha: GhaSide = Field(default_factory=GhaSide)
    lane: LaneSide = Field(default_factory=LaneSide)
    deploy: DeploySide = Field(default_factory=DeploySide)
    ratio: float | None = None  # GHA wall / lane wall; > 1 = lane faster
    sufficient: bool = False
    insufficient_reason: str | None = None
    gha_runs_per_week: float = 0.0
    gha_minutes_per_week: float = 0.0  # run time of every completed CI + deploy run
    weight_share: float | None = None  # this repo's share of Σ N·GHA wall (sufficient repos)


class Verdict(BaseModel):
    direction: Literal["faster", "slower", "even", "unknown"] = "unknown"
    factor: float | None = None  # ≥ 1: "factor× faster/slower"


class CompareTotals(BaseModel):
    repos: int = 0
    sufficient: int = 0
    faster: int = 0
    slower: int = 0
    weighted_speedup: float | None = None
    weighted: Verdict = Field(default_factory=Verdict)
    median_ratio: float | None = None
    median: Verdict = Field(default_factory=Verdict)
    # The heaviest repo by Σ N·GHA wall, and the verdict without it: one busy,
    # slow repo can carry the weighted number on its own.
    top_repo: str | None = None
    top_share: float | None = None
    weighted_without_top: float | None = None
    without_top: Verdict = Field(default_factory=Verdict)
    gha_runs_per_week: float = 0.0  # weights (sufficient repos)
    wall_min_per_week_gha: float = 0.0
    wall_min_per_week_lane: float = 0.0
    wall_min_saved_per_week: float = 0.0  # may be negative
    machine_min_per_week_gha: float = 0.0
    machine_min_per_week_lane: float = 0.0
    gha_minutes_per_week: float = 0.0  # every completed CI + deploy run, all repos
    usd_avoided_per_week: float = 0.0
    usd_per_min: float = GHA_USD_PER_MIN
    price_source: str = GHA_PRICE_SOURCE


class CompareOut(Meta):
    window: str = "7d"
    gha_synced_at: datetime | None = None
    totals: CompareTotals = Field(default_factory=CompareTotals)
    repos: list[CompareRepo] = Field(default_factory=list)


# ----------------------------------------------------------------- math


def dist(values: Iterable[float | None]) -> Dist:
    xs = [v for v in values if v is not None]
    return Dist(n=len(xs), p50=quantile(xs, 0.5), p95=quantile(xs, 0.95))


def verdict(ratio: float | None) -> Verdict:
    """ratio = GHA / lane. 2.0 → 2.0× faster; 0.5 → 2.0× slower."""
    if ratio is None or ratio <= 0:
        return Verdict()
    if abs(ratio - 1) < EVEN_BAND:
        return Verdict(direction="even", factor=1.0)
    if ratio > 1:
        return Verdict(direction="faster", factor=ratio)
    return Verdict(direction="slower", factor=1 / ratio)


def weighted_speedup(items: Iterable[tuple[float, float, float]]) -> float | None:
    """Σ n·gha / Σ n·lane over (n, gha_wall, lane_wall)."""
    num = den = 0.0
    for n, g, lane in items:
        num += n * g
        den += n * lane
    return num / den if den > 0 and num > 0 else None


def _wall(run: float | None, queue: float | None) -> float | None:
    if run is None:
        return None
    return run + (queue or 0.0)


def _rate(ok: int, bad: int) -> float | None:
    return ok / (ok + bad) if ok + bad else None


def _ci_workflows(p: dict) -> list[dict]:
    return [w for w in p.get("workflows") or [] if "deploy" not in str(w.get("n") or "").lower()]


def _deploy_finished(p: dict) -> int | None:
    ends = [w.get("f") for w in p.get("workflows") or [] if "deploy" in str(w.get("n") or "").lower() and w.get("f")]
    return max(ends) if ends else None


def gha_side(rows: list[dict]) -> GhaSide:
    done = [r for r in rows if r.get("status") == "completed" and r.get("conclusion") != "skipped"]
    ok = [r for r in done if r.get("conclusion") == "success"]
    bad = sum(r.get("conclusion") in GHA_BAD for r in done)
    run = dist(seconds_between(r.get("run_started_at"), r.get("updated_at")) for r in ok)
    queue = dist(
        seconds_between(r.get("created_at"), r.get("run_started_at")) for r in ok if (r.get("attempt") or 1) == 1
    )
    return GhaSide(
        runs=len(done),
        success_rate=_rate(len(ok), bad),
        run=run,
        queue=queue,
        wall_p50=_wall(run.p50, queue.p50),
        workflows=sorted({str(r.get("workflow") or "") for r in rows if r.get("workflow")}),
    )


def lane_side(pipelines: list[dict]) -> LaneSide:
    ok_runs: list[tuple[str, float, float | None]] = []  # (state, run, queue)
    n_ok = n_bad = runs = 0
    for p in pipelines:
        wfs = _ci_workflows(p)
        if not wfs or p.get("ci_s") is None:
            continue
        states = [str(w.get("s") or "") for w in wfs]
        if all(s == "success" for s in states):
            n_ok += 1
            runs += 1
        elif any(s in WP_BAD for s in states):
            n_bad += 1
            runs += 1
            continue
        else:
            continue  # unfinished / skipped
        created = p.get("created")
        starts = [w["a"] for w in wfs if w.get("a")]
        queue = None
        if created is not None and starts:
            q = min(starts) - created.timestamp()
            queue = q if q >= 0 else None
        if queue is None:
            queue = p.get("queue_s")
        st = p.get("ci_state")
        bucket = "cache" if st == classify.CACHED else "cold" if st == classify.COLD else "warm"
        ok_runs.append((bucket, float(p["ci_s"]), queue))
    executed = [(b, r, q) for b, r, q in ok_runs if b != "cache"]
    ex = dist(r for _, r, _ in executed)
    qd = dist(q for _, _, q in executed)
    return LaneSide(
        runs=runs,
        success_rate=_rate(n_ok, n_bad),
        cold=dist(r for b, r, _ in ok_runs if b == "cold"),
        warm=dist(r for b, r, _ in ok_runs if b == "warm"),
        cache_hits=dist(r for b, r, _ in ok_runs if b == "cache"),
        executed=ex,
        queue=qd,
        wall_p50=_wall(ex.p50, qd.p50),
    )


def deploy_side(pipelines: list[dict], gha_deploy: list[dict]) -> DeploySide:
    gha = dist(
        seconds_between(r.get("created_at"), r.get("updated_at"))
        for r in gha_deploy
        if r.get("status") == "completed" and r.get("conclusion") == "success" and r.get("event") not in PR_EVENTS
    )
    lane_vals = []
    for p in pipelines:
        if p.get("deploy_outcome") != classify.DEPLOYED or p.get("created") is None:
            continue
        end = _deploy_finished(p)
        if end is None:
            continue
        d = end - p["created"].timestamp()
        if d >= 0:
            lane_vals.append(d)
    return DeploySide(gha=gha, lane=dist(lane_vals))


def compare(
    pipelines: list[dict],
    gha: list[dict],
    repos: dict[int, str],
    since: datetime,
    days: float,
) -> tuple[list[CompareRepo], CompareTotals]:
    weeks = days / 7
    pw = [p for p in pipelines if p.get("created") is not None and p["created"] >= since]
    gw = [r for r in gha if r.get("created_at") is not None and r["created_at"] >= since]
    out: list[CompareRepo] = []
    for rid, full in repos.items():
        mine = [p for p in pw if p["repo_id"] == rid]
        gh = [r for r in gw if str(r.get("repo") or "").lower() == full.lower()]
        g = gha_side([r for r in gh if r.get("kind") == "ci"])
        lane = lane_side(mine)
        dep = deploy_side(mine, [r for r in gh if r.get("kind") == "deploy"])
        gha_min = (
            sum(
                seconds_between(r.get("run_started_at"), r.get("updated_at")) or 0.0
                for r in gh
                if r.get("status") == "completed" and r.get("conclusion") != "skipped"
            )
            / 60
        )
        reasons = []
        if g.run.n < MIN_RUNS:
            reasons.append(f"{g.run.n} successful GitHub Actions CI run{'' if g.run.n == 1 else 's'}")
        if lane.executed.n < MIN_RUNS:
            reasons.append(f"{lane.executed.n} executed lane run{'' if lane.executed.n == 1 else 's'}")
        ratio = g.wall_p50 / lane.wall_p50 if g.wall_p50 and lane.wall_p50 else None
        out.append(
            CompareRepo(
                repo=full,
                name=full.rsplit("/", 1)[-1],
                repo_id=rid,
                gha=g,
                lane=lane,
                deploy=dep,
                ratio=ratio,
                sufficient=not reasons and ratio is not None,
                insufficient_reason=" · ".join(reasons) or (None if ratio is not None else "no comparable runs"),
                gha_runs_per_week=g.runs / weeks if weeks else 0.0,
                gha_minutes_per_week=gha_min / weeks if weeks else 0.0,
            )
        )
    ok = [r for r in out if r.sufficient]
    t = CompareTotals(repos=len(out), sufficient=len(ok))
    t.faster = sum(verdict(r.ratio).direction == "faster" for r in ok)
    t.slower = sum(verdict(r.ratio).direction == "slower" for r in ok)
    t.weighted_speedup = weighted_speedup((r.gha.runs, r.gha.wall_p50 or 0, r.lane.wall_p50 or 0) for r in ok)
    t.weighted = verdict(t.weighted_speedup)
    t.median_ratio = quantile([r.ratio for r in ok if r.ratio], 0.5)
    t.median = verdict(t.median_ratio)
    mass = {r.repo: r.gha.runs * (r.gha.wall_p50 or 0) for r in ok}
    total_mass = sum(mass.values())
    if total_mass > 0:
        for r in ok:
            r.weight_share = mass[r.repo] / total_mass
        top = max(ok, key=lambda r: mass[r.repo])
        t.top_repo, t.top_share = top.name, top.weight_share
        if len(ok) > 1:
            t.weighted_without_top = weighted_speedup(
                (r.gha.runs, r.gha.wall_p50 or 0, r.lane.wall_p50 or 0) for r in ok if r is not top
            )
            t.without_top = verdict(t.weighted_without_top)
    if weeks:
        t.gha_runs_per_week = sum(r.gha.runs for r in ok) / weeks
        t.wall_min_per_week_gha = sum(r.gha.runs * (r.gha.wall_p50 or 0) for r in ok) / weeks / 60
        t.wall_min_per_week_lane = sum(r.gha.runs * (r.lane.wall_p50 or 0) for r in ok) / weeks / 60
        t.wall_min_saved_per_week = t.wall_min_per_week_gha - t.wall_min_per_week_lane
        t.machine_min_per_week_gha = sum(r.gha.runs * (r.gha.run.p50 or 0) for r in ok) / weeks / 60
        t.machine_min_per_week_lane = sum(r.gha.runs * (r.lane.executed.p50 or 0) for r in ok) / weeks / 60
        t.gha_minutes_per_week = sum(r.gha_minutes_per_week for r in out)
        t.usd_avoided_per_week = t.gha_minutes_per_week * GHA_USD_PER_MIN

    def key(r: CompareRepo) -> tuple:
        return (not r.sufficient, -(r.ratio or 0), r.name.lower())

    out.sort(key=key)
    return out, t

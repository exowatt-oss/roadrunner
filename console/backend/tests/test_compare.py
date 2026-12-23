"""Lane vs GitHub Actions comparison: ratio math, cold/warm/cache split,
insufficient-data marking, deploy merge → healthy, and the API shape."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.analytics import classify
from app.analytics import compare as cmp

NOW = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=7)
REPOS = {1: "acme-org/fast", 2: "acme-org/slow", 3: "acme-org/thin"}


def _gha(repo: str, i: int, run_s: float, queue_s: float, *, kind="ci", conclusion="success", event="push", attempt=1):
    created = NOW - timedelta(hours=10 + i)
    started = created + timedelta(seconds=queue_s)
    return {
        "repo": repo,
        "run_id": hash((repo, i, kind)) & 0xFFFFFFF,
        "attempt": attempt,
        "workflow": "ci.yml" if kind == "ci" else "deploy-app.yml",
        "kind": kind,
        "event": event,
        "status": "completed",
        "conclusion": conclusion,
        "created_at": created,
        "run_started_at": started,
        "updated_at": started + timedelta(seconds=run_s),
    }


def _wp(rid: int, n: int, ci_s: float, queue_s: float, *, state=classify.WARM, ci_ok=True, deploy=None):
    created = NOW - timedelta(hours=10 + n)
    a = int(created.timestamp() + queue_s)
    wfs = [{"n": "ci", "s": "success" if ci_ok else "failure", "a": a, "f": int(a + ci_s), "steps": []}]
    if deploy is not None:
        wfs.append({"n": "deploy", "s": "success", "a": int(a + ci_s), "f": int(a + ci_s + deploy), "steps": []})
    return {
        "repo_id": rid,
        "number": n,
        "repo": REPOS[rid],
        "status": "success" if ci_ok else "failure",
        "created": created,
        "queue_s": queue_s,
        "ci_s": ci_s,
        "ci_state": state,
        "deploy_outcome": classify.DEPLOYED if deploy is not None else classify.OFF,
        "workflows": wfs,
    }


# ----------------------------------------------------------------- pure helpers


def test_verdict_directions():
    assert cmp.verdict(2.0).direction == "faster" and cmp.verdict(2.0).factor == 2.0
    v = cmp.verdict(0.5)
    assert v.direction == "slower" and v.factor == pytest.approx(2.0)
    assert cmp.verdict(1.03).direction == "even"
    assert cmp.verdict(None).direction == "unknown" and cmp.verdict(0).factor is None


def test_weighted_speedup_is_ratio_of_weighted_sums_not_mean_of_ratios():
    # repo A: 10 runs, 300 s vs 100 s (3×); repo B: 1 run, 60 s vs 120 s (0.5×)
    k = cmp.weighted_speedup([(10, 300, 100), (1, 60, 120)])
    assert k == pytest.approx((10 * 300 + 60) / (10 * 100 + 120))
    assert cmp.weighted_speedup([]) is None
    assert cmp.weighted_speedup([(0, 300, 100)]) is None


# ----------------------------------------------------------------- per repo + totals


def _data():
    gha = []
    # fast: GHA 180 s run + 20 s queue, 6 successful CI runs + 1 failure + 1 skipped
    gha += [_gha(REPOS[1], i, 180, 20) for i in range(6)]
    gha.append(_gha(REPOS[1], 6, 90, 20, conclusion="failure"))
    gha.append(_gha(REPOS[1], 7, 0, 0, conclusion="skipped"))
    # a re-run: original created_at hours before; its "queue" must not count
    gha.append(_gha(REPOS[1], 8, 180, 7200, attempt=2))
    gha += [_gha(REPOS[1], 20 + i, 60, 5, kind="deploy") for i in range(3)]
    gha.append(_gha(REPOS[1], 30, 999, 5, kind="deploy", event="pull_request"))
    # slow: GHA 60 s + 0 s queue, 4 runs
    gha += [_gha(REPOS[2], i, 60, 0) for i in range(4)]
    # thin: plenty of GHA, 2 executed lane runs
    gha += [_gha(REPOS[3], i, 100, 0) for i in range(5)]

    wp = []
    # fast: warm 40 s ×3, cold 120 s ×1, cache hits 5 s ×4, one failure; queue 4 s
    wp += [_wp(1, n, 40, 4) for n in range(1, 4)]
    wp.append(_wp(1, 4, 120, 4, state=classify.COLD))
    wp += [_wp(1, n, 5, 4, state=classify.CACHED) for n in range(5, 9)]
    wp.append(_wp(1, 9, 30, 4, ci_ok=False))
    wp.append(_wp(1, 10, 40, 4, deploy=50))
    # slow: 120 s + 0 queue ×3
    wp += [_wp(2, n, 120, 0) for n in range(1, 4)]
    # thin: 2 executed + many cache hits (cache hits never make a repo sufficient)
    wp += [_wp(3, n, 50, 0) for n in range(1, 3)]
    wp += [_wp(3, n, 5, 0, state=classify.CACHED) for n in range(3, 9)]
    # outside the window
    wp.append({**_wp(2, 99, 9999, 0), "created": SINCE - timedelta(hours=1)})
    return wp, gha


def test_compare_per_repo_split_and_ratio():
    wp, gha = _data()
    repos, _ = cmp.compare(wp, gha, REPOS, SINCE, 7)
    by = {r.name: r for r in repos}
    f = by["fast"]
    assert f.gha.runs == 8  # 6 ok + 1 failure + 1 re-run; skipped left out
    assert f.gha.run.n == 7 and f.gha.run.p50 == 180
    assert f.gha.queue.n == 6 and f.gha.queue.p50 == 20  # re-run's 2 h "queue" excluded
    assert f.gha.success_rate == pytest.approx(7 / 8)
    assert f.lane.cache_hits.n == 4 and f.lane.cold.n == 1 and f.lane.warm.n == 4
    assert f.lane.executed.n == 5 and f.lane.executed.p50 == 40
    assert f.lane.queue.p50 == pytest.approx(4)
    assert f.lane.success_rate == pytest.approx(9 / 10)
    assert f.ratio == pytest.approx(200 / 44)
    assert f.sufficient
    # deploy: GHA push runs created → updated (5 + 60), PR-event run left out; lane created → deploy finished
    assert f.deploy.gha.n == 3 and f.deploy.gha.p50 == 65
    assert f.deploy.lane.n == 1 and f.deploy.lane.p50 == pytest.approx(4 + 40 + 50)

    s = by["slow"]
    assert s.ratio == pytest.approx(0.5) and s.sufficient and s.lane.executed.n == 3  # out-of-window row ignored

    t = by["thin"]
    assert not t.sufficient and t.insufficient_reason == "2 executed lane runs"

    assert [r.name for r in repos] == ["fast", "slow", "thin"]  # by ratio, insufficient last


def test_compare_totals():
    wp, gha = _data()
    _, t = cmp.compare(wp, gha, REPOS, SINCE, 7)
    assert t.repos == 3 and t.sufficient == 2 and t.faster == 1 and t.slower == 1
    want = (8 * 200 + 4 * 60) / (8 * 44 + 4 * 120)
    assert t.weighted_speedup == pytest.approx(want)
    assert t.weighted.direction == "faster" and t.weighted.factor == pytest.approx(want)
    assert t.median_ratio == pytest.approx((200 / 44 + 0.5) / 2)
    # heaviest repo by N·GHA wall: fast (8·200) vs slow (4·60)
    assert t.top_repo == "fast" and t.top_share == pytest.approx(1600 / 1840)
    assert t.weighted_without_top == pytest.approx(0.5) and t.without_top.direction == "slower"
    assert t.gha_runs_per_week == 12
    assert t.wall_min_saved_per_week == pytest.approx((8 * 200 + 4 * 60 - 8 * 44 - 4 * 120) / 60)
    assert t.machine_min_per_week_gha == pytest.approx((8 * 180 + 4 * 60) / 60)
    assert t.machine_min_per_week_lane == pytest.approx((8 * 40 + 4 * 120) / 60)
    # every completed non-skipped CI + deploy run of every repo (incl. thin, failures, PR deploys)
    gha_s = 7 * 180 + 90 + 3 * 60 + 999 + 4 * 60 + 5 * 100
    assert t.gha_minutes_per_week == pytest.approx(gha_s / 60)
    assert t.usd_avoided_per_week == pytest.approx(gha_s / 60 * cmp.GHA_USD_PER_MIN)


def test_compare_30d_normalises_per_week():
    wp, gha = _data()
    _, t7 = cmp.compare(wp, gha, REPOS, SINCE, 7)
    _, t30 = cmp.compare(wp, gha, REPOS, NOW - timedelta(days=30), 30)
    assert t30.gha_runs_per_week == pytest.approx(t7.gha_runs_per_week * 7 / 30)


def test_compare_slower_overall_reads_slower():
    gha = [_gha(REPOS[2], i, 60, 0) for i in range(5)]
    wp = [_wp(2, n, 150, 0) for n in range(1, 6)]
    _, t = cmp.compare(wp, gha, {2: REPOS[2]}, SINCE, 7)
    assert t.weighted.direction == "slower" and t.weighted.factor == pytest.approx(2.5)
    assert t.wall_min_saved_per_week < 0


def test_compare_api_without_database(auth_client):
    r = auth_client.get("/api/compare?window=30d")
    assert r.status_code == 200
    body = r.json()
    assert body["window"] == "30d" and body["days"] == 30
    assert body["configured"] is False
    assert auth_client.get("/api/compare?window=90d").status_code == 422


def test_gha_order_backfills_new_repos_first_then_resumes_after_cursor():
    from app.analytics.collect import gha_order

    repos = {"o/a", "o/b", "o/c", "o/new"}
    seen = {"o/a", "o/b", "o/c"}
    assert gha_order(repos, seen, None) == ["o/new", "o/a", "o/b", "o/c"]
    # a tick that ran out of budget after o/a: the next one resumes at o/b, never the top
    assert gha_order(repos, seen, "o/a") == ["o/new", "o/b", "o/c"]
    assert gha_order(repos, seen, "o/c") == ["o/new"]

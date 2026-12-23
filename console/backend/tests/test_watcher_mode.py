"""Deploy-mode switch + automatic failover (app.watcher.lanes): the fleet switch, the 5-min
debounce, the deploy-api alert, the per-repo outage drill. Real ticks against native
Postgres (ROADRUNNER_TEST_DATABASE_URL) with the fakes of test_watcher_lanes."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.watcher import lanes
from tests.test_watcher_lanes import RF, WF, flip, gha_run, kinds, sha, tick
from tests.test_watcher_lanes import env as env  # noqa: F401, pytest fixture
from tests.test_watcher_tick import BASE, MIN, T0
from tests.test_watcher_tick import dsn as dsn  # noqa: F401, pytest fixture

# ---------------------------------------------------------------- pure debounce (no database)


def _run(samples, start=T0, step=MIN, **kw):
    state = dict(down=False, bad=0, good=0, bad_since=None, last_at=None)
    out = []
    for i, ok in enumerate(samples):
        now = start + i * step
        down, bad, good, since, changed = lanes.debounce(
            ok,
            now,
            down=state["down"],
            bad=state["bad"],
            good=state["good"],
            bad_since=state["bad_since"],
            last_at=state["last_at"],
            down_after=kw.get("down_after", timedelta(minutes=5)),
            min_bad=kw.get("min_bad", 2),
            up_after=kw.get("up_after", 3),
        )
        state.update(down=down, bad=bad, good=good, bad_since=since, last_at=now)
        out.append(changed)
    return out


def test_debounce_needs_five_minutes_of_failures_in_a_row():
    assert _run([False] * 5) == [None] * 5, "t+0…t+4: 4 min of failures"
    assert _run([False] * 6)[-1] == "down", "t+5: 5 min"
    assert "down" not in _run([False, False, False, False, True, False, False, False, False])
    # Unknown samples neither break nor extend a streak's start.
    assert _run([False, None, False, None, False, False])[-1] == "down"


def test_debounce_up_after_three_good_and_a_gap_restarts_the_streak():
    changes = _run([False] * 6 + [True, True, True])
    assert changes[5] == "down" and changes[-1] == "up"
    # Two samples 10 min apart are not "continuously" unhealthy.
    assert _run([False, False], step=timedelta(minutes=10)) == [None, None]


def test_platform_probe_reads_provisioning_api_health():
    import httpx

    class S:
        deploy_target_health_url = "http://prov.test/api/health"

    def ok(req):
        return httpx.Response(200, json={"status": "ok", "service": "deploy-api"})

    def bad(req):
        return httpx.Response(503, text="no")

    def boom(req):
        raise httpx.ConnectTimeout("x")

    assert lanes.probe_platform(S, httpx.Client(transport=httpx.MockTransport(ok))) == (
        True,
        "deploy-api healthy",
    )
    assert lanes.probe_platform(S, httpx.Client(transport=httpx.MockTransport(bad)))[0] is False
    assert "unreachable" in lanes.probe_platform(S, httpx.Client(transport=httpx.MockTransport(boom)))[1]

    class N:
        deploy_target_health_url = ""

    assert lanes.probe_platform(N)[0] is None


# ---------------------------------------------------------------- ticks (native Postgres)

db = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")


def fleet(store, mode, at, who="alice@example.com", reason="maintenance"):
    store.fleet_set(mode, who, reason, at)


@db
def test_fleet_gha_falls_back_every_lane_without_resume_or_hold_and_back(env):  # noqa: F811
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    assert gh.wf[(RF, WF)] == "disabled_manually" and wp.last(RF) == "on"
    for rnd in range(3):  # three fleet round trips in a day never hold the repo
        t = T0 + rnd * 60 * MIN + MIN
        fleet(store, "gha", t)
        assert store.fleet()["mode"] == "gha"
        tick(env, t)
        lane = store.lane(RF)
        assert lane["fallback_cause"] == lanes.CAUSE_FLEET and "fleet switch" in lane["fallback_reason"]
        assert gh.wf[(RF, WF)] == "active" and wp.last(RF) == "off", "GHA on, Roadrunner's deploy off"
        assert gh.dispatched == [], "HEAD was deployed: nothing to dispatch"
        for i in range(1, 30):  # no auto-resume while the fleet switch says GitHub Actions
            tick(env, t + i * MIN)
        assert store.lane(RF)["fallback_since"] is not None and gh.wf[(RF, WF)] == "active"
        fleet(store, "roadrunner", t + 30 * MIN)
        tick(env, t + 30 * MIN)  # no 15-min wait after a fleet switch-back
        lane = store.lane(RF)
        assert lane["fallback_since"] is None and not lane["held"], lane
        assert gh.wf[(RF, WF)] == "disabled_manually"
        tick(env, t + 31 * MIN)
        assert wp.last(RF) == "on"
    assert kinds(store, RF).count("roadrunner_fleet_fallback") == 3
    assert "roadrunner_fallback" not in kinds(store, RF) and "roadrunner_fallback_held" not in kinds(store)
    fm = [e for e in store.events(limit=500) if e["kind"] == "fleet_mode"]
    assert len(fm) == 6 and fm[0]["actor"] == "alice@example.com"


@db
def test_fleet_switch_is_idempotent(env):  # noqa: F811
    s, store, gh, wp = env
    for _ in range(3):
        fleet(store, "gha", T0)
    assert kinds(store).count("fleet_mode") == 1
    fleet(store, "roadrunner", T0 + MIN)
    fleet(store, "roadrunner", T0 + MIN)
    assert kinds(store).count("fleet_mode") == 2


@db
def test_fleet_gha_waits_for_a_roadrunner_deploy_in_flight(env, monkeypatch):  # noqa: F811
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("p"))
    gh.status[(RF, sha("p"))] = "pending"
    monkeypatch.setattr(wp, "pipelines", lambda rid: [{"commit": sha("p"), "status": "running", "number": 5}])
    fleet(store, "gha", T0 + MIN)
    for i in range(1, 4):
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is None, "Roadrunner is deploying HEAD: no hand-over yet"
    assert gh.dispatched == [] and wp.last(RF) == "off", "no new Roadrunner deploys start"
    gh.status[(RF, sha("p"))] = "success"
    monkeypatch.setattr(wp, "pipelines", lambda rid: [{"commit": sha("p"), "status": "success", "number": 5}])
    tick(env, T0 + 4 * MIN)
    lane = store.lane(RF)
    assert lane["fallback_cause"] == lanes.CAUSE_FLEET and gh.wf[(RF, WF)] == "active"
    assert gh.dispatched == [], "deployed by Roadrunner: no double deploy"


@db
def test_fleet_gha_dispatches_an_undeployed_head_once(env):  # noqa: F811
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("u"))  # Roadrunner CI still running, its deploy not started
    tick(env, T0 + MIN)
    fleet(store, "gha", T0 + 2 * MIN)
    for i in range(2, 6):
        tick(env, T0 + i * MIN)
    assert gh.dispatched == [(RF, WF, sha("u"))] and wp.last(RF) == "off"


@db
def test_fleet_switch_back_holds_a_lane_whose_main_ci_is_red(env, monkeypatch):  # noqa: F811
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    fleet(store, "gha", T0 + MIN)
    tick(env, T0 + MIN)
    gh.push(RF, sha("r"))
    gh.runs[RF].append(gha_run(9, sha("r"), T0 + 2 * MIN))  # GitHub Actions deployed it anyway
    monkeypatch.setattr(wp, "pipelines", lambda rid: [{"commit": sha("r"), "status": "failure", "number": 8}])
    monkeypatch.setattr(
        wp,
        "pipeline",
        lambda rid, n: {"workflows": [{"name": "ci", "state": "failure"}, {"name": "deploy", "state": "skipped"}]},
        raising=False,
    )
    tick(env, T0 + 3 * MIN)
    fleet(store, "roadrunner", T0 + 4 * MIN)
    tick(env, T0 + 4 * MIN)
    lane = store.lane(RF)
    assert lane["held"] and lane["fallback_cause"] == lanes.CAUSE_FLEET_CI_RED
    assert gh.wf[(RF, WF)] == "active" and "lane_fleet_skipped" in kinds(store, RF)
    for i in range(5, 30):
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is not None, "stays on GitHub Actions until re-armed"
    flip(store, T0 + 30 * MIN)  # gh rr mode roadrunner -R … re-arms it
    tick(env, T0 + 30 * MIN)
    assert store.lane(RF)["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"


@db
def test_outage_drill_fails_one_repo_over_after_five_minutes_and_returns(env):  # noqa: F811
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    store.lane_update(RF, drill_kind="outage", drill_since=T0 + MIN, drill_until=T0 + 12 * MIN, drill_by="x")
    for i in range(1, 6):
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is None, "simulated outage only 4 min old"
    tick(env, T0 + 6 * MIN)
    lane = store.lane(RF)
    assert lane["fallback_cause"] == lanes.CAUSE_OUTAGE and "failover drill" in lane["fallback_reason"]
    assert gh.wf[(RF, WF)] == "active" and wp.last(RF) == "off"
    assert "roadrunner_down" not in kinds(store), "a drill never claims the real Roadrunner is down"
    assert "roadrunner_outage_fallback" in kinds(store, RF)
    for i in range(7, 27):  # drill ends at T0+12; sustained health: 15 min after that
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is not None
    tick(env, T0 + 27 * MIN)
    assert store.lane(RF)["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"
    assert wp.last(RF) == "on" and not store.lane(RF)["held"]


@db
def test_apps_platform_down_alerts_and_starts_no_fallback(env, monkeypatch):  # noqa: F811
    s, store, gh, wp = env
    state = {"ok": False}
    monkeypatch.setattr(lanes, "probe_platform", lambda settings: (state["ok"], "deploy-api unreachable (x)"))
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("q"))
    gh.status[(RF, sha("q"))] = "failure"  # Roadrunner's deploy failed: deploy-api is down
    for i in range(1, 8):
        tick(env, T0 + i * MIN)
    assert "apps_platform_down" in kinds(store)
    assert store.lane(RF)["fallback_since"] is not None, "failed before the 5 min alert: normal fallback"
    # A later failure while the platform is known down starts no fallback.
    flip(store, T0 + 8 * MIN)
    tick(env, T0 + 8 * MIN)
    gh.push(RF, sha("w"))
    gh.status[(RF, sha("w"))] = "failure"
    for i in range(9, 12):
        tick(env, T0 + i * MIN)
    lane = store.lane(RF)
    assert lane["fallback_since"] is None and "apps platform down" in lane["last_check"]["detail"]
    assert "roadrunner_down" not in kinds(store), "deploy-api down is not a Roadrunner failover"
    state["ok"] = True
    for i in range(12, 16):  # up after 3 good checks: then the failed deploy falls back
        tick(env, T0 + i * MIN)
    assert "apps_platform_up" in kinds(store) and store.lane(RF)["fallback_sha"] == sha("w")

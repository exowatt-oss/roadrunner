"""Unit tests for the watcher's pure decision logic (app.watcher.rules)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.watcher import rules
from app.watcher.rules import AutoState, Head, Incident, RepoConfig, Run, StatusView, WatchConfig

T0 = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
CFG = WatchConfig()
MIN = timedelta(minutes=1)
REPO = RepoConfig(repo="acme-apps/web-app")


def run(
    i: int,
    sha: str = "a" * 40,
    status: str = "completed",
    conclusion: str | None = "success",
    age_min: float = 0,
    event: str = "push",
    attempt: int = 1,
) -> Run:
    return Run(
        id=i,
        head_sha=sha,
        status=status,
        conclusion=conclusion,
        created_at=T0 - timedelta(minutes=age_min),
        event=event,
        run_attempt=attempt,
    )


def feed(samples: list[bool], start: datetime = T0, state: AutoState | None = None):
    st, events = state or AutoState(), []
    for i, bad in enumerate(samples):
        st, ev = rules.step(st, bad, start + i * MIN, CFG)
        if ev:
            events.append((i, ev))
    return st, events


# ---------------------------------------------------------------- hysteresis


def test_trips_after_three_consecutive_bad_samples():
    st, ev = feed([True, True, True])
    assert st.tripped and ev == [(2, "trip")]


def test_two_bad_then_good_never_trips():
    st, ev = feed([True, True, False, True, True, False])
    assert not st.tripped and ev == []


def test_clears_only_after_fifteen_minutes_healthy():
    st, _ = feed([True] * 3)
    st, ev = feed([False] * 15, start=T0 + 3 * MIN, state=st)  # healthy for 14 min so far
    assert st.tripped and ev == []
    st, ev = feed([False], start=T0 + 18 * MIN, state=st)  # 15 min since first healthy sample
    assert not st.tripped and ev == [(0, "clear")]


def test_one_bad_sample_restarts_the_clear_window():
    st, _ = feed([True] * 3)
    st, _ = feed([False] * 10 + [True] + [False] * 10, start=T0 + 3 * MIN, state=st)
    assert st.tripped  # the healthy run restarted at the bad sample: only 9 min healthy now


def test_sample_gap_resets_streaks():
    st, _ = feed([True, True])
    st, ev = rules.step(st, True, T0 + 30 * MIN, CFG)  # watcher was down 28 min
    assert not st.tripped and ev is None and st.bad_streak == 1


def test_slow_full_read_ticks_still_clear():
    """Lane on: a full-read tick over 170 repos takes 6-7 min; hysteresis must still work."""
    st, _ = feed([True, True, True])
    assert st.tripped
    t = T0 + 3 * MIN
    for _ in range(4):  # healthy samples 7 min apart: healthy for 21 min by the last
        t += 7 * MIN
        st, ev = rules.step(st, False, t, CFG)
    assert not st.tripped and ev == "clear"


def test_override_modes():
    tripped = AutoState(tripped=True)
    calm = AutoState()
    assert rules.effective("auto", tripped) and not rules.effective("auto", calm)
    assert rules.effective("force_on", calm)
    assert not rules.effective("force_off", tripped)


# ---------------------------------------------------------------- status signals


def test_component_signal_states():
    for state, bad in [
        ("operational", False),
        ("degraded_performance", True),
        ("partial_outage", True),
        ("major_outage", True),
        ("under_maintenance", False),
    ]:
        assert rules.signal_component(StatusView(actions_component=state)).bad is bad
    assert rules.signal_component(StatusView(actions_component=None, ok=False)).bad is None


def test_incident_signal_is_name_based_and_ends_at_monitoring():
    named = Incident(id="1", name="Incident with Actions", status="investigating")
    assert rules.signal_incident(StatusView("operational", (named,))).bad is True
    monitoring = Incident(id="1", name="Incident with Actions", status="monitoring")
    assert rules.signal_incident(StatusView("operational", (monitoring,))).bad is False
    # A multi-service incident that merely *lists* Actions is the component signal's job.
    listed = Incident(id="2", name="Incident with GitHub.com", status="investigating", components=("Actions",))
    assert rules.signal_incident(StatusView("operational", (listed,))).bad is False


def test_copilot_and_webhooks_incidents_are_never_bad():
    for name, comps in [
        ("Claude Fable 5 experiencing degraded performance", ("Copilot AI Model Providers",)),
        ("Incident with Webhooks", ("Webhooks",)),
        ("Some Copilot Cloud Agent jobs not starting", ()),
    ]:
        view = StatusView("operational", (Incident(id="x", name=name, status="investigating", components=comps),))
        assert not rules.sample_is_bad([rules.signal_component(view), rules.signal_incident(view)])


# ---------------------------------------------------------------- probes


def test_deploy_expected_respects_paths_ignore_and_skip_ci():
    h = Head(repo=REPO.repo, sha="a" * 40, first_seen_at=T0, files=("README.md", "docs/x.md"))
    assert not rules.deploy_expected(h, REPO.paths_ignore)
    h2 = Head(repo=REPO.repo, sha="a" * 40, first_seen_at=T0, files=("README.md", "src/App.tsx"))
    assert rules.deploy_expected(h2, REPO.paths_ignore)
    h3 = Head(repo=REPO.repo, sha="a" * 40, first_seen_at=T0, message="chore: bump [skip ci]", files=("src/a.ts",))
    assert not rules.deploy_expected(h3, REPO.paths_ignore)


def test_missing_run_probe():
    head = Head(repo=REPO.repo, sha="b" * 40, first_seen_at=T0 - 11 * MIN, files=("src/a.ts",))
    bad = rules.probe_missing_run([(REPO, head)], {REPO.repo: [run(1, sha="a" * 40)]}, T0, CFG)
    assert bad.bad is True
    young = Head(repo=REPO.repo, sha="b" * 40, first_seen_at=T0 - 9 * MIN, files=("src/a.ts",))
    assert rules.probe_missing_run([(REPO, young)], {REPO.repo: []}, T0, CFG).bad is False
    has = rules.probe_missing_run([(REPO, head)], {REPO.repo: [run(1, sha="b" * 40, status="queued")]}, T0, CFG)
    assert has.bad is False
    assert rules.probe_missing_run([(REPO, head)], {}, T0, CFG).bad is None  # API unreachable → unknown
    # GitHub never back-fills the missed run: once the failsafe lane deployed HEAD, it is handled.
    handled = rules.probe_missing_run([(REPO, head)], {REPO.repo: []}, T0, CFG, frozenset({"b" * 40}))
    assert handled.bad is False and "failsafe lane deployed it" in handled.detail


def test_stuck_queued_probe_ignores_concurrency_pending():
    q = {
        REPO.repo: [
            run(1, status="pending", conclusion=None, age_min=40),
            run(2, status="queued", conclusion=None, age_min=5),
        ]
    }
    assert rules.probe_stuck_queued(q, T0, CFG).bad is False
    q[REPO.repo].append(run(3, status="queued", conclusion=None, age_min=16))
    assert rules.probe_stuck_queued(q, T0, CFG).bad is True


def test_stuck_queued_probe_ignores_zombie_runs():
    # Live 2026-10-07: inventory-sync pr-checks queued since March, agent-core's ML bridge
    # schedule queued 23 days, both without jobs. They would trip the whole fleet.
    q = {
        REPO.repo: [
            run(1, status="queued", conclusion=None, age_min=5172 * 60),
            run(2, status="queued", conclusion=None, age_min=569 * 60),
        ]
    }
    sig = rules.probe_stuck_queued(q, T0, CFG)
    assert sig.bad is False and "2 zombie" in sig.detail
    q[REPO.repo].append(run(3, status="queued", conclusion=None, age_min=23 * 60))  # < 24 h: still an outage signal
    assert rules.probe_stuck_queued(q, T0, CFG).bad is True


# ---------------------------------------------------------------- lost Woodpecker workflow


def _lost_pipeline() -> dict:
    import json
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures" / "woodpecker_pipeline_lost_deploy.json").read_text())


def test_stalled_workflow_is_the_lost_deploy_of_pcu_platform_6():
    p = _lost_pipeline()  # real API shape: ci success, deploy running, no step started
    started = datetime.fromtimestamp(next(w for w in p["workflows"] if w["name"] == "deploy")["started"], UTC)
    after = timedelta(minutes=5)
    assert rules.stalled_workflows(p, started + timedelta(minutes=4), after) == []
    assert rules.stalled_workflows(p, started + timedelta(minutes=6), after) == ["deploy"]


def test_stalled_workflow_ignores_progress_and_queue_waits():
    after = timedelta(minutes=5)
    p = _lost_pipeline()
    deploy = next(w for w in p["workflows"] if w["name"] == "deploy")
    late = datetime.fromtimestamp(deploy["started"], UTC) + timedelta(hours=1)
    deploy["children"][0]["started"] = deploy["started"] + 3  # clone started: progressing (a slow step is not lost)
    assert rules.stalled_workflows(p, late, after) == []
    p = _lost_pipeline()
    deploy = next(w for w in p["workflows"] if w["name"] == "deploy")
    deploy["state"], deploy["started"] = "pending", 0  # waiting for a free agent slot
    assert rules.stalled_workflows(p, late, after) == []


# ---------------------------------------------------------------- deploy ownership


def test_head_deploy_state_and_stuck_runs():
    head = "c" * 40
    runs = [
        run(1, sha="b" * 40, status="queued", conclusion=None, age_min=30),
        run(2, sha=head, status="queued", conclusion=None, age_min=20),
    ]
    st = rules.head_deploy_state(head, runs, [], T0, CFG)
    assert not st.deployed and len(st.stuck) == 2 and not st.blocked_by_gha
    runs.append(run(3, sha=head, status="in_progress", conclusion=None, age_min=1))
    st = rules.head_deploy_state(head, runs, [], T0, CFG)
    assert st.blocked_by_gha  # in_progress is never cancelled; GHA owns it
    done = rules.head_deploy_state(head, [run(4, sha=head)], [], T0, CFG)
    assert done.deployed and done.gha_success
    assert rules.head_deploy_state(head, [], [head], T0, CFG).failsafe_deployed


def test_guard_only_cancels_first_attempt_push_runs_for_failsafe_deployed_commits():
    x = "d" * 40
    runs = [
        run(1, sha=x, status="queued", conclusion=None),
        run(2, sha=x, status="queued", conclusion=None, attempt=2),  # human re-run
        run(3, sha=x, status="queued", conclusion=None, event="workflow_dispatch"),
        run(4, sha=x, status="in_progress", conclusion=None),
        run(5, sha="e" * 40, status="queued", conclusion=None),
    ]
    assert [r.id for r in rules.guard_cancellable(runs, [x])] == [1]


def test_stalled_workflow_stuck_in_the_first_init_status_post():
    """Live repro: the deploy workflow is still `pending` in
    the DB but the queue has handed it to agent 2; ci finished at 04:05:14Z."""
    import json
    from pathlib import Path

    p = json.loads((Path(__file__).parent / "fixtures" / "woodpecker_pipeline_init_stuck.json").read_text())
    assigned = frozenset(p["queue_running"])
    ci_done = datetime.fromtimestamp(next(w for w in p["workflows"] if w["name"] == "ci")["finished"], UTC)
    after = timedelta(minutes=5)
    assert rules.stalled_workflows(p, ci_done + timedelta(minutes=4), after, assigned) == []
    assert rules.stalled_workflows(p, ci_done + timedelta(minutes=6), after, assigned) == ["deploy"]
    # Not handed to an agent (waiting for a free slot): never lost.
    assert rules.stalled_workflows(p, ci_done + timedelta(hours=1), after, frozenset()) == []

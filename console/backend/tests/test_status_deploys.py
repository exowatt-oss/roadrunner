"""Status-triggered deploys: exact-SHA CI, real jobs, and already-live skips."""

from dataclasses import replace

import httpx
import pytest

from app.watcher import lanes, rules
from app.watcher.sources import GitHubApp, GitHubError
from app.watcher.store import Store
from app.watcher.tick import _read_repo, run_tick
from tests.test_watcher_tick import BASE, HEAD, MIN, T0, FakeGH, FakeWP, healthy, settings
from tests.test_watcher_tick import dsn as dsn  # noqa: F401

CONTEXT = "ci/woodpecker/push/ci"
REPO = "acme-org/Build-Matrix-Service"
RC = rules.parse_watch_repos(f"{REPO}=deploy-app.yml;after=status:{CONTEXT}")[0]
CFG = rules.WatchConfig()


def row(i=1, **kw):
    return dict(
        id=i,
        head_sha=HEAD,
        head_branch="main",
        event="status",
        status="completed",
        conclusion="success",
        created_at=(T0 - 20 * MIN).isoformat(),
        updated_at=T0.isoformat(),
        **kw,
    )


def job(name, conclusion="success", status="completed"):
    return dict(name=name, conclusion=conclusion, status=status)


def source(jobs=(), statuses=None, runs=None):
    gh = object.__new__(GitHubApp)
    calls = []
    if statuses is None:
        statuses = [
            dict(
                id=1,
                context=CONTEXT,
                state="success",
                created_at=(T0 - 20 * MIN).isoformat(),
                updated_at=(T0 - 12 * MIN).isoformat(),
            )
        ]

    def req(method, path, **kw):
        calls.append((path, kw.get("params")))
        if path.endswith("/jobs"):
            return {"jobs": jobs}
        if path.endswith("/status"):
            return {"sha": HEAD, "statuses": statuses}
        if path.endswith("/runs"):
            return {"workflow_runs": [row()] if runs is None else runs}
        raise AssertionError(path)

    gh._req = req
    gh.calls = calls
    return gh


def probe(gh):
    head = rules.Head(REPO, HEAD, T0 - 60 * MIN, files=("src/app.py",))
    return rules.probe_missing_run(
        [(RC, head)], {REPO: gh.deploy_runs(RC, head_sha=HEAD)}, T0, CFG, trigger_runs={REPO: gh.trigger_runs(RC, HEAD)}
    )


@pytest.mark.parametrize("bad", ["status:", "status:has space", "status:a|tests.yml", "tests.yml|status:a"])
def test_invalid_or_mixed_status_prerequisites_are_rejected(bad):
    with pytest.raises(ValueError):
        rules.parse_watch_repos(f"o/r=d.yml;after={bad}")


def test_status_context_parser_and_guard():
    assert RC.status_contexts == (CONTEXT,)
    assert lanes.eligibility(RC) is None
    assert lanes.eligibility(replace(RC, after=("tests.yml",))) is not None
    automatic = rules.Run(1, HEAD, "queued", None, T0, event="status")
    manual = replace(automatic, id=2, event="workflow_dispatch")
    retry = replace(automatic, id=3, run_attempt=2)
    assert rules.guard_cancellable([automatic, manual, retry], [HEAD]) == [automatic]


def test_status_success_real_deploy_and_verify_are_healthy():
    gh = source([job("gate"), job("deploy / deploy"), job("deploy / verify")])
    assert probe(gh).bad is False
    run = gh.deploy_runs(RC, head_sha=HEAD)[0]
    assert run.deployment == "deployed" and gh.deployment_succeeded(RC, run)


def test_status_success_without_deploy_after_completion_window_alarms():
    gh = source(runs=[])
    assert probe(gh).bad is True
    assert "no deploy-app.yml run after 12 min" in probe(gh).detail
    gh = source(runs=[], statuses=[dict(id=1, context=CONTEXT, state="success", updated_at=(T0 - 9 * MIN).isoformat())])
    assert probe(gh).bad is False


def test_skipped_unrelated_wrapper_does_not_mask_missing_deploy():
    gh = source([job("gate", "skipped"), job("deploy / deploy", "skipped"), job("deploy / verify", "skipped")])
    assert probe(gh).bad is True


@pytest.mark.parametrize("live", ["b" * 40, None])
def test_green_gate_skipped_deploy_not_live_alarms(monkeypatch, live):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: httpx.Response(200, json={"commit": live}, request=httpx.Request("GET", a[0]))
    )
    gh = source([job("gate"), job("deploy / deploy", "skipped"), job("deploy / verify", "skipped")])
    assert probe(gh).bad is True


def test_skipped_because_exact_sha_is_already_live_is_healthy(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: httpx.Response(200, json={"commit": HEAD}, request=httpx.Request("GET", a[0]))
    )
    gh = source([job("gate"), job("deploy / deploy", "skipped"), job("deploy / verify", "skipped")])
    assert probe(gh).bad is False
    run = gh.deploy_runs(RC, head_sha=HEAD)[0]
    assert run.deployment == "already_live" and gh.deployment_succeeded(RC, run)


def test_unreadable_already_live_proof_is_unknown_not_success(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(503, request=httpx.Request("GET", a[0])))
    gh = source([job("gate"), job("deploy / deploy", "skipped")])
    signal = probe(gh)
    assert signal.bad is None and "health unreadable" in signal.detail


@pytest.mark.parametrize("state", ["failure", "error", "pending"])
def test_non_success_status_owes_no_deploy(state):
    gh = source(
        [job("gate", "skipped")], statuses=[dict(id=1, context=CONTEXT, state=state, updated_at=T0.isoformat())]
    )
    assert probe(gh).bad is False
    assert gh.required_ci_state(RC, HEAD)["state"] == ("waiting" if state == "pending" else "failed")


def test_pending_eligible_gate_is_a_deploy_not_a_skipped_wrapper():
    gh = source([job("gate", None, "in_progress")], runs=[{**row(), "status": "in_progress", "conclusion": None}])
    assert probe(gh).bad is False
    assert gh.deploy_runs(RC, head_sha=HEAD)[0].deployment == "active"


def test_wrapper_success_without_verify_never_settles_as_deployed():
    gh = source([job("gate"), job("deploy / deploy"), job("deploy / verify", "skipped")])
    run = gh.deploy_runs(RC, head_sha=HEAD)[0]
    assert run.conclusion != "success" and not gh.deployment_succeeded(RC, run)


def test_status_source_exact_sha_context_and_pagination():
    gh = source(runs=[])

    def req(method, path, **kw):
        assert path == f"/repos/{REPO}/commits/{HEAD}/status"
        page = kw["params"]["page"]
        rows = (
            [dict(context=f"other-{i}") for i in range(100)]
            if page == 1
            else [dict(id=4, context=CONTEXT, state="success", updated_at=(T0 - 12 * MIN).isoformat())]
        )
        return {"sha": HEAD, "statuses": rows}

    gh._req = req
    assert gh.required_ci_state(RC, HEAD)["ready_at"] == T0 - 12 * MIN
    gh._req = lambda *a, **k: {"sha": "b" * 40, "statuses": []}
    with pytest.raises(GitHubError, match="exact-SHA"):
        gh.required_ci_state(RC, HEAD)


class StatusGH(FakeGH):
    def __init__(self, gh):
        super().__init__()
        self.source = gh

    def deploy_runs(self, rc, **kw):
        return self.source.deploy_runs(rc, **kw)

    def trigger_runs(self, rc, sha):
        return self.source.trigger_runs(rc, sha)

    def raw_deploy_runs(self, rc, **kw):
        return self.source.raw_deploy_runs(rc, **kw)


@pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")
@pytest.mark.parametrize("state,bad", [("success", True), ("failure", False)])
def test_tick_revalidates_legacy_skipped_settlement_and_ci_failure_never_flips(dsn, state, bad):
    gh = StatusGH(
        source(
            [job("gate", "skipped")],
            statuses=[dict(id=1, context=CONTEXT, state=state, updated_at=(T0 - 12 * MIN).isoformat())],
        )
    )
    s = settings(
        dsn, watch_repos=f"{REPO}=deploy-app.yml;after=status:{CONTEXT}", watch_actuate=not bad, watch_gh_workers=4
    )
    wp = FakeWP()
    store = Store(dsn)
    store.migrate()
    store.first_seen(REPO, HEAD, T0 - 60 * MIN)
    store.settle_head(REPO, HEAD, "run_ok", T0 - 59 * MIN)
    for i in range(3):
        result = run_tick(s, now=T0 + i * MIN, gh=gh, wp=wp, status_fetcher=healthy)
        assert not result.errors
    assert store.load().auto.tripped is bad
    assert "on" not in wp.secret and wp.created == []


def test_full_tick_read_gets_prerequisite_despite_skipped_wrapper():
    gh = StatusGH(source([job("gate", "skipped")]))
    read = _read_repo(gh, RC, "full", HEAD, CFG, T0)
    assert read.runs == [] and read.trigger[0].conclusion == "success"


@pytest.mark.parametrize("state,expected", [("success", "ready"), ("failure", "failed"), ("pending", "waiting")])
def test_future_lane_flip_uses_status_prerequisite_not_tests(state, expected):
    gh = source(statuses=[dict(id=1, context=CONTEXT, state=state, updated_at=(T0 - 12 * MIN).isoformat())])
    assert gh.required_ci_state(RC, HEAD)["state"] == expected
    assert all("actions/workflows/tests.yml" not in path for path, _ in gh.calls)


@pytest.mark.parametrize(
    "state,verdict,dispatch",
    [("success", "missing", True), ("failure", "blocked_ci", False), ("pending", "waiting_ci", False)],
)
def test_rr_first_lane_authorizes_fallback_only_after_status_success(monkeypatch, state, verdict, dispatch):
    from tests.test_roadrunner_after_guards import GuardGitHub, evaluate

    gh = source(statuses=[dict(id=1, context=CONTEXT, state=state, updated_at=(T0 - 12 * MIN).isoformat())])
    monkeypatch.setattr(GuardGitHub, "required_ci_state", lambda self, rc, sha: gh.required_ci_state(rc, HEAD))
    monkeypatch.setattr(GuardGitHub, "deploy_runs", lambda *a, **kw: [])
    row, _, dispatched, _, _ = evaluate(monkeypatch, [], rc=RC, down=True)
    assert row["last_check"]["verdict"] == verdict
    assert bool(dispatched) is dispatch


def test_workflow_after_entries_keep_legacy_skipped_run_existence():
    legacy = replace(RC, repo="Org/legacy", after=("tests.yml",))
    skipped = rules.Run(1, HEAD, "completed", "skipped", T0, event="workflow_run")
    head = rules.Head(legacy.repo, HEAD, T0 - 120 * MIN)
    assert rules.probe_missing_run([(legacy, head)], {legacy.repo: [skipped]}, T0, CFG).bad is False
    assert rules.deploy_run_exists(legacy, skipped)


def test_all_skipped_status_runs_need_no_jobs_or_health_lookup():
    gh = source(runs=[{**row(), "conclusion": "skipped"}])
    assert gh.deploy_runs(RC, head_sha=HEAD) == []
    assert not any(path.endswith("/jobs") for path, _ in gh.calls)


def test_status_probe_never_trusts_legacy_run_heads_cache():
    head = rules.Head(REPO, HEAD, T0 - 60 * MIN)
    trigger = source().trigger_runs(RC, HEAD)
    signal = rules.probe_missing_run(
        [(RC, head)], {REPO: []}, T0, CFG, trigger_runs={REPO: trigger}, run_heads=frozenset({HEAD})
    )
    assert signal.bad is True


def test_deploy_buried_beyond_fifty_skipped_wrappers_still_qualifies():
    gh = source()
    pages = []

    def req(method, path, **kw):
        params = kw["params"]
        if path.endswith("/jobs"):
            assert "/runs/1/jobs" in path
            return {"jobs": [job("gate"), job("deploy / deploy"), job("deploy / verify")]}
        if path.endswith("/runs"):
            if "status" in params:
                return {"workflow_runs": []}
            assert params["head_sha"] == HEAD
            pages.append(params["page"])
            wrappers = [{**row(i), "conclusion": "skipped"} for i in range(2, 52)]
            return {"workflow_runs": wrappers if params["page"] == 1 else [row()]}
        raise AssertionError(path)

    gh._req = req
    runs = gh.deploy_runs(RC, head_sha=HEAD)
    assert pages == [1, 2]
    assert len(runs) == 1 and runs[0].deployment == "deployed"
    head = rules.Head(REPO, HEAD, T0 - 120 * MIN)
    assert rules.probe_missing_run([(RC, head)], {REPO: runs}, T0, CFG).bad is False


def test_guard_cancels_jobless_raw_status_run_without_counting_it_as_deployment():
    from types import SimpleNamespace

    from app.watcher.tick import _guard

    gh = source()
    rows = [
        {**row(i), "status": status, "conclusion": None, "event": event, "run_attempt": attempt}
        for i, status, event, attempt in [
            (1, "queued", "status", 1),
            (2, "queued", "workflow_dispatch", 1),
            (3, "queued", "status", 2),
            (4, "in_progress", "status", 1),
        ]
    ]

    def req(method, path, **kw):
        if path.endswith("/jobs"):
            return {"jobs": []}  # GitHub has not created jobs yet
        if path.endswith("/runs"):
            state = kw["params"].get("status")
            return {"workflow_runs": [r for r in rows if state is None or r["status"] == state]}
        raise AssertionError(path)

    gh._req = req
    qualified = gh.deploy_runs(RC, head_sha=HEAD)
    assert qualified == []
    cancelled, events = [], []
    gh.cancel = lambda rc, run_id: cancelled.append(run_id)
    gh.failsafe_state = lambda rc, sha: "pending"
    store = SimpleNamespace(
        failsafe_shas=lambda *a: [], record_failsafe=lambda *a: None, event=lambda *a, **kw: events.append(a)
    )
    result = SimpleNamespace(actions=[])
    _guard(None, store, gh, RC, rules.Head(REPO, HEAD, T0), qualified, T0, result)
    assert cancelled == [1]
    assert events[0][0] == "guard_cancelled"


@pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")
@pytest.mark.parametrize("verified", [False, True])
def test_unreadable_skip_preserves_job_evidence_and_jobless_guard_owners(dsn, monkeypatch, verified):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(503, request=httpx.Request("GET", a[0])))
    src = source()
    underlying = src._req
    rows = [row(2), {**row(3), "status": "queued", "conclusion": None}]
    if verified:
        rows.append(row(1))

    def req(method, path, **kw):
        if path.endswith("/runs"):
            state = kw["params"].get("status")
            return {"workflow_runs": [r for r in rows if state is None or r["status"] == state]}
        if path.endswith("/jobs"):
            if "/runs/1/" in path:
                return {"jobs": [job("gate"), job("deploy / deploy"), job("deploy / verify")]}
            if "/runs/2/" in path:
                return {"jobs": [job("gate"), job("deploy", "skipped")]}
            return {"jobs": []}
        return underlying(method, path, **kw)

    src._req = req
    qualified = src.deploy_runs(RC, head_sha=HEAD)
    assert [r.deployment for r in qualified] == (["deployed"] if verified else ["unknown"])
    assert (probe(src).bad is False) if verified else (probe(src).bad is None)
    gh, wp = StatusGH(src), FakeWP()
    gh.status[HEAD] = "pending"  # failsafe already owns the queued run's SHA
    store = Store(dsn)
    store.migrate()
    store.first_seen(REPO, HEAD, T0 - 120 * MIN)
    store.set_mode("force_on", "test", "guard regression", T0 - MIN)
    s = settings(dsn, watch_repos=f"{REPO}=deploy-app.yml;after=status:{CONTEXT}", watch_gh_workers=4)
    result = run_tick(s, now=T0, store=store, gh=gh, wp=wp, status_fetcher=healthy)
    assert result.ran and not result.errors
    assert gh.cancelled == [3] and not wp.created

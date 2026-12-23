"""Standalone-primary fallback adapter: fake-only, serial, no database/network writes.

Lifecycle cases exercise the REAL watched lane state machine with the narrow adapter;
its lead-owned optional hooks must be installed before these tests are green.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.watcher import lanes, primary
from app.watcher import primary_lanes as pl
from app.watcher.rules import Head, Run
from app.watcher.sources import GitHubError, MainHead
from app.watcher.store import Store
from app.watcher.tick import run_tick
from tests.test_watcher_tick import BASE, healthy
from tests.test_watcher_tick import dsn as dsn  # noqa: F401, native fixture; no Docker

T0 = datetime(2026, 10, 9, 22, tzinfo=UTC)
MIN = timedelta(minutes=1)
REPO = "acme-org/ops-console"
WF = pl.EMERGENCY
SHA = "a" * 40
# Synthetic reviewed target used ONLY in fakes. Production validates the full
# audited GitHub content blob (184b926...), not a URL or substring heuristic.
TARGET = """name: Synthetic reviewed reusable
on:
  workflow_call:
concurrency:
  group: reusable-deploy-app/${{ github.repository }}/${{ github.ref }}
  cancel-in-progress: false
jobs:
  deploy:
    steps:
      - uses: actions/checkout@v4
      - run: echo 'head_sha=${{ github.sha }}; latest-default-branch redeploy'
  verify:
    needs: deploy
    steps:
      - run: echo 'poll caller SHA deployment tracker; failure exits nonzero'
"""
DEPLOY = """when:
  - event: [push, manual]
    branch: main
depends_on: [ci]
steps:
  - name: deploy
    commands:
      - ci-dagger v0.6.2 failsafe --repo="$$CI_REPO" --sha="$$CI_COMMIT_SHA"
        --deploy-workflows=deploy-app.yml,first-deploy.yml provisioning --first-deploy=auto
"""


class FakeSource:
    def __init__(self):
        self.metadata = {"default_branch": "main", "archived": False, "is_template": False}
        self.files = {
            ".woodpecker/deploy.yaml": DEPLOY,
            f".github/workflows/{WF}": pl.CALLER,
        }
        self.target = TARGET
        self.calls = []

    def req(self, method, path):
        assert method == "GET"
        self.calls.append((method, path))
        return self.metadata

    def file(self, repo, path, ref):
        self.calls.append((repo, path, ref))
        if repo == pl.REUSABLE_REPO:
            assert path == pl.REUSABLE_PATH and ref == "main"
            return self.target
        return self.files.get(path)


class FakeStore:
    def __init__(self, repo=REPO, mode="primary"):
        self.registry = {
            repo: {
                "repo": repo,
                "mode": mode,
                "branch": "main",
                "wp_repo_id": 17,
                "deploy_workflows": "deploy-app.yml,first-deploy.yml",
                "last_check": {},
            }
        }
        self.rows = {}
        self.workflow_ledger = {}
        self.event_rows = []
        self.first = {}
        self.settled = {}
        self.claims = set()

    def roadrunner_repo(self, repo):
        return next((r for n, r in self.registry.items() if n.lower() == repo.lower()), None)

    def roadrunner_repos(self, mode=None):
        return [r for r in self.registry.values() if mode is None or r["mode"] == mode]

    def roadrunner_check(self, repo, check):
        self.registry[repo]["last_check"] = check

    def lanes(self):
        return list(self.rows.values())

    def lane(self, repo):
        return self.rows.get(repo)

    def lane_set_mode(self, repo, mode, actor, reason, now):
        self.rows[repo] = {
            "repo": repo,
            "mode": mode,
            "updated_by": actor,
            "reason": reason,
            "armed_at": now,
            "fallback_since": None,
            "fallback_sha": None,
            "fallback_reason": None,
            "drill_until": None,
            "held": False,
            "last_check": {},
        }

    def lane_update(self, repo, **fields):
        self.rows[repo].update(fields)

    def ledger_repo(self, repo):
        return [r for (name, _), r in self.workflow_ledger.items() if name == repo]

    def ledger(self, phase=None):
        return [r for r in self.workflow_ledger.values() if phase is None or r["phase"] == phase]

    def ledger_pin(self, repo, workflow, baseline_state, state, now):
        self.workflow_ledger[repo, workflow] = {
            "repo": repo,
            "workflow": workflow,
            "phase": "pinned",
            "baseline_state": baseline_state,
            "state": state,
            "state_at": now,
        }

    def ledger_update(self, repo, workflow, **fields):
        self.workflow_ledger[repo, workflow].update(fields)

    def first_seen(self, repo, sha, now):
        return self.first.setdefault((repo, sha), now)

    def settled_heads(self, pairs):
        return {repo: self.settled[repo, sha] for repo, sha in pairs if (repo, sha) in self.settled}

    def settle_head(self, repo, sha, by, now):
        self.settled[repo, sha] = by

    def event(self, kind, message, *, at, repo=None, sha=None, data=None, **kw):
        self.event_rows.append(
            {"kind": kind, "message": message, "at": at, "repo": repo, "sha": sha, "data": data or {}}
        )

    def events(self, since=None, limit=200, kinds=None):
        return [
            r
            for r in reversed(self.event_rows)
            if (since is None or r["at"] >= since) and (kinds is None or r["kind"] in kinds)
        ][:limit]

    def count_events(self, kind, repo, sha):
        return sum(r["kind"] == kind and r["repo"] == repo and r["sha"] == sha for r in self.event_rows)

    def count_events_since(self, kind, repo, since):
        return sum(r["kind"] == kind and r["repo"] == repo and r["at"] >= since for r in self.event_rows)

    def claim_lane_dispatch(self, repo, sha, workflow, at):
        if (repo, sha) in self.claims:
            return False
        self.claims.add((repo, sha))
        return True

    def release_lane_dispatch(self, repo, sha):
        self.claims.remove((repo, sha))


class FakeGH:
    def __init__(self):
        self.head = MainHead(sha=SHA, message="feat: x", files=("app.py",))
        self.state = ""
        self.wf_state = "active"
        self.runs = []
        self.sent = []
        self.now = T0
        self.before_send = None
        self.reject = False
        self.ambiguous = False
        self.no_visible_run = False
        self.ownership = pl.Authorization("allowed", "confirmed infrastructure failure; no live deployment")

    def main_shas(self, configs):
        return {rc.repo: self.head.sha for rc in configs}

    def main_head(self, rc):
        return self.head

    def failsafe_state(self, rc, sha):
        return self.state

    def deploy_runs(self, rc):
        return self.runs

    def workflow_state(self, rc, wf):
        assert wf == WF
        return self.wf_state

    def dispatch(self, rc, wf, ref):
        assert wf == WF and ref == "main" and len(ref) != 40
        if self.reject:
            return False
        if self.before_send:
            self.before_send()
        self.sent.append((rc.repo, wf, ref))
        if not self.no_visible_run:
            self.runs.append(gha_run(len(self.sent), self.head.sha, self.now, status="queued", conclusion=None))
        if self.ambiguous:
            raise GitHubError("sanitized ambiguous transport outcome")
        return True

    def set_workflow(self, *args, **kw):
        raise AssertionError("primary must NEVER enable/disable a manual emergency workflow")

    def rerun(self, *args, **kw):
        raise AssertionError("primary fallback must NEVER rerun older source")


def gha_run(i, sha, at, status="completed", conclusion="success", workflow=WF):
    return Run(
        id=i,
        head_sha=sha,
        status=status,
        conclusion=conclusion,
        created_at=at,
        event="workflow_dispatch",
        workflow_path=f".github/workflows/{workflow}",
        head_branch="main",
    )


def authorizer(c, rc, head, fs):
    assert rc.repo in pl.PRIMARY_REPOS and head.sha == c.gh.head.sha
    return c.gh.ownership


def serial(fn, names, workers):
    assert workers <= 4
    out = []
    for name in names:
        try:
            out.append((name, fn(name)))
        except Exception as e:
            out.append((name, e))
    return out


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setattr(pl, "REVIEWED_TARGET_BLOBS", frozenset({pl._blob(TARGET)}))
    settings = Settings(environment="development", app_env="local", watch_actuate=True, watch_gh_workers=1)
    return SimpleNamespace(
        settings=settings, store=FakeStore(), source=FakeSource(), gh=FakeGH(), errors=[], actions=[]
    )


def enroll(e, repo=REPO):
    return pl.enroll(
        e.store,
        e.source,
        repo,
        "reviewer@example.com",
        "approved automatic fallback",
        T0,
        confirm=True,
        authorize=authorizer,
    )


def tick(e, at=T0, *, down=False, authorize=authorizer):
    e.gh.now = at
    pl.run_pass(
        e.settings,
        e.store,
        e.gh,
        at,
        lanes.Health(down, "real shared health", not down),
        e.errors,
        e.actions,
        lambda kind, message, now, **kw: e.store.event(kind, message, at=now, **kw),
        serial,
        source=e.source,
        authorize=authorize,
    )


def test_exactly_reviewed_registry_primary_apps_eligible(env):
    for repo in sorted(pl.PRIMARY_REPOS):
        env.store = FakeStore(repo)
        rc = enroll(env, repo)
        assert rc.repo == repo and rc.paths_ignore == () and rc.deploy_branch == "main"
        assert env.store.registry[repo]["mode"] == "primary"
    assert pl.PRIMARY_REPOS == {"acme-org/ops-console", "acme-org/vendor-compare"}  # conftest


@pytest.mark.parametrize("mode", ["ci", "failsafe", ""])
def test_nonprimary_registry_modes_denied(env, mode):
    env.store.registry[REPO]["mode"] = mode
    with pytest.raises(pl.EnrollmentError, match="registry-primary"):
        enroll(env)
    assert env.store.rows == {}


def test_watch_only_unregistered_template_and_unreviewed_primary_denied(env):
    env.store.registry.clear()
    with pytest.raises(pl.EnrollmentError, match="registry-primary"):
        enroll(env)
    env.store = FakeStore("acme-org/app-template")
    with pytest.raises(pl.EnrollmentError, match="reviewed standalone"):
        enroll(env, "acme-org/app-template")
    env.store = FakeStore()
    env.source.metadata["is_template"] = True
    with pytest.raises(pl.EnrollmentError, match="templates"):
        enroll(env)
    env.source.metadata["is_template"] = False
    with pytest.raises(pl.EnrollmentError, match="watched repo"):
        pl.validate(env.store, env.source, REPO, watched=[REPO.lower()])
    assert env.store.rows == {}


@pytest.mark.parametrize("branch", [None, "master", "release"])
def test_actual_default_branch_must_match_reviewed_registry_branch(env, branch):
    env.source.metadata["default_branch"] = branch
    with pytest.raises(pl.EnrollmentError, match="actual default branch"):
        enroll(env)
    assert env.store.rows == {}


@pytest.mark.parametrize(
    "caller",
    [
        None,
        "on: [push]\n",
        pl.CALLER.replace("workflow_dispatch:", "workflow_dispatch:\n    inputs:\n      target_sha:"),
        pl.CALLER.replace("@main", "@unreviewed"),
    ],
)
def test_manual_emergency_presence_trigger_and_target_semantics_validated(env, caller):
    env.source.files[f".github/workflows/{WF}"] = caller
    with pytest.raises(pl.EnrollmentError, match="manual-only"):
        enroll(env)
    assert env.store.rows == {}


def test_unreviewed_called_target_and_switch_gated_primary_denied(env):
    env.source.target += "\n# unreviewed target source\n"
    with pytest.raises(pl.EnrollmentError, match="target/verify"):
        enroll(env)
    env.source.target = TARGET
    env.source.files[".woodpecker/deploy.yaml"] += "\nCI_FAILSAFE_DEPLOY: {from_secret: ci_failsafe_deploy}\n"
    with pytest.raises(pl.EnrollmentError, match="ungated"):
        enroll(env)


def test_explicit_confirmation_and_production_authorizer_required(env):
    for confirm, auth in [(False, authorizer), (True, None)]:
        with pytest.raises(pl.EnrollmentError):
            pl.enroll(env.store, env.source, REPO, "person", "approved", T0, confirm=confirm, authorize=auth)
    assert env.store.rows == {}


def test_infrastructure_failure_dispatches_first_head_once_and_second_push_during_fallback(env):
    enroll(env)
    env.gh.state = "failure"
    tick(env)
    assert not env.errors, env.errors
    assert len(env.gh.sent) == 1 and env.store.lane(REPO)["fallback_sha"] == SHA
    assert env.store.registry[REPO]["mode"] == "primary"
    assert env.source.files[".woodpecker/deploy.yaml"] == DEPLOY  # no secret switch-gating
    assert env.gh.wf_state == "active"
    assert env.store.ledger_repo(REPO)[0]["state"] == "active"
    tick(env, T0 + MIN)
    assert len(env.gh.sent) == 1
    # Completing the first deploy does NOT install a push trigger on manual GHA.
    env.gh.runs[0] = replace(env.gh.runs[0], status="completed", conclusion="success")
    env.gh.head = replace(env.gh.head, sha="b" * 40)
    env.gh.state = ""
    tick(env, T0 + 2 * MIN)
    assert len(env.gh.sent) == 2, "new undeployed HEAD is dispatched immediately during manual-only fallback"
    tick(env, T0 + 3 * MIN)
    assert len(env.gh.sent) == 2
    observed = env.store.events(kinds=["lane_gha_dispatch_observed"])
    assert {(e["data"]["run"], e["data"]["run_sha"]) for e in observed} == {(1, SHA), (2, "b" * 40)}


def test_resume_reuses_shared_hysteresis_without_changing_emergency_baseline(env):
    enroll(env)
    env.gh.state = "failure"
    tick(env)
    tick(env, T0 + 30 * MIN)
    assert env.store.lane(REPO)["fallback_since"] == T0, "active GHA run prevents resume"
    env.gh.runs[0] = replace(env.gh.runs[0], status="completed", conclusion="success")
    tick(env, T0 + 31 * MIN)
    assert env.store.lane(REPO)["fallback_since"] is None
    assert env.store.registry[REPO]["last_check"]["lane"] == "roadrunner"
    assert env.gh.wf_state == env.store.ledger_repo(REPO)[0]["baseline_state"] == "active"
    assert env.store.events(kinds=["roadrunner_resumed"])


@pytest.mark.parametrize("baseline", ["disabled_manually", "disabled_inactivity", "not_found"])
def test_nonactive_baseline_never_enabled_or_automatically_dispatched(env, baseline):
    enroll(env)
    env.gh.wf_state = baseline
    env.gh.state = "failure"
    tick(env)
    assert env.gh.sent == [] and env.gh.wf_state == baseline
    env.gh.wf_state = "active"  # a later person enables it; original baseline still wins
    tick(env, T0 + MIN)
    assert env.gh.sent == [] and env.store.ledger_repo(REPO)[0]["baseline_state"] == baseline


def test_human_disable_after_active_baseline_is_respected(env):
    enroll(env)
    tick(env)
    env.gh.wf_state = "disabled_manually"
    env.gh.state = "failure"
    tick(env, T0 + MIN)
    assert env.gh.sent == [] and env.gh.wf_state == "disabled_manually"


@pytest.mark.parametrize(
    "authorization",
    [
        pl.Authorization("blocked", "release tests failed"),
        pl.Authorization("waiting", "RR deployment is live"),
        None,
        "unknown",
    ],
)
def test_failed_ci_live_ownership_and_unknown_authorization_never_fall_back(env, authorization):
    enroll(env)
    env.gh.state = "failure"
    callback = (lambda *a: authorization) if authorization is not None else None
    tick(env, down=True, authorize=callback)
    assert env.gh.sent == [] and env.store.lane(REPO)["fallback_since"] is None
    assert env.store.lane(REPO)["last_check"]["verdict"] in {"waiting_ci", "blocked_ci"}


def test_existing_gha_run_on_any_head_prevents_double_start(env):
    enroll(env)
    env.gh.state = "failure"
    env.gh.runs = [gha_run(18, "z" * 40, T0 - MIN, status="in_progress", conclusion=None)]
    tick(env, down=True)
    assert env.gh.sent == []


def test_stale_run_no_dispatch_support_never_reruns_older_sha(env):
    enroll(env)
    env.gh.state = "failure"
    env.gh.runs = [gha_run(18, "z" * 40, T0 - MIN)]
    env.gh.reject = True
    tick(env)
    assert env.gh.sent == [] and (REPO, SHA) not in env.store.claims
    assert env.store.count_events("lane_gha_dispatched", REPO, SHA) == 0
    assert env.store.events(kinds=["primary_gha_dispatch_rejected"])
    assert env.errors and "rejected" in env.errors[0]


def test_branch_advance_during_dispatch_records_actual_run_sha_not_requested_immutable_sha(env):
    enroll(env)
    env.gh.state = "failure"
    env.gh.before_send = lambda: setattr(env.gh, "head", replace(env.gh.head, sha="b" * 40))
    tick(env)
    event = env.store.events(kinds=["lane_gha_dispatch_observed"])[0]
    assert event["sha"] == SHA and event["data"]["run_sha"] == "b" * 40
    assert event["data"]["superseded"] is True and env.gh.sent[0][2] == "main"


def test_ambiguous_dispatch_retains_claim_and_later_reconciles_actual_run(env):
    enroll(env)
    env.gh.state = "failure"
    env.gh.ambiguous = True
    tick(env)
    assert len(env.gh.sent) == 1 and (REPO, SHA) in env.store.claims
    assert env.store.count_events("lane_gha_dispatched", REPO, SHA) == 0
    env.gh.ambiguous = False
    tick(env, T0 + MIN)
    assert len(env.gh.sent) == 1
    assert env.store.events(kinds=["lane_gha_dispatch_observed"])[0]["data"]["run"] == 1


def test_deferred_observation_filters_other_workflow_and_branch(env):
    enroll(env)
    env.gh.state = "failure"
    env.gh.no_visible_run = True
    tick(env)
    env.gh.runs = [
        gha_run(90, SHA, T0, workflow="first-deploy.yml"),
        replace(gha_run(91, SHA, T0), head_branch="unreviewed"),
    ]
    tick(env, T0 + MIN)
    assert env.store.events(kinds=["lane_gha_dispatch_observed"]) == []
    env.gh.runs.append(gha_run(92, SHA, T0))
    tick(env, T0 + 2 * MIN)
    assert env.store.events(kinds=["lane_gha_dispatch_observed"])[0]["data"]["run"] == 92


def test_unenrolled_primary_stays_alert_only_and_is_never_managed(env):
    assert pl.enrolled(env.store) == set()
    tick(env)
    assert not env.gh.sent and not env.store.workflow_ledger
    # The untouched alert-only checker still owns the unenrolled primary.
    env.gh.state = "failure"
    for i in range(2):
        primary.check_primary(
            env.settings,
            env.store,
            env.gh,
            T0 + i * MIN,
            env.errors,
            lambda kind, message, now, **kw: env.store.event(kind, message, at=now, **kw),
        )
    assert env.store.count_events("roadrunner_deploy_failed", REPO, SHA) == 1
    assert env.gh.sent == [] and env.store.rows == {}


def test_unenrollment_closes_baseline_without_toggling_emergency(env):
    enroll(env)
    tick(env)
    env.store.rows[REPO]["mode"] = lanes.GHA_FIRST
    tick(env, T0 + MIN)
    assert pl.enrolled(env.store) == set()
    assert env.store.ledger_repo(REPO)[0]["phase"] == "done"
    assert env.gh.wf_state == "active" and env.store.registry[REPO]["mode"] == "primary"


def test_observe_only_never_pins_dispatches_or_writes_lane_state(env):
    enroll(env)
    env.settings.watch_actuate = False
    tick(env, down=True)
    assert env.store.workflow_ledger == {} and env.gh.sent == []
    assert env.store.lane(REPO)["fallback_since"] is None


def test_rechecks_authorization_immediately_before_send(env):
    enroll(env)
    env.gh.state = "failure"
    calls = []

    def gate(c, rc, head, fs):
        calls.append(head.sha)
        return pl.Authorization("allowed" if len(calls) == 1 else "waiting", "RR may own deployment now")

    tick(env, authorize=gate)
    assert len(calls) == 2 and env.gh.sent == []


def test_docs_only_head_is_not_silently_skipped(env):
    enroll(env)
    env.gh.head = replace(env.gh.head, files=("README.md",))
    env.gh.state = "failure"
    tick(env)
    assert len(env.gh.sent) == 1


def test_pre_send_branch_advance_does_not_claim_old_head(env):
    rc = enroll(env)
    c = SimpleNamespace(store=env.store, gh=env.gh, now=T0, actions=[])
    head = Head(repo=REPO, sha=SHA, first_seen_at=T0)
    env.gh.head = replace(env.gh.head, sha="b" * 40)
    pl.PrimaryAdapter(authorizer).dispatch(c, rc, {WF: {"baseline_state": "active"}}, head, [])
    assert env.store.claims == set() and env.gh.sent == []
    assert env.store.events(kinds=["lane_gha_superseded"])


def test_already_deployed_head_is_not_dispatched_even_when_fleet_is_down(env):
    enroll(env)
    env.gh.state = "success"
    tick(env, down=True)
    assert env.gh.sent == []
    assert env.store.lane(REPO)["last_check"]["verdict"] == "deployed"


def test_success_readback_immediately_before_send_prevents_second_deploy(env):
    rc = enroll(env)
    c = SimpleNamespace(store=env.store, gh=env.gh, now=T0, actions=[])
    head = Head(repo=REPO, sha=SHA, first_seen_at=T0)
    env.gh.state = "success"
    pl.PrimaryAdapter(authorizer).dispatch(c, rc, {WF: {"baseline_state": "active"}}, head, [])
    assert env.store.claims == set() and env.gh.sent == []


def test_shared_repeated_fallback_hold_policy_is_preserved(env):
    enroll(env)
    env.gh.state = "failure"
    tick(env)
    for _ in range(env.settings.roadrunner_first_hold_after - 1):
        env.store.event("roadrunner_fallback", "earlier infrastructure fallback", repo=REPO, at=T0)
    env.gh.runs[0] = replace(env.gh.runs[0], status="completed", conclusion="success")
    tick(env, T0 + 31 * MIN)
    assert env.store.lane(REPO)["held"] is True
    assert env.store.lane(REPO)["fallback_since"] == T0
    assert env.store.events(kinds=["roadrunner_fallback_held"])
    assert env.gh.wf_state == "active"


def test_authorization_read_failure_waits_without_assuming_infrastructure(env):
    enroll(env)
    env.gh.state = "failure"

    def cannot_read(*args):
        raise GitHubError("test unavailable evidence")

    tick(env, down=True, authorize=cannot_read)
    assert env.store.lane(REPO)["fallback_since"] is None and env.gh.sent == []
    assert env.store.lane(REPO)["last_check"]["verdict"] == "waiting_ci"


def test_enrolled_primary_exclusion_prevents_duplicate_alert_only_checker(env):
    enroll(env)
    env.gh.state = "failure"
    primary.check_primary(
        env.settings,
        env.store,
        env.gh,
        T0,
        env.errors,
        lambda kind, message, now, **kw: env.store.event(kind, message, at=now, **kw),
        exclude=pl.enrolled(env.store),
    )
    assert env.store.events() == []


def test_changed_emergency_contract_during_fallback_fails_closed(env):
    enroll(env)
    env.gh.state = "failure"
    tick(env)
    env.gh.runs[0] = replace(env.gh.runs[0], status="completed", conclusion="success")
    env.gh.head = replace(env.gh.head, sha="b" * 40)
    env.source.files[f".github/workflows/{WF}"] = pl.CALLER.replace("workflow_dispatch:", "push:")
    tick(env, T0 + MIN)
    assert len(env.gh.sent) == 1 and env.errors and "manual-only" in env.errors[0]


def test_reconciliation_excludes_runs_that_preexisted_request(env):
    rc = enroll(env)
    old = gha_run(19, "z" * 40, T0 - timedelta(seconds=5))
    event = {"data": {"workflow": WF, "existing_run_ids": [old.id]}}
    assert not pl.PrimaryAdapter.matches_run(rc, event, old)
    assert pl.PrimaryAdapter.matches_run(rc, event, replace(old, id=20, head_sha=SHA))


@pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL is not set")
def test_real_tick_primary_enrollment_never_writes_switch_or_duplicates_alerts(env, dsn, monkeypatch):  # noqa: F811
    """Native disposable fixture DB; all network/deployment sources remain fakes."""
    from app import roadrunner

    store = Store(dsn)
    store.migrate()
    store.roadrunner_upsert({**env.store.registry[REPO], "forge_id": 27, "hook_id": 37}, "reviewer@example.com", T0)
    env.store = store
    enroll(env)
    env.settings = Settings(
        environment="development",
        app_env="local",
        watch_actuate=True,
        watch_gh_workers=1,
        database_url=dsn,
        watch_repos="",
        github_bot_token="test-only-no-real-credential",
    )
    monkeypatch.setattr(roadrunner, "BotGitHub", lambda *a, **kw: env.source)
    monkeypatch.setattr(roadrunner, "auto_onboard", lambda *a, **kw: [])
    monkeypatch.setattr(env.source, "close", lambda: None, raising=False)

    class WP:
        def agents(self):
            return [{"id": 1, "last_contact": 4_000_000_000, "capacity": 1}]

        def busy_agents(self):
            return set()

        def set_secret(self, *args):
            raise AssertionError("ungated primary must never flip ci_failsafe_deploy")

    wp = WP()
    env.gh.state = "failure"
    result = run_tick(
        env.settings,
        store=store,
        gh=env.gh,
        wp=wp,
        now=T0,
        status_fetcher=healthy,
        primary_authorize=authorizer,
    )
    assert result.errors == [] and result.effective is False and result.bad is False
    assert len(env.gh.sent) == 1 and store.load().applied == {}
    kinds = {e["kind"] for e in store.events()}
    assert "roadrunner_fallback" in kinds and "roadrunner_deploy_failed" not in kinds
    assert store.roadrunner_repo(REPO)["mode"] == "primary" and env.gh.wf_state == "active"
    # Removing opt-in restores alert-only behavior and closes manual baseline bookkeeping.
    store.lane_set_mode(REPO, lanes.GHA_FIRST, "reviewer@example.com", "end automatic fallback", T0 + MIN)
    result = run_tick(env.settings, store=store, gh=env.gh, wp=wp, now=T0 + MIN, status_fetcher=healthy)
    assert result.errors == [] and len(env.gh.sent) == 1 and store.load().applied == {}
    assert store.ledger_repo(REPO)[0]["phase"] == "done"
    assert store.count_events("roadrunner_deploy_failed", REPO, SHA) == 1


@pytest.mark.parametrize("jobs, sent", [(0, 1), (1, 0)], ids=["ghost", "queued-with-a-job"])
def test_ghost_run_of_another_head_does_not_prevent_the_start(env, jobs, sent):
    enroll(env)
    env.gh.state = "failure"
    env.gh.runs = [gha_run(18, "z" * 40, T0 - 20 * MIN, status="queued", conclusion=None)]
    env.gh.job_count = lambda rc, run_id: jobs
    tick(env, down=True)
    assert len(env.gh.sent) == sent

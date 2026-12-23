"""Roadrunner-first after= deployment guards, isolated from Postgres and runtime lanes.

The global outage probe's OR/missing-run policy is deliberately not changed. These
workflow_run apps require every configured CI gate on the exact deploy-branch SHA.
Eligibility stays blocked until the ship lead verifies their Roadrunner-side guards.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.config import Settings
from app.watcher import lanes
from app.watcher.rules import RepoConfig, Run
from app.watcher.sources import GitHubApp, GitHubError, MainHead

NOW = datetime(2026, 10, 9, 18, tzinfo=UTC)
MIN = timedelta(minutes=1)
SHA = "a" * 40
NEW_SHA = "b" * 40
WF = "deploy-app.yml"
REPO = "acme-org/after-app"
RC = RepoConfig(repo=REPO, deploy_workflows=(WF,), after=("tests.yml",))


def prerequisite(
    workflow="tests.yml",
    *,
    run_id=1,
    sha=SHA,
    branch="main",
    status="completed",
    conclusion="success",
    completed_minutes=15,
    created_minutes=120,
    event="push",
):
    return Run(
        id=run_id,
        head_sha=sha,
        status=status,
        conclusion=conclusion,
        created_at=NOW - created_minutes * MIN,
        updated_at=None if completed_minutes is None else NOW - completed_minutes * MIN,
        workflow_path=f".github/workflows/{workflow}",
        event=event,
        head_branch=branch,
    )


class MemoryStore:
    def __init__(self, row, pinned):
        self.row = row
        self.pinned = pinned
        self.events = []
        self.settled = []

    def first_seen(self, repo, sha, now):
        return NOW - 120 * MIN

    def lane_update(self, repo, **fields):
        self.row.update(fields)

    def ledger_update(self, repo, wf, **fields):
        self.pinned[wf].update(fields)

    def settle_head(self, repo, sha, settled_by, now):
        self.settled.append((repo, sha, settled_by))

    def event(self, kind, message, **fields):
        self.events.append((kind, message, fields))

    def count_events(self, kind, repo, sha):
        return 0

    def count_events_since(self, kind, repo, since):
        return 0


class GuardGitHub(GitHubApp):
    def __init__(self, trigger, failsafe="", moved=False):
        self.trigger = trigger
        self.failsafe = failsafe
        self.moved = moved
        self.reads = []
        self.head_reads = 0
        self.workflow_changes = []

    def main_head(self, rc):
        self.head_reads += 1
        self.reads.append(("head", rc.deploy_branch))
        sha = NEW_SHA if self.moved and self.head_reads > 1 else SHA
        return MainHead(sha=sha, message="feat: guarded app", files=("src/app.py",))

    def failsafe_state(self, rc, sha):
        self.reads.append(("failsafe", sha))
        return self.failsafe

    def deploy_runs(self, rc):
        return []

    def _req(self, method, path, **kwargs):
        # Use the real lead-owned required_ci_state implementation; only its I/O
        # is faked. Raw API rows deliberately retain wrong SHA/branch/event cases.
        params = kwargs["params"]
        self.reads.append(("ci", params["head_sha"], params["branch"]))
        assert params["event"] == "push"
        if isinstance(self.trigger, Exception):
            raise self.trigger
        workflow = path.split("/")[-2]
        return {
            "workflow_runs": [
                {
                    "id": r.id,
                    "head_sha": r.head_sha,
                    "head_branch": r.head_branch,
                    "status": r.status,
                    "conclusion": r.conclusion,
                    "created_at": r.created_at.isoformat(),
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                    "event": r.event,
                    "path": r.workflow_path,
                    "run_attempt": r.run_attempt,
                }
                for r in self.trigger
                if r.workflow_path.rsplit("/", 1)[-1] == workflow
            ]
        }

    def set_workflow(self, rc, wf, enabled):
        self.workflow_changes.append(enabled)


def evaluate(monkeypatch, trigger, *, rc=RC, down=False, fallback=False, failsafe="", moved=False):
    row = {
        "fallback_since": NOW - MIN if fallback else None,
        "fallback_sha": SHA if fallback else None,
        "drill_until": None,
        "held": False,
        "armed_at": NOW - 180 * MIN,
    }
    pinned = {WF: {"baseline_state": "active", "state": "disabled_manually", "state_at": NOW}}
    store = MemoryStore(row, pinned)
    gh = GuardGitHub(trigger, failsafe, moved)
    dispatched = []
    monkeypatch.setattr(lanes, "_pin", lambda *args: pinned)
    # Exercise only this worker's _repo guard, not the concurrently edited
    # _dispatch transport. Record the exact SHA whose deployment it authorizes.
    monkeypatch.setattr(
        lanes, "_dispatch", lambda c, rc, pinned, head, runs, ghost_at=None: dispatched.append(head.sha)
    )
    # One _repo call enables and decides: report "nothing enabled this tick" so the
    # ENABLE_SETTLE deferral (covered in test_watcher_lanes) does not hide the decision.
    apply = lanes._apply
    monkeypatch.setattr(lanes, "_apply", lambda *a, **kw: apply(*a, **kw) and set())
    monkeypatch.setattr(lanes, "ENABLE_SETTLE", timedelta(0))
    c = lanes._Ctx(
        settings=Settings(_env_file=None, watch_gh_workers=4),
        store=store,
        gh=gh,
        now=NOW,
        health=lanes.Health(down=down, detail="test health", healthy_now=not down),
        shas={REPO: SHA},
        settled={},
        emit=lambda *args, **kwargs: None,
        errors=[],
    )
    # _repo mutates storage, not its input snapshot (as a real DB read would).
    lanes._repo(c, dict(row), rc, list(pinned.values()))
    return row, gh, dispatched, c, store


def test_after_eligibility_remains_blocked_until_pipeline_guards_are_verified():
    assert "workflow_run" in lanes.eligibility(RC)
    assert "workflow_run" in lanes.eligibility(replace(RC, after=("tests.yml", "quality.yml", "security-scan.yml")))
    assert lanes.eligibility(replace(RC, after=())) is None
    assert "WATCH_REPOS" in lanes.eligibility(None)
    assert "Roadrunner-primary" in lanes.eligibility(RC, primary=True)


def test_success_authorizes_only_the_exact_sha_after_completion_grace(monkeypatch):
    row, gh, dispatched, _, _ = evaluate(monkeypatch, [prerequisite()])
    assert row["last_check"]["verdict"] == "missing"
    assert row["fallback_sha"] == SHA and dispatched == [SHA]
    assert ("ci", SHA, "main") in gh.reads
    assert gh.head_reads == 2 and gh.workflow_changes == [True]


@pytest.mark.parametrize("completed_minutes", [0, 4, 9])
@pytest.mark.parametrize("failsafe", ["", "pending"])
def test_deploy_grace_starts_at_required_success_not_old_commit_age(monkeypatch, completed_minutes, failsafe):
    row, _, dispatched, _, _ = evaluate(
        monkeypatch, [prerequisite(completed_minutes=completed_minutes)], failsafe=failsafe
    )
    assert row["last_check"]["verdict"] == ("deploying" if failsafe == "pending" else "waiting")
    assert row["fallback_since"] is None and dispatched == []


@pytest.mark.parametrize("status", ["pending", "queued", "in_progress", "waiting", "requested"])
@pytest.mark.parametrize("down,fallback", [(False, False), (True, False), (True, True)])
def test_active_prerequisite_is_waiting_not_failed_infrastructure(monkeypatch, status, down, fallback):
    row, gh, dispatched, _, store = evaluate(
        monkeypatch,
        [prerequisite(status=status, conclusion=None)],
        down=down,
        fallback=fallback,
        failsafe="failure",
    )
    assert row["last_check"]["verdict"] == "waiting_ci" and dispatched == []
    assert bool(row["fallback_since"]) is fallback
    assert not store.settled
    if not fallback:
        assert gh.workflow_changes == []
        assert not store.events


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped", "neutral", None])
@pytest.mark.parametrize("down,fallback", [(False, False), (True, False), (True, True)])
def test_unsuccessful_prerequisite_never_authorizes_fallback_deployment(monkeypatch, conclusion, down, fallback):
    row, _, dispatched, _, store = evaluate(
        monkeypatch, [prerequisite(conclusion=conclusion)], down=down, fallback=fallback
    )
    assert row["last_check"]["verdict"] == "blocked_ci" and dispatched == []
    assert bool(row["fallback_since"]) is fallback and not store.settled


@pytest.mark.parametrize("down,fallback", [(False, False), (True, False), (True, True)])
def test_missing_prerequisite_is_waiting_even_after_two_hours(monkeypatch, down, fallback):
    row, _, dispatched, _, _ = evaluate(monkeypatch, [], down=down, fallback=fallback)
    assert row["last_check"]["verdict"] == "waiting_ci" and dispatched == []
    assert bool(row["fallback_since"]) is fallback


@pytest.mark.parametrize(
    "evidence",
    [
        {"sha": NEW_SHA},
        {"branch": "feature"},
        {"branch": ""},
        {"event": "pull_request"},
        {"event": "workflow_dispatch"},
        {"completed_minutes": None},
        {"completed_minutes": -1},
    ],
)
def test_success_without_exact_sha_branch_push_and_completion_evidence_is_not_authorization(monkeypatch, evidence):
    row, _, dispatched, _, _ = evaluate(monkeypatch, [prerequisite(**evidence)], down=True)
    assert row["last_check"]["verdict"] == "waiting_ci"
    assert row["fallback_since"] is None and dispatched == []


def test_unreadable_required_ci_fails_closed(monkeypatch):
    row, _, dispatched, c, _ = evaluate(monkeypatch, GitHubError("HTTP 503"), down=True)
    assert row["last_check"]["verdict"] == "waiting_ci"
    assert "could not be read" in row["last_check"]["detail"]
    assert row["fallback_since"] is None and dispatched == []
    assert len(c.errors) == 1


def test_head_advanced_after_ci_read_never_dispatches_old_authorization(monkeypatch):
    row, gh, dispatched, _, _ = evaluate(monkeypatch, [prerequisite()], moved=True)
    assert ("ci", SHA, "main") in gh.reads and gh.head_reads == 2
    assert dispatched == [] and row["last_check"]["verdict"] == "waiting_ci"
    assert "branch advanced" in row["last_check"]["detail"]


def test_configured_non_main_branch_is_required(monkeypatch):
    rc = replace(RC, deploy_branch="master")
    row, gh, dispatched, _, _ = evaluate(monkeypatch, [prerequisite(branch="master")], rc=rc)
    assert dispatched == [SHA] and row["last_check"]["verdict"] == "missing"
    assert ("ci", SHA, "master") in gh.reads
    row, _, dispatched, _, _ = evaluate(monkeypatch, [prerequisite(branch="main")], rc=rc)
    assert row["last_check"]["verdict"] == "waiting_ci" and dispatched == []


@pytest.mark.parametrize(
    "latest_status,latest_conclusion,verdict",
    [("completed", "failure", "blocked_ci"), ("in_progress", None, "waiting_ci")],
)
def test_newer_run_of_same_prerequisite_supersedes_old_success(monkeypatch, latest_status, latest_conclusion, verdict):
    row, _, dispatched, _, _ = evaluate(
        monkeypatch,
        [
            prerequisite(completed_minutes=60),
            prerequisite(run_id=2, status=latest_status, conclusion=latest_conclusion, completed_minutes=5),
        ],
        down=True,
    )
    assert row["last_check"]["verdict"] == verdict and dispatched == []
    assert row["fallback_since"] is None


@pytest.mark.parametrize(
    "last_conclusion,verdict",
    [("success", "waiting"), ("failure", "blocked_ci"), ("cancelled", "blocked_ci"), (None, "waiting_ci")],
)
def test_all_required_workflows_must_succeed_and_last_completion_starts_grace(monkeypatch, last_conclusion, verdict):
    rc = replace(RC, after=("tests.yml", "quality.yml", "security-scan.yml"))
    trigger = [
        prerequisite("tests.yml", completed_minutes=60),
        prerequisite("quality.yml", run_id=2, completed_minutes=30),
        prerequisite(
            "security-scan.yml",
            run_id=3,
            status="completed" if last_conclusion else "in_progress",
            conclusion=last_conclusion,
            completed_minutes=4,
        ),
    ]
    row, _, dispatched, _, _ = evaluate(monkeypatch, trigger, rc=rc)
    assert row["last_check"]["verdict"] == verdict and dispatched == []
    assert row["fallback_since"] is None
    row, _, dispatched, _, _ = evaluate(monkeypatch, trigger[:2], rc=rc, down=True)
    assert row["last_check"]["verdict"] == "waiting_ci" and dispatched == []
    assert row["fallback_since"] is None


def test_all_required_successes_authorize_exact_sha_once_grace_has_elapsed(monkeypatch):
    rc = replace(RC, after=("tests.yml", "quality.yml", "security-scan.yml"))
    row, _, dispatched, _, _ = evaluate(
        monkeypatch, [prerequisite(wf, run_id=i) for i, wf in enumerate(rc.after, start=1)], rc=rc
    )
    assert dispatched == [SHA] and row["last_check"]["verdict"] == "missing"


def test_ordinary_repo_keeps_existing_failed_deploy_fallback_policy(monkeypatch):
    row, gh, dispatched, _, _ = evaluate(monkeypatch, [], rc=replace(RC, after=()), failsafe="failure")
    assert row["last_check"]["verdict"] == "failed" and dispatched == [SHA]
    assert not any(read[0] == "ci" for read in gh.reads)


def test_already_deployed_after_head_does_not_reauthorize_or_dispatch(monkeypatch):
    row, gh, dispatched, _, store = evaluate(monkeypatch, [], failsafe="success")
    assert row["last_check"]["verdict"] == "deployed" and dispatched == []
    assert store.settled == [(REPO, SHA, "failsafe")]
    assert not any(read[0] == "ci" for read in gh.reads)


@pytest.mark.parametrize("conclusion,verdict", [("failure", "blocked_ci"), ("success", "waiting")])
def test_latest_updated_attempt_matches_unifi_workflow_gate(monkeypatch, conclusion, verdict):
    # unifi's real deploy gate sorts updated_at, not creation time. An older
    # run re-run just now is newer evidence than a later-created earlier finish.
    row, _, dispatched, _, _ = evaluate(
        monkeypatch,
        [
            prerequisite(run_id=2, created_minutes=60, completed_minutes=30),
            prerequisite(run_id=1, created_minutes=120, completed_minutes=4, conclusion=conclusion),
        ],
    )
    assert row["last_check"]["verdict"] == verdict and dispatched == []
    assert row["fallback_since"] is None


@pytest.mark.parametrize(
    "ci",
    [
        {"state": "unknown", "detail": "unsupported", "ready_at": NOW - 15 * MIN},
        {"state": "ready", "detail": "completion unknown", "ready_at": None},
        {"state": "ready", "detail": "invalid completion", "ready_at": "2026-10-09T17:00:00Z"},
        {"state": "ready", "detail": "future completion", "ready_at": NOW + MIN},
    ],
)
def test_unverified_source_authorization_fails_closed(monkeypatch, ci):
    monkeypatch.setattr(GuardGitHub, "required_ci_state", lambda *args: ci)
    row, _, dispatched, _, _ = evaluate(monkeypatch, [], down=True)
    assert row["last_check"]["verdict"] == "waiting_ci"
    assert row["fallback_since"] is None and dispatched == []


def test_missing_source_guard_support_fails_closed_for_existing_after_lane(monkeypatch):
    monkeypatch.setattr(GuardGitHub, "required_ci_state", None)
    row, _, dispatched, _, _ = evaluate(monkeypatch, [], down=True)
    assert row["last_check"]["verdict"] == "waiting_ci"
    assert "not verified" in row["last_check"]["detail"]
    assert row["fallback_since"] is None and dispatched == []

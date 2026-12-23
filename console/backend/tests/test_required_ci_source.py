from datetime import UTC, datetime, timedelta

import pytest

from app.watcher.rules import RepoConfig
from app.watcher.sources import GitHubApp

NOW = datetime(2026, 10, 9, 20, tzinfo=UTC)
SHA = "a" * 40


def row(i=1, **kw):
    return {
        "id": i,
        "head_sha": SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        **kw,
    }


def source(rows):
    gh = object.__new__(GitHubApp)
    gh._req = lambda method, path, **kw: {"workflow_runs": rows[path.split("/")[-2]]}
    return gh


@pytest.mark.parametrize("change", [{"head_sha": "b" * 40}, {"head_branch": "dev"}, {"event": "pull_request"}])
def test_exact_sha_branch_and_push_required(change):
    gh = source({"tests.yml": [row(**change)]})
    assert gh.required_ci_state(RepoConfig("Org/app", after=("tests.yml",)), SHA)["state"] == "waiting"


def test_all_prerequisites_and_newest_attempt_required():
    gh = source({"tests.yml": [row()], "security.yml": [row(2, conclusion="failure")]})
    rc = RepoConfig("Org/app", after=("tests.yml", "security.yml"))
    assert gh.required_ci_state(rc, SHA)["state"] == "failed"
    later = NOW + timedelta(minutes=2)
    gh = source({"tests.yml": [row(), row(2, status="in_progress", updated_at=later.isoformat())]})
    assert gh.required_ci_state(RepoConfig("Org/app", after=("tests.yml",)), SHA)["state"] == "waiting"


def test_rerun_updated_time_controls_latest_and_ready_time():
    later = NOW + timedelta(minutes=2)
    gh = source(
        {
            "tests.yml": [
                row(1, created_at=(NOW - timedelta(days=1)).isoformat(), updated_at=later.isoformat(), run_attempt=2),
                row(2, conclusion="failure"),
            ]
        }
    )
    out = gh.required_ci_state(RepoConfig("Org/app", after=("tests.yml",)), SHA)
    assert out["state"] == "ready" and out["ready_at"] == later


def test_autogen_preserves_manual_tests_eligibility():
    gh = source({"tests.yml": [row(event="workflow_dispatch")]})
    rc = RepoConfig("acme-org/Build-Matrix-Service", after=("tests.yml",))
    assert gh.required_ci_state(rc, SHA)["state"] == "ready"


def test_unifi_manual_prerequisite_never_counts_as_push():
    gh = source({"tests.yml": [row(event="workflow_dispatch")]})
    rc = RepoConfig("acme-org/network-service", after=("tests.yml",))
    assert gh.required_ci_state(rc, SHA)["state"] == "waiting"

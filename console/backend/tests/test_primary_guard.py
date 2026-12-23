"""Production primary authorizer uses real source contracts; no injected green policy."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.watcher.primary_guard import authorize
from app.watcher.rules import Head, RepoConfig
from app.watcher.sources import WoodpeckerError

RC = RepoConfig(repo="acme-org/ops-console", deploy_workflows=("deploy-app.yml",), woodpecker_repo_id=17)
HEAD = Head(repo=RC.repo, sha="a" * 40, first_seen_at=datetime(2026, 10, 9, tzinfo=UTC))


class WP:
    def __init__(self):
        self.rows = [{"number": 7, "commit": HEAD.sha, "branch": "main", "event": "push", "status": "failure"}]
        self.detail = {
            **self.rows[0],
            "workflows": [
                {"name": "ci", "state": "success", "children": [{"name": "python", "state": "success"}]},
                {"name": "deploy", "state": "failure", "children": [{"name": "deploy", "state": "failure"}]},
            ],
        }
        self.unreachable = False
        self.read = []

    def pipelines(self, rid):
        if self.unreachable:
            raise WoodpeckerError("unreachable")
        self.read.append(("pipelines", rid))
        return self.rows

    def pipeline(self, rid, number):
        self.read.append(("pipeline", rid, number))
        return self.detail


@pytest.fixture
def ctx():
    return SimpleNamespace(wp=WP(), gh=SimpleNamespace(required_ci_state=lambda rc, sha: {"state": "ready"}))


def test_production_terminal_deploy_after_green_ci_allows(ctx):
    assert authorize(ctx, RC, HEAD, "failure").state == "allowed"
    assert ctx.wp.read == [("pipelines", 17), ("pipeline", 17, 7)]


@pytest.mark.parametrize("state", ["failure", "error", "killed", "cancelled"])
def test_red_ci_is_not_infrastructure(ctx, state):
    ctx.wp.detail["workflows"][0]["children"][0]["state"] = state
    assert authorize(ctx, RC, HEAD, "failure").state == "blocked"


@pytest.mark.parametrize("state", ["running", "pending", None, "skipped"])
def test_live_or_unknown_ci_waits(ctx, state):
    ctx.wp.detail["workflows"][0]["state"] = state
    assert authorize(ctx, RC, HEAD, "failure").state == "waiting"


@pytest.mark.parametrize("state", ["running", "pending", None])
def test_live_or_unknown_deploy_waits(ctx, state):
    ctx.wp.detail["workflows"][1]["state"] = state
    assert authorize(ctx, RC, HEAD, "pending").state == "waiting"


def test_no_release_pipeline_allowed_but_pending_unknown_waits(ctx):
    ctx.wp.rows[0]["event"] = "pull_request"
    assert authorize(ctx, RC, HEAD, None).state == "allowed"
    assert authorize(ctx, RC, HEAD, "pending").state == "waiting"
    ctx.wp.rows[0].update(event="push", commit="b" * 40)
    assert authorize(ctx, RC, HEAD, None).state == "allowed"


def test_unreachable_or_unconfigured_owner_waits(ctx):
    ctx.wp.unreachable = True
    assert authorize(ctx, RC, HEAD, None).state == "waiting"
    ctx.wp = None
    assert authorize(ctx, RC, HEAD, "failure").state == "waiting"


def test_newest_pipeline_not_old_green_attempt(ctx):
    ctx.wp.rows.insert(0, {**ctx.wp.rows[0], "number": 8, "status": "running"})
    ctx.wp.detail["workflows"][0]["state"] = "running"
    assert authorize(ctx, RC, HEAD, None).state == "waiting"
    assert ctx.wp.read[-1] == ("pipeline", 17, 8)


def test_detail_must_match_sha_and_branch(ctx):
    ctx.wp.detail["commit"] = "b" * 40
    assert authorize(ctx, RC, HEAD, None).state == "waiting"


def test_required_ci_source_red_is_blocked(ctx):
    ctx.gh.required_ci_state = lambda rc, sha: {"state": "failed", "detail": "quality failed"}
    assert authorize(ctx, replace(RC, after=("quality.yml",)), HEAD, None).state == "blocked"

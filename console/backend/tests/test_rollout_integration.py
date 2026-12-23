"""Reviewed population gates and production callback integration (fake remote, native DB)."""

from dataclasses import replace

import pytest

from app.watcher import lanes, primary_guard, primary_lanes
from app.watcher.rules import RepoConfig


@pytest.mark.parametrize(
    "repo,after",
    [
        ("acme-org/Build-Matrix-Service", ("status:ci/woodpecker/push/ci",)),
        ("acme-org/network-service", ("tests.yml", "quality.yml", "security-scan.yml")),
    ],
)
def test_only_reviewed_exact_after_contract_is_armable(repo, after):
    rc = RepoConfig(repo=repo, deploy_workflows=("deploy-app.yml",), after=after)
    assert lanes.eligibility(rc) is None
    assert lanes.eligibility(replace(rc, after=after + ("extra.yml",)))
    assert lanes.eligibility(replace(rc, repo="acme-org/other"))


def test_real_primary_driver_uses_production_ci_ownership_guard(monkeypatch):
    from app.config import Settings
    from tests.test_primary_guard import WP
    from tests.test_primary_lanes import REPO, SHA, T0, TARGET, WF, FakeGH, FakeSource, FakeStore

    monkeypatch.setattr(primary_lanes, "REVIEWED_TARGET_BLOBS", frozenset({primary_lanes._blob(TARGET)}))
    store, gh, source, wp = FakeStore(), FakeGH(), FakeSource(), WP()
    primary_lanes.enroll(store, source, REPO, "person", "approved", T0, confirm=True, authorize=primary_guard.authorize)
    gh.state = "failure"
    errors, actions = [], []

    def emit(kind, message, at, **kw):
        store.event(kind, message, at=at, **kw)

    def pmap(fn, names, workers):
        return [(name, fn(name)) for name in names]

    settings = Settings(watch_actuate=True)

    def run():
        primary_lanes.run_pass(
            settings,
            store,
            gh,
            T0,
            lanes.Health(True, "engine down", False),
            errors,
            actions,
            emit,
            pmap,
            source=source,
            authorize=primary_guard.authorize,
            wp=wp,
        )

    wp.detail["workflows"][0]["children"][0]["state"] = "failure"
    run()
    assert gh.sent == [] and store.lane(REPO)["fallback_since"] is None
    assert store.lane(REPO)["last_check"]["verdict"] == "blocked_ci"
    wp.detail["workflows"][0]["children"][0]["state"] = "success"
    wp.detail["workflows"][1]["state"] = "running"
    run()
    assert gh.sent == [] and store.lane(REPO)["fallback_since"] is None
    wp.detail["workflows"][1]["state"] = "failure"
    run()
    assert len(gh.sent) == 1
    assert (REPO, SHA) in store.claims
    assert store.registry[REPO]["mode"] == "primary" and gh.wf_state == "active"
    assert store.ledger_repo(REPO)[0]["workflow"] == WF
    assert errors == []

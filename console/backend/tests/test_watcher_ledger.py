"""Deploy-workflow ledger, force_on_outage, override expiry and repo renames, end to end
against native Postgres (ROADRUNNER_TEST_DATABASE_URL, see test_watcher_tick.py) and fakes.

The 2026-10-08/09 drill: an agent forced the lane on, disabled the GitHub Actions deploy
workflows of every watched repo by hand, died, and 97 stayed disabled for ~4 h. The
watcher now baselines them when the lane turns on and re-enables what was active."""

from __future__ import annotations

from datetime import timedelta

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.watcher import tick
from app.watcher.sources import GitHubApp
from app.watcher.store import Store
from app.watcher.tick import run_tick
from tests.test_watcher_tick import BASE, HEAD, MIN, T0, FakeGH, FakeWP, dsn, healthy, kinds, run_, settings, ticks

pytestmark = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")
__all__ = ["dsn"]  # fixture

A, B = "acme-org/alpha", "acme-org/beta"
REPOS = f"{A}=deploy-app.yml,{B}=deploy.yml|legacy.yml"
HOUR = timedelta(hours=1)


def setup(dsn, **kw):
    s = settings(dsn, watch_repos=REPOS, **kw)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1)]  # HEAD deployed by GitHub Actions: nothing to hand off
    gh.wf_state[(B, "legacy.yml")] = "disabled_manually"  # a human turned it off long ago
    return s, store, gh, wp


def ledger(store):
    return {(r["repo"], r["workflow"]): r for r in store.ledger()}


def test_baseline_then_restore_only_what_was_active(dsn):
    s, store, gh, wp = setup(dsn)
    store.set_mode("force_on", "drill@example.com", "drill", T0)
    r = ticks(s, store, gh, wp, healthy, T0, 1)
    assert r[0].effective and r[0].errors == []
    led = ledger(store)
    assert {k: v["baseline_state"] for k, v in led.items()} == {
        (A, "deploy-app.yml"): "active",
        (B, "deploy.yml"): "active",
        (B, "legacy.yml"): "disabled_manually",
    }
    assert {v["phase"] for v in led.values()} == {"window"}
    assert "gha_workflows_baseline" in kinds(store)

    # The drill agent disables both active deploy workflows; ticks while on read nothing.
    gh.wf_state[(A, "deploy-app.yml")] = gh.wf_state[(B, "deploy.yml")] = "disabled_manually"
    gh.wf_calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + MIN, 3)
    assert gh.wf_calls == [], "no workflow reads while the lane stays on"

    # Override ends; GitHub refuses the first re-enable → pending, error reported, retried.
    store.set_mode("auto", "drill@example.com", "drill done", T0 + 4 * MIN)
    gh.wf_fail = {"enable"}
    r = ticks(s, store, gh, wp, healthy, T0 + 4 * MIN, 1)
    assert not r[0].effective
    assert any("re-enable deploy-app.yml failed" in e for e in r[0].errors)
    led = ledger(store)
    assert led[(A, "deploy-app.yml")]["phase"] == "restore" and led[(A, "deploy-app.yml")]["disabled_by"] == "agent"
    assert led[(B, "legacy.yml")]["phase"] == "done"

    gh.wf_fail = set()
    gh.wf_calls.clear()
    r = ticks(s, store, gh, wp, healthy, T0 + 5 * MIN, 1)
    assert r[0].errors == []
    assert sorted(c for c in gh.wf_calls if c.startswith("enable")) == [
        f"enable {A}:deploy-app.yml",
        f"enable {B}:deploy.yml",
    ]
    assert gh.wf_calls.count(f"get {A}:deploy-app.yml") == 0, "known disabled: no re-read on retry"
    assert gh.wf_state[(B, "legacy.yml")] == "disabled_manually", "human-disabled: never enabled"
    led = ledger(store)
    assert all(v["phase"] == "done" for v in led.values())
    assert led[(A, "deploy-app.yml")]["restored_at"] == T0 + 5 * MIN
    assert led[(B, "legacy.yml")]["restored_at"] is None
    k = kinds(store)
    assert k.count("gha_workflow_restored") == 2 and k.count("gha_workflows_restored") == 1
    summary = next(e for e in store.events(limit=50) if e["kind"] == "gha_workflows_restored")
    assert summary["message"] == "restored 2 GitHub Actions deploy workflows"

    gh.wf_calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + 6 * MIN, 2)
    assert gh.wf_calls == [], "nothing left to restore"
    assert not any(c.startswith("enable") and "legacy" in c for c in gh.wf_calls)


def test_untouched_workflows_are_only_read_at_flip_off(dsn):
    s, store, gh, wp = setup(dsn)
    store.set_mode("force_on", "drill@example.com", "drill", T0)
    ticks(s, store, gh, wp, healthy, T0, 1)
    store.set_mode("force_off", "drill@example.com", "done", T0 + MIN)
    gh.wf_calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + MIN, 2)
    assert sorted(gh.wf_calls) == [f"get {A}:deploy-app.yml", f"get {B}:deploy.yml"]
    assert "gha_workflows_restored" not in kinds(store)


def test_force_on_outage_disables_active_ones_and_restores_on_exit(dsn):
    s, store, gh, wp = setup(dsn)
    store.set_mode("force_on_outage", "drill@example.com", "outage drill", T0)
    r = ticks(s, store, gh, wp, healthy, T0, 1)
    assert r[0].effective and wp.secret == ["on"] * 2
    assert sorted(c for c in gh.wf_calls if not c.startswith("get")) == [
        f"disable {A}:deploy-app.yml",
        f"disable {B}:deploy.yml",
    ]
    led = ledger(store)
    assert led[(A, "deploy-app.yml")]["disabled_by"] == "watcher"
    assert led[(B, "legacy.yml")]["disabled_by"] is None
    assert kinds(store).count("gha_workflows_disabled") == 1
    gh.wf_calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + MIN, 2)
    assert gh.wf_calls == [], "disabled once"

    store.set_mode("auto", "drill@example.com", "drill done", T0 + 3 * MIN)
    ticks(s, store, gh, wp, healthy, T0 + 3 * MIN, 1)
    assert sorted(gh.wf_calls) == [f"enable {A}:deploy-app.yml", f"enable {B}:deploy.yml"]
    assert gh.wf_state == {
        (A, "deploy-app.yml"): "active",
        (B, "deploy.yml"): "active",
        (B, "legacy.yml"): "disabled_manually",
    }


def test_override_expires_back_to_auto_and_restores(dsn):
    s, store, gh, wp = setup(dsn)
    store.set_mode("force_on_outage", "drill@example.com", "outage drill", T0)
    ticks(s, store, gh, wp, healthy, T0, 1)
    r = run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 3 * HOUR - MIN, status_fetcher=healthy)
    assert r.effective and store.load().mode == "force_on_outage"

    r = run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 3 * HOUR, status_fetcher=healthy)
    st = store.load()
    assert st.mode == "auto" and st.mode_actor == "watcher" and st.mode_reason == "override expired after 3h"
    assert not r.effective and wp.secret[-1] == "off"
    exp = next(e for e in store.events(limit=50) if e["kind"] == "override_expired")
    assert "force_on_outage" in exp["message"] and "drill@example.com" in exp["message"]
    assert gh.wf_state[(A, "deploy-app.yml")] == gh.wf_state[(B, "deploy.yml")] == "active"
    assert gh.wf_state[(B, "legacy.yml")] == "disabled_manually"
    assert "gha_workflows_restored" in kinds(store)

    # auto never expires
    ticks(s, store, gh, wp, healthy, T0 + 7 * HOUR, 1)
    assert kinds(store).count("override_expired") == 1


def test_auto_and_short_overrides_do_not_expire(dsn):
    s, store, gh, wp = setup(dsn, watch_override_max_hours=1)
    store.set_mode("auto", "bob@example.com", "back", T0)
    ticks(s, store, gh, wp, healthy, T0 + 5 * HOUR, 1)
    store.set_mode("force_off", "bob@example.com", "hold", T0 + 5 * HOUR)
    ticks(s, store, gh, wp, healthy, T0 + 5 * HOUR + 59 * MIN, 1)
    assert store.load().mode == "force_off"
    ticks(s, store, gh, wp, healthy, T0 + 6 * HOUR, 1)
    st = store.load()
    assert st.mode == "auto" and st.mode_reason == "override expired after 1h"
    assert kinds(store).count("override_expired") == 1


# --------------------------------------------------------------------------- renames

OLD, NEW = "acme-org/finance-app", "acme-org/pulse-app"


@pytest.fixture(scope="module")
def pem() -> str:
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


class RenamedGitHub:
    """GitHub after finance-app → pulse-app: the old name answers 301 to /repositories/42/…;
    GraphQL does not resolve the old name."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        p = req.url.path
        self.calls.append(f"{req.method} {p}")
        if p.startswith(f"/repos/{OLD}/"):
            loc = "https://api.github.com/repositories/42/" + p.split("/", 4)[4]
            return httpx.Response(301 if req.method == "GET" else 307, headers={"location": loc})
        if p == "/repositories/42/installation":
            return httpx.Response(200, json={"id": 7})
        if p == "/app/installations/7/access_tokens":
            return httpx.Response(201, json={"token": "ghs_7", "expires_at": "2099-01-01T00:00:00Z"})
        assert req.headers["authorization"] == "Bearer ghs_7"
        if p == "/repositories/42":
            return httpx.Response(200, json={"id": 42, "full_name": NEW})
        if p == "/graphql":
            if "pulse-app" in req.content.decode():
                node = {"nameWithOwner": NEW, "ref": {"target": {"oid": HEAD}}}
                return httpx.Response(200, json={"data": {"r0": node}})
            return httpx.Response(200, json={"data": {"r0": None}, "errors": [{"type": "NOT_FOUND"}]})
        if p == f"/repos/{NEW}/commits/main":
            return httpx.Response(200, json={"sha": HEAD, "commit": {"message": "feat: x"}, "files": []})
        if p == f"/repos/{NEW}/actions/workflows/deploy-app.yml/runs":
            run = {
                "id": 1,
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "created_at": "2026-10-06T11:00:00Z",
            }
            return httpx.Response(200, json={"workflow_runs": [run]})
        if p == f"/repos/{NEW}/actions/runs":
            return httpx.Response(200, json={"workflow_runs": []})
        if p == f"/repos/{NEW}/actions/workflows/deploy-app.yml":
            return httpx.Response(200, json={"state": "active"})
        if req.method == "PUT" and p.startswith(f"/repos/{NEW}/actions/workflows/deploy-app.yml/"):
            return httpx.Response(204)
        if p.startswith(f"/repos/{NEW}/commits/") and p.endswith("/statuses"):
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": f"no fake for {req.method} {p}"})


class NamedWP(FakeWP):
    def __init__(self):
        super().__init__()
        self.looked_up: list[str] = []

    def repo_id(self, full):
        self.looked_up.append(full)
        return 1


def test_renamed_repo_is_followed_actuated_and_reported_once(dsn, pem, monkeypatch):
    monkeypatch.setattr(tick, "_repo_ids", {})
    s = settings(dsn, watch_repos=f"{OLD}=deploy-app.yml")
    store = Store(dsn)
    store.migrate()
    fake = RenamedGitHub()
    gh = GitHubApp("https://api.github.test", "5212390", "", pem)
    gh._http = httpx.Client(transport=httpx.MockTransport(fake))
    wp = NamedWP()

    r = ticks(s, store, gh, wp, healthy, T0, 1)[0]
    assert r.errors == [] and r.bad is False
    assert gh.renames == {OLD: NEW}
    assert wp.secret == ["off"] and wp.looked_up == [NEW], "switch actuated, Woodpecker looked up by the new name"
    renamed = [e for e in store.events(limit=50) if e["kind"] == "repo_renamed"]
    assert len(renamed) == 1 and renamed[0]["repo"] == OLD
    assert renamed[0]["message"] == f"{OLD} was renamed to {NEW}: rename it in WATCH_REPOS (app-manifest.yml)"

    r = ticks(s, store, gh, wp, healthy, T0 + MIN, 2)
    assert all(x.errors == [] for x in r)
    assert kinds(store).count("repo_renamed") == 1, "deduped for 24 h"
    assert fake.calls.count("GET /repositories/42") == 1, "alias remembered for the process"
    ticks(s, store, gh, wp, healthy, T0 + 25 * HOUR, 1)
    assert kinds(store).count("repo_renamed") == 2

    # The ledger works through the alias too.
    store.set_mode("force_on_outage", "drill@example.com", "drill", T0 + 26 * HOUR)
    r = ticks(s, store, gh, wp, healthy, T0 + 26 * HOUR, 1)[0]
    assert r.errors == [] and f"PUT /repos/{NEW}/actions/workflows/deploy-app.yml/disable" in fake.calls
    assert ledger(store)[(OLD, "deploy-app.yml")]["disabled_by"] == "watcher"


def test_migrate_widens_the_mode_check_of_an_existing_table(dsn):
    with psycopg.connect(dsn, autocommit=True) as c:  # watch_state as created before force_on_outage
        c.execute(
            """CREATE TABLE watch_state (id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
               mode text NOT NULL DEFAULT 'auto' CHECK (mode IN ('auto', 'force_on', 'force_off')),
               mode_actor text, mode_reason text, mode_changed_at timestamptz,
               updated_at timestamptz NOT NULL DEFAULT now())"""
        )
        c.execute("INSERT INTO watch_state (id) VALUES (1)")
    store = Store(dsn)
    store.migrate()
    store.migrate()  # idempotent
    store.set_mode("force_on_outage", "drill@example.com", "drill", T0)
    with psycopg.connect(dsn) as c:
        defs = c.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'watch_state_mode_check'"
        ).fetchall()
    assert len(defs) == 1 and "force_on_outage" in defs[0][0]

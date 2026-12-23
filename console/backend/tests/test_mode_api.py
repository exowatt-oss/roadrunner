"""Deploy-mode API (/api/roadrunner/mode; gh rr mode): auth (GitHub token or SSO, admins write),
per-repo and fleet switches, idempotency, dry runs, drills. DB-backed cases need
ROADRUNNER_TEST_DATABASE_URL (native Postgres)."""

from __future__ import annotations

import httpx
import pytest

from app import mode_auth
from app.routers import roadrunner_mode as mode_router
from app.watcher import lanes
from app.watcher.sources import now_utc
from tests.test_lanes_api import lane_settings as lane_settings  # noqa: F401, pytest fixture

URL = "/api/roadrunner/mode"
REPO = "acme-org/garden-app"
TOKEN = "gho_" + "A" * 36


class FakeGitHub:
    """GitHub /user + memberships for the token path."""

    def __init__(self, login="alice-gh", role="member", member=True, team=False):
        self.login, self.role, self.member, self.team = login, role, member, team
        self.calls = 0

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.calls += 1
        if req.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        p = req.url.path
        if p == "/user":
            return httpx.Response(200, json={"login": self.login})
        if p.startswith("/user/memberships/orgs/"):
            if not self.member or not p.endswith("acme-org"):
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"state": "active", "role": self.role})
        if "/teams/" in p:
            return httpx.Response(200 if self.team else 404, json={"state": "active"} if self.team else {})
        return httpx.Response(404, json={})


@pytest.fixture()
def mode_env(lane_settings, monkeypatch):  # noqa: F811
    s, ticks = lane_settings
    for mod in (mode_router, mode_auth):
        monkeypatch.setattr(mod, "get_settings", lambda: s)
    monkeypatch.setattr(mode_router, "run_tick", lambda *a, **k: ticks.append(k.get("trigger")))
    return s, ticks


@pytest.fixture()
def github(monkeypatch, mode_env):  # noqa: F811
    s, _ = mode_env
    fake = FakeGitHub()

    def make():
        return mode_auth.GitHubAuth(s, http=httpx.Client(transport=httpx.MockTransport(fake.handler)))

    auth = {"a": make()}
    monkeypatch.setattr(mode_auth, "github_auth", lambda: auth["a"])
    fake.reset = lambda: auth.update(a=make())  # type: ignore[attr-defined]
    return fake


def H(tok=TOKEN):
    return {"Authorization": f"Bearer {tok}"}


def test_requires_auth(client):
    assert client.get(URL).status_code == 401
    assert client.post(URL, json={"scope": "all", "mode": "gha", "reason": "x" * 5}).status_code in (401, 422)


def test_github_token_reads_and_admin_writes(client, mode_env, github):  # noqa: F811
    s, ticks = mode_env
    r = client.get(URL, headers=H(), params={"repo": REPO})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["actor"] == {"id": "github:alice-gh", "admin": True, "via": "github"}
    assert body["fleet"]["mode"] == "roadrunner" and body["failover"]["down_minutes"] == 5
    assert body["repo"]["setting"] == "gha_first" and body["repo"]["eligible"] is None

    # Per repo → roadrunner, idempotent.
    r = client.post(URL, headers=H(), json={"scope": "repo", "repo": REPO, "mode": "roadrunner"})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True and r.json()["plan"][0]["action"] == "arm"
    r = client.post(URL, headers=H(), json={"scope": "repo", "repo": REPO, "mode": "roadrunner"})
    assert r.json()["changed"] is False and r.json()["plan"][0]["action"] == "already"
    assert ticks == ["mode"]
    got = client.get(URL, headers=H(), params={"repo": REPO}).json()["repo"]
    assert got["setting"] == "roadrunner_first" and got["mode"] == "roadrunner"
    assert got["updated_by"] == "github:alice-gh"

    # → gha needs a reason; dry-run changes nothing; then for real, then idempotent.
    r = client.post(URL, headers=H(), json={"scope": "repo", "repo": REPO, "mode": "gha"})
    assert r.status_code == 422
    r = client.post(URL, headers=H(), json={"scope": "repo", "repo": REPO, "mode": "gha", "reason": "t", "dry_run": 1})
    assert r.status_code == 422, "reason too short"
    body = {"scope": "repo", "repo": REPO, "mode": "gha", "reason": "live test", "dry_run": True}
    r = client.post(URL, headers=H(), json=body)
    assert r.json()["dry_run"] and r.json()["changed"] and r.json()["plan"][0]["action"] == "restore"
    assert client.get(URL, headers=H(), params={"repo": REPO}).json()["repo"]["setting"] == "roadrunner_first"
    r = client.post(URL, headers=H(), json={**body, "dry_run": False})
    assert r.json()["changed"] is True
    r = client.post(URL, headers=H(), json={**body, "dry_run": False})
    assert r.json()["changed"] is False
    assert client.get(URL, headers=H(), params={"repo": REPO}).json()["repo"]["mode"] == "github-actions"

    # Not watched / not reviewed: refused.
    r = client.post(URL, headers=H(), json={"scope": "repo", "repo": "acme-org/build-matrix", "mode": "roadrunner"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "not_eligible"


def test_github_member_who_is_not_admin_may_only_read_and_dry_run(client, mode_env, github):  # noqa: F811
    github.login = "someone"
    r = client.get(URL, headers=H())
    assert r.status_code == 200 and r.json()["actor"]["admin"] is False
    r = client.post(URL, headers=H(), json={"scope": "all", "mode": "gha", "reason": "x" * 5, "confirm": True})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "needs_admin"
    r = client.post(URL, headers=H(), json={"scope": "all", "mode": "gha", "reason": "x" * 5, "dry_run": True})
    assert r.status_code == 200 and r.json()["dry_run"]
    # An org owner is an admin; so is a member of ROADRUNNER_ADMIN_TEAM.
    github.role = "admin"
    github.reset()
    assert client.get(URL, headers=H()).json()["actor"]["admin"] is True
    github.role = "member"
    github.team = True
    mode_env[0].roadrunner_admin_team = "acme-org/ci-admins"
    github.reset()
    assert client.get(URL, headers=H()).json()["actor"]["admin"] is True


def test_github_token_must_be_valid_and_a_member(client, mode_env, github):  # noqa: F811
    r = client.get(URL, headers=H("gho_" + "B" * 36))
    assert r.status_code == 401 and r.json()["detail"]["error"] == "bad_token"
    github.member = False
    github.reset()
    r = client.get(URL, headers=H())
    assert r.status_code == 403 and r.json()["detail"]["error"] == "not_a_member"
    # Cached: a second read does not ask GitHub again.
    n = github.calls
    client.get(URL, headers=H())
    assert github.calls == n


def test_fleet_switch_confirm_dry_run_idempotent_and_skips(auth_client, mode_env):  # noqa: F811
    s, ticks = mode_env
    store = mode_router._maybe_store(s)
    store.lane_set_mode(REPO, lanes.ROADRUNNER_FIRST, "alice@example.com", "wave", now_utc())
    body = {"scope": "all", "mode": "gha", "reason": "Woodpecker upgrade"}
    r = auth_client.post(URL, json=body)
    assert r.status_code == 400 and r.json()["detail"]["error"] == "needs_confirm"
    r = auth_client.post(URL, json={**body, "dry_run": True})
    assert r.status_code == 200 and r.json()["plan"] == [
        {"repo": REPO, "action": "fall_back", "detail": r.json()["plan"][0]["detail"]}
    ]
    assert store.fleet()["mode"] == "roadrunner"
    r = auth_client.post(URL, json={**body, "confirm": True})
    assert r.json()["changed"] and r.json()["fleet"]["mode"] == "gha" and r.json()["actor"] == "alice@example.com"
    assert ticks == ["fleet-mode"]
    r = auth_client.post(URL, json={**body, "confirm": True})
    assert r.json()["changed"] is False and ticks == ["fleet-mode"]
    events = [e for e in auth_client.get("/api/outage/events").json() if e["kind"] == "fleet_mode"]
    assert (
        len(events) == 1 and events[0]["actor"] == "alice@example.com" and "Woodpecker upgrade" in events[0]["message"]
    )
    assert auth_client.get("/api/roadrunner/lanes").json()["fleet"]["mode"] == "gha"

    # The watcher put the lane on its fleet fallback; one other lane is held, one has red CI.
    now = now_utc()
    store.lane_update(REPO, fallback_since=now, fallback_cause=lanes.CAUSE_FLEET, fallback_reason="fleet")
    store.lane_set_mode("acme-org/held", lanes.ROADRUNNER_FIRST, "x", "x", now)
    store.lane_update("acme-org/held", fallback_since=now, fallback_cause="repo", held=True)
    store.lane_set_mode("acme-org/red", lanes.ROADRUNNER_FIRST, "x", "x", now)
    store.lane_update(
        "acme-org/red",
        fallback_since=now,
        fallback_cause=lanes.CAUSE_FLEET,
        last_check={"verdict": "blocked_ci", "detail": "Tests failed"},
    )
    r = auth_client.post(URL, json={"scope": "all", "mode": "roadrunner", "confirm": True})
    out = r.json()
    assert out["changed"] and out["fleet"]["mode"] == "roadrunner"
    assert {p["repo"]: p["action"] for p in out["plan"]} == {REPO: "resume"}
    assert sorted(p["repo"] for p in out["skipped"]) == ["acme-org/held", "acme-org/red"]
    red = store.lane("acme-org/red")
    assert red["held"] and red["fallback_cause"] == lanes.CAUSE_FLEET_CI_RED


def test_sso_non_admin_cannot_switch(auth_client, mode_env, monkeypatch):  # noqa: F811
    s, _ = mode_env
    monkeypatch.setattr(s, "roadrunner_admins", "bob@example.com")
    r = auth_client.post(URL, json={"scope": "repo", "repo": REPO, "mode": "roadrunner"})
    assert r.status_code == 403
    assert auth_client.get(URL).json()["actor"] == {"id": "alice@example.com", "admin": False, "via": "sso"}


def test_outage_drill_through_the_mode_api(auth_client, mode_env):  # noqa: F811
    r = auth_client.post(URL + "/drill", json={"repo": REPO, "minutes": 10, "reason": "failover drill"})
    assert r.status_code == 409
    auth_client.post(URL, json={"scope": "repo", "repo": REPO, "mode": "roadrunner"})
    r = auth_client.post(URL + "/drill", json={"repo": REPO, "minutes": 10, "reason": "failover drill"})
    assert r.status_code == 200, r.text
    assert r.json()["drill_kind"] == "outage" and r.json()["drill_until"]
    r = auth_client.post(URL + "/drill", json={"repo": REPO, "minutes": 0, "reason": "done"})
    assert r.json()["drill_kind"] == "outage" and r.json()["drill_until"], "end kept: the resume gate counts from it"
    # The SSO lane route takes the kind too.
    r = auth_client.post(
        f"/api/roadrunner/lanes/{REPO}/drill", json={"minutes": 5, "reason": "deploy drill", "kind": "deploy"}
    )
    assert r.status_code == 200 and r.json()["drill_kind"] == "deploy"


def test_primary_route_is_admin_only_and_onboards(client, mode_env, github, monkeypatch):  # noqa: F811
    """POST /mode/primary: the primary onboarding for a Roadrunner admin's GitHub token (how robot-sim graduated)."""
    from app import roadrunner
    from app.routers import roadrunner as rr_router
    from app.watcher import sources

    s, _ = mode_env
    store = mode_router._store()[1]
    calls: list[dict] = []

    class Dummy:
        def __init__(self, *a, **k):
            pass

        def close(self):
            pass

    def fake_onboard(settings, st, gh, wp, **kw):
        calls.append(kw)
        return {"repo": kw["repo"], "mode": "primary", "steps": [{"name": "lane", "status": "done"}], "warnings": []}

    monkeypatch.setattr(rr_router, "_clients", lambda: (s, store, "bot-token", "wp-token"))
    monkeypatch.setattr(roadrunner, "BotGitHub", Dummy)
    monkeypatch.setattr(sources, "Woodpecker", Dummy)
    monkeypatch.setattr(roadrunner, "onboard", fake_onboard)
    body = {"repo": "acme-labs/robot-sim", "reason": "graduate to Roadrunner-primary"}
    github.login = "someone"
    r = client.post(f"{URL}/primary", headers=H(), json=body)
    assert r.status_code == 403 and calls == []
    github.login = "alice-gh"
    github.reset()
    r = client.post(f"{URL}/primary", headers=H(), json=body)
    assert r.status_code == 200, r.text
    assert r.json()["repo"] == "acme-labs/robot-sim"
    assert [(c["repo"], c["mode"], c["deploy"], c["actor"]) for c in calls] == [
        ("acme-labs/robot-sim", "primary", False, "github:alice-gh")
    ]
    ev = [e for e in store.events(limit=10) if e["kind"] == "roadrunner_primary_set"]
    assert len(ev) == 1 and "graduate to Roadrunner-primary" in ev[0]["message"]

    def refuse(*a, **k):
        raise roadrunner.OnboardError(409, "watched", "still in WATCH_REPOS")

    monkeypatch.setattr(roadrunner, "onboard", refuse)
    r = client.post(f"{URL}/primary", headers=H(), json=body)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "watched"


def test_ci_route_is_admin_only_and_onboards_as_ci(client, mode_env, github, monkeypatch):  # noqa: F811
    """POST /mode/ci: mode ci (checks only, never a deploy) for a Roadrunner admin's GitHub token."""
    from app import roadrunner
    from app.routers import roadrunner as rr_router
    from app.watcher import sources

    s, _ = mode_env
    store = mode_router._store()[1]
    calls: list[dict] = []

    class Dummy:
        def __init__(self, *a, **k):
            pass

        def close(self):
            pass

    def fake_onboard(settings, st, gh, wp, **kw):
        calls.append(kw)
        steps = [{"name": "inventory_renamed", "status": "done"}, {"name": "primary_retired", "status": "done"}]
        return {"repo": "acme-research/robot-sim", "mode": "ci", "steps": steps, "warnings": []}

    monkeypatch.setattr(rr_router, "_clients", lambda: (s, store, "bot-token", "wp-token"))
    monkeypatch.setattr(roadrunner, "BotGitHub", Dummy)
    monkeypatch.setattr(sources, "Woodpecker", Dummy)
    monkeypatch.setattr(roadrunner, "onboard", fake_onboard)
    body = {"repo": "acme-research/robot-sim", "reason": "docs-only umbrella now"}
    assert client.post(f"{URL}/ci", json=body).status_code == 401
    github.login = "someone"
    r = client.post(f"{URL}/ci", headers=H(), json=body)
    assert r.status_code == 403 and calls == []
    github.login = "alice-gh"
    github.reset()
    assert client.post(f"{URL}/ci", headers=H(), json={"repo": body["repo"]}).status_code == 422  # reason needed
    r = client.post(f"{URL}/ci", headers=H(), json={**body, "deploy": True})  # no deploy knob: ignored
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "ci" and r.json()["repo"] == "acme-research/robot-sim"
    assert [(c["repo"], c["mode"], c["deploy"], c["actor"]) for c in calls] == [
        ("acme-research/robot-sim", "ci", False, "github:alice-gh")
    ]
    ev = [e for e in store.events(limit=10) if e["kind"] == "roadrunner_ci_set"]
    assert len(ev) == 1 and "docs-only umbrella now" in ev[0]["message"] and ev[0]["actor"] == "github:alice-gh"
    assert ev[0]["data"]["steps"] == ["inventory_renamed", "primary_retired"]
    assert not [e for e in store.events(limit=10) if e["kind"] == "roadrunner_primary_set"]

    def refuse(*a, **k):
        raise roadrunner.OnboardError(422, "no_pipeline_files", "no .woodpecker")

    monkeypatch.setattr(roadrunner, "onboard", refuse)
    r = client.post(f"{URL}/ci", headers=H(), json=body)
    assert r.status_code == 422 and r.json()["detail"]["error"] == "no_pipeline_files"

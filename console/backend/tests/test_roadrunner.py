"""Roadrunner: primary-repo verdicts (pure), onboarding against fake GitHub/Woodpecker,
and primary repos in the watcher tick. DB-backed cases need ROADRUNNER_TEST_DATABASE_URL
(native Postgres; never Docker)."""

from __future__ import annotations

import base64
import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest

from app import roadrunner
from app.config import Settings
from app.routers import roadrunner as rr_router
from app.watcher import rules
from app.watcher.rules import Head, Run
from app.watcher.sources import MainHead
from app.watcher.store import Store
from app.watcher.tick import run_tick
from tests.test_watcher_tick import FakeGH, FakeWP, healthy

BASE = os.environ.get("ROADRUNNER_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")

T0 = datetime(2026, 10, 8, 20, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
SHA = "a" * 40
REPO = "acme-org/rr-smoke"


# --------------------------------------------------------------------------- verdicts


def _head(age_min: float, msg: str = "feat: x") -> Head:
    return Head(repo=REPO, sha=SHA, first_seen_at=T0 - age_min * MIN, message=msg)


@pytest.mark.parametrize(
    ("age", "state", "gha", "msg", "verdict"),
    [
        (1, "success", False, "x", "deployed"),
        (90, "", True, "x", "deployed_gha"),
        (1, "failure", False, "x", "failed"),
        (1, "error", False, "x", "failed"),
        (5, "pending", False, "x", "deploying"),
        (61, "pending", False, "x", "stuck"),
        (30, "", False, "docs [skip ci]", "skipped"),
        (30, "", False, "docs [CI SKIP]", "skipped"),
        (5, "", False, "x", "waiting"),
        (21, "", False, "x", "missing"),
        # GitHub Actions' own skip markers do not stop Woodpecker.
        (21, "", False, "chore [skip actions]", "missing"),
    ],
)
def test_primary_verdict(age, state, gha, msg, verdict):
    v, detail = rules.primary_verdict(_head(age, msg), state, gha, T0, 20 * MIN, 60 * MIN)
    assert v == verdict and SHA[:7] in detail


# --------------------------------------------------------------------------- onboarding fakes


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


DEPLOY_PRIMARY = """steps:
  - name: deploy
    commands:
      - >-
        ci-dagger v0.6.0 failsafe --repo="$$CI_REPO" --sha="$$CI_COMMIT_SHA"
        --deploy-workflows=deploy-app.yml,first-deploy.yml provisioning --first-deploy=auto
"""
DEPLOY_FAILSAFE = "environment:\n  CI_FAILSAFE_DEPLOY:\n    from_secret: ci_failsafe_deploy\n"


class FakeBotGH:
    """Scripted GitHub as rr-woodpecker-bot."""

    def __init__(self, admin=True, files=None, team_push=False, repo=REPO, forge_id=4242):
        self.repo, self.org, self.forge_id = repo, repo.split("/")[0], forge_id
        self.admin = admin
        self.direct = admin  # the repo admin's direct grant
        self.team_push = team_push
        self.template = False
        self.files = files or {
            ".woodpecker/ci.yaml": "steps: []\n",
            ".woodpecker/deploy.yaml": DEPLOY_PRIMARY,
            "app-manifest.yml": "name: rr-smoke\nruntime: python\n",
            "CLAUDE.md": "## CI/CD\n\nCheck builds with `gh rr status`.\n",
        }
        self.hooks = [
            {
                "id": 77,
                "active": True,
                "events": ["push", "pull_request", "deployment"],
                "config": {"url": "https://hooks.example.com/api/hook?access_token=SECRET"},
                "last_response": {"code": None},
            }
        ]
        self.calls: list[str] = []

    def file(self, repo, path, ref):
        return self.files.get(path)

    def close(self):
        pass

    def req(self, method, path, ok404=False, **kw):
        self.calls.append(f"{method} {path}")
        if method == "GET" and path == f"/repos/{self.repo}":
            if not (self.admin or self.team_push):
                if ok404:
                    return None
                raise roadrunner.BotGitHubError("404", 404)
            return {
                "id": self.forge_id,
                "full_name": self.repo,
                "default_branch": "main",
                "archived": False,
                "is_template": self.template,
                "permissions": {"admin": self.admin, "push": True},
            }
        if method == "GET" and path == f"/repos/{self.repo}/hooks":
            assert self.admin
            return self.hooks
        if method == "PUT" and path.startswith(f"/orgs/{self.org}/teams/woodpecker-bot/repos/"):
            assert self.admin and kw["json"] == {"permission": "push"}
            self.team_push = True
            return {}
        if method == "GET" and path.startswith(f"/orgs/{self.org}/teams/woodpecker-bot/repos/"):
            return {"permissions": {"push": True}} if self.team_push else None
        if method == "DELETE" and path == f"/repos/{self.repo}/collaborators/rr-woodpecker-bot":
            self.direct = self.admin = False
            return {}
        if method == "GET" and path == f"/repos/{self.repo}/commits/main":
            return {"sha": SHA}
        if method == "GET" and path == "/user/repos":
            assert kw["params"]["affiliation"] == "collaborator"
            return [
                {"full_name": self.repo, "owner": {"login": "acme-org"}, "permissions": {"admin": self.direct}},
                {"full_name": "someone/else", "owner": {"login": "someone"}, "permissions": {"admin": True}},
            ]
        raise AssertionError(f"unexpected {method} {path}")


class FakeRRWP(FakeWP):
    def __init__(self):
        super().__init__()
        self.repo: dict | None = None
        self.activated: list[int] = []
        self.patched: list[dict] = []
        self.chowned = 0
        self.org_secrets = {"provisioning_api_key", "gh_failsafe_app_key"}

    def user(self):
        return {"login": "rr-woodpecker-bot", "id": 2}

    def lookup(self, full):
        return self.repo

    def activate(self, forge_id):
        self.activated.append(forge_id)
        self.repo = {"id": 301, "active": True, "require_approval": "forks", "timeout": 60, "allow_pr": True}
        return self.repo

    def chown(self, repo_id):
        self.chowned += 1
        return self.repo

    def patch_repo(self, repo_id, body):
        self.patched.append(body)
        self.repo.update(body)
        return self.repo

    def org_secret_names(self, org):
        return self.org_secrets

    def pipelines(self, repo_id, per_page=30):
        return list(self.pipes)

    def create_pipeline(self, repo_id, branch, variables=None):
        self.created.append(branch)
        self.pipes.append({"commit": SHA, "status": "pending", "number": 1})
        return 1

    def deactivate(self, repo_id):
        self.repo["active"] = False


@pytest.fixture()
def dsn():
    if not BASE:
        pytest.skip("ROADRUNNER_TEST_DATABASE_URL not set")
    name = f"rr_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = BASE.rsplit("/", 1)[0] + "/" + name
    yield url
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _settings(dsn: str = "", **kw) -> Settings:
    base = dict(database_url=dsn, environment="development", app_env="local", watch_actuate=True)
    return Settings(**{**base, **kw})


def _store(dsn):
    st = Store(dsn)
    st.migrate()
    return st


def _onboard(dsn, gh, wp, **kw):
    args = dict(repo=REPO, mode="primary", deploy=True, actor="alice@example.com", now=T0)
    return roadrunner.onboard(_settings(dsn), _store(dsn), gh, wp, **{**args, **kw})


# --------------------------------------------------------------------------- onboarding


def test_parse_repo_only_onboarding_orgs():
    s = _settings()
    assert roadrunner.parse_repo(" acme-org/rr-smoke ", s) == "acme-org/rr-smoke"
    assert roadrunner.parse_repo("acme-labs/robot-sim", s) == "acme-labs/robot-sim"
    for bad in ("acme-apps/web-app", "rr-smoke", "acme-org/a/b", "acme-org/"):
        with pytest.raises(roadrunner.OnboardError) as e:
            roadrunner.parse_repo(bad, s)
        assert e.value.code == "bad_repo"


@needs_db
def test_onboard_without_admin_grant_asks_for_it(dsn):
    gh, wp = FakeBotGH(admin=False), FakeRRWP()
    with pytest.raises(roadrunner.OnboardError) as e:
        _onboard(dsn, gh, wp)
    assert e.value.status == 409 and e.value.code == "needs_admin_grant"
    assert e.value.body()["command"] == (
        "gh api -X PUT repos/acme-org/rr-smoke/collaborators/rr-woodpecker-bot -f permission=admin"
    )
    assert wp.activated == [] and _store(dsn).roadrunner_repos() == []


@needs_db
def test_onboard_happy_path_then_idempotent_rerun(dsn):
    gh, wp = FakeBotGH(), FakeRRWP()
    out = _onboard(dsn, gh, wp)
    assert wp.activated == [4242] and wp.patched == [{"timeout": 45}]
    assert out["hook_id"] == 77 and out["deploy_workflows"] == "deploy-app.yml,first-deploy.yml"
    assert gh.team_push and not gh.admin  # team push granted, the bot's own admin removed
    assert out["pipeline"]["number"] == 1 and out["pipeline"]["sha"] == SHA
    assert out["pipeline"]["cicd_url"] == "https://ci.example.com/pipelines/301/1"
    assert out["warnings"] == []
    assert "SECRET" not in repr(out)  # the hook's access_token never leaves
    row = _store(dsn).roadrunner_repo(REPO)
    assert row["mode"] == "primary" and row["wp_repo_id"] == 301 and row["created_by"] == "alice@example.com"
    assert [e["kind"] for e in _store(dsn).events(limit=5)] == ["roadrunner_onboarded"]

    # Re-run: bot has push only now; nothing is re-created, the first pipeline is reused.
    out2 = _onboard(dsn, gh, wp, now=T0 + MIN)
    st = {x["name"]: x["status"] for x in out2["steps"]}
    assert st["woodpecker"] == "skipped" and st["webhook"] == "skipped" and st["team"] == "skipped"
    assert st["pipeline"] == "skipped" and wp.activated == [4242] and wp.created == ["main"]
    assert out2["hook_id"] == 77
    # a timeout raised on purpose since (a slow pipeline needs 120 min) survives a re-onboard; one below 45 is lifted
    wp.repo["timeout"] = 120
    _onboard(dsn, gh, wp, now=T0 + 2 * MIN)
    assert wp.repo["timeout"] == 120 and wp.patched == [{"timeout": 45}]
    wp.repo["timeout"] = 10
    _onboard(dsn, gh, wp, now=T0 + 3 * MIN)
    assert wp.repo["timeout"] == 45 and wp.patched[-1] == {"timeout": 45}


@needs_db
def test_onboard_refuses_placeholder_manifest_and_failsafe_gated_deploy(dsn):
    gh = FakeBotGH()
    gh.files["app-manifest.yml"] = "name: my-fastapi-app\n"
    with pytest.raises(roadrunner.OnboardError) as e:
        _onboard(dsn, gh, FakeRRWP())
    assert e.value.code == "manifest_placeholder"
    gh = FakeBotGH()
    gh.files[".woodpecker/deploy.yaml"] = DEPLOY_FAILSAFE
    with pytest.raises(roadrunner.OnboardError) as e:
        _onboard(dsn, gh, FakeRRWP())
    assert e.value.code == "failsafe_gated_deploy"
    # ci mode needs no deploy pipeline and starts nothing.
    gh = FakeBotGH()
    del gh.files[".woodpecker/deploy.yaml"]
    wp = FakeRRWP()
    out = _onboard(dsn, gh, wp, mode="ci")
    assert out["pipeline"] is None and wp.created == [] and out["mode"] == "ci"


DEPLOY_EC2 = """depends_on: [ci, client]
steps:
  - name: ship
    commands:
      - flock -w 1800 /tmp/robot-sim-deploy.lock bash scripts/rr-deploy.sh ship
"""
OLD_NAME = "acme-labs/robot-sim"


@needs_db
def test_graduate_roadrunner_first_repo_to_primary(dsn):
    """robot-sim: an EC2 deploy (no apps platform, so no manifest and no org secrets) in another org,
    first refused while still watched, then onboarded; its held Roadrunner-first lane retires."""
    files = {".woodpecker/ci.yaml": "steps: []\n", ".woodpecker/deploy.yaml": DEPLOY_EC2, "AGENTS.md": "`gh rr`"}
    gh, wp = FakeBotGH(admin=False, team_push=True, files=files, repo=OLD_NAME), FakeRRWP()
    wp.repo = {"id": 360, "active": True, "require_approval": "forks", "timeout": 120, "allow_pr": True}
    wp.org_secrets = set()
    store = _store(dsn)
    store.lane_set_mode(OLD_NAME, "roadrunner_first", "alice@example.com", "rr-first", T0)
    store.lane_update(OLD_NAME, fallback_since=T0, fallback_reason="no Roadrunner deploy", held=True)
    args = dict(repo=OLD_NAME, mode="primary", deploy=False, actor="github:alice-gh", now=T0 + MIN)
    watched = _settings(dsn, watch_repos=f"{OLD_NAME}=deploy.yml;ignore=")
    with pytest.raises(roadrunner.OnboardError) as e:
        roadrunner.onboard(watched, store, gh, wp, **args)
    assert e.value.status == 409 and e.value.code == "watched" and store.lane(OLD_NAME) is not None

    out = roadrunner.onboard(_settings(dsn, watch_repos=""), store, gh, wp, **args)
    steps = {x["name"]: x["status"] for x in out["steps"]}
    assert steps["team"] == "skipped" and steps["lane"] == "done" and "org_secrets" not in steps
    assert [w[:21] for w in out["warnings"]] == ["webhook not verified "]  # bot has push only, as on robot-sim
    assert out["deploy_workflows"] == "" and out["pipeline"] is None
    assert wp.patched == [] and wp.created == []  # its longer timeout stays; nothing deployed
    row = store.roadrunner_repo(OLD_NAME)
    assert row["mode"] == "primary" and row["wp_repo_id"] == 360 and row["created_by"] == "github:alice-gh"
    assert store.lane(OLD_NAME) is None
    retired = [e for e in store.events(limit=10) if e["kind"] == "lane_retired"]
    assert len(retired) == 1 and retired[0]["data"]["lane"]["held"] is True
    out = roadrunner.onboard(_settings(dsn, watch_repos=""), store, gh, wp, **{**args, "now": T0 + 2 * MIN})
    assert "lane" not in {x["name"] for x in out["steps"]}  # idempotent


NEW_NAME = "acme-research/robot-sim"
BOTH_ORGS = "acme-labs,acme-research"


class RenamedBotGH(FakeBotGH):
    """robot-sim after the org rename: the old name answers as the new one (BotGitHub.req follows the 301)."""

    def req(self, method, path, ok404=False, **kw):
        path = path.replace(f"/repos/{OLD_NAME}", f"/repos/{self.repo}")
        return super().req(method, path, ok404=ok404, **kw)


@needs_db
@pytest.mark.parametrize("asked", [NEW_NAME, OLD_NAME])
def test_renamed_primary_repo_moves_its_row_and_downgrades_to_ci(dsn, asked):
    """robot-sim becomes a docs-only umbrella: registered as acme-labs/robot-sim (primary), now
    acme-research/robot-sim (same GitHub id). Asked under either name, mode ci renames the one row
    (created_by kept), retires the primary check and the lane left on it, and the watcher ignores it."""
    s = _settings(dsn, watch_repos="", roadrunner_extra_orgs=BOTH_ORGS)
    store = _store(dsn)
    files = {".woodpecker/ci.yaml": "steps: []\n", ".woodpecker/deploy.yaml": DEPLOY_EC2, "AGENTS.md": "`gh rr`"}
    old = FakeBotGH(admin=False, team_push=True, files=files, repo=OLD_NAME)
    wp = FakeRRWP()
    wp.repo = {"id": 360, "active": True, "require_approval": "forks", "timeout": 120, "allow_pr": True}
    roadrunner.onboard(s, store, old, wp, repo=OLD_NAME, mode="primary", deploy=False, actor="github:alice-gh", now=T0)
    store.roadrunner_check(OLD_NAME, {"sha": SHA, "verdict": "missing"})
    store.first_seen(OLD_NAME, SHA, T0)
    store.lane_set_mode(OLD_NAME, "roadrunner_first", "alice@example.com", "leftover", T0)  # a stale lane

    docs = {".woodpecker/ci.yaml": "steps: []\n", "AGENTS.md": "`gh rr`"}  # no deploy pipeline any more
    gh = RenamedBotGH(admin=False, team_push=True, files=docs, repo=NEW_NAME)
    out = roadrunner.onboard(
        s, store, gh, wp, repo=asked, mode="ci", deploy=False, actor="github:someone", now=T0 + MIN
    )
    assert out["repo"] == NEW_NAME and out["mode"] == "ci" and out["pipeline"] is None
    steps = {x["name"]: x for x in out["steps"]}
    assert steps["inventory_renamed"]["detail"] == f"{OLD_NAME} → {NEW_NAME}"
    assert "primary deploy check" in steps["primary_retired"]["detail"]
    assert f"{OLD_NAME} lane (roadrunner_first)" in steps["primary_retired"]["detail"]
    rows = store.roadrunner_repos()
    assert [(r["repo"], r["mode"], r["created_by"], r["created_at"]) for r in rows] == [
        (NEW_NAME, "ci", "github:alice-gh", T0)
    ]
    assert rows[0]["updated_by"] == "github:someone" and rows[0]["last_check"] == {}
    assert store.lane(OLD_NAME) is None and store.lanes() == []
    assert store.settled_heads([(NEW_NAME, SHA)]) == {} and store.first_seen(NEW_NAME, SHA, T0 + MIN) == T0
    kinds = [e["kind"] for e in store.events(limit=20)]
    assert kinds.count("roadrunner_renamed") == 1 and "lane_retired" in kinds

    # The watcher no longer expects deploys of it: no primary check, no alert, no actuation.
    tgh, twp = FakeGH(), FakeWP()
    tgh.head = MainHead(sha=SHA, message="docs: x", files=("README.md",))
    for i in range(25):
        r = run_tick(s, store=store, gh=tgh, wp=twp, now=T0 + (2 + i) * MIN, status_fetcher=healthy)
        assert r.errors == []
    assert "main_head" not in tgh.calls and "failsafe_state" not in tgh.calls  # never read as a primary HEAD
    assert not [e for e in store.events(limit=100) if e["kind"].startswith("roadrunner_") and "deploy" in e["kind"]]
    assert twp.secret == [] and twp.created == []

    # Idempotent: a re-run renames and retires nothing more.
    out = roadrunner.onboard(s, store, gh, wp, repo=NEW_NAME, mode="ci", deploy=False, actor="x", now=T0 + 30 * MIN)
    assert not {"inventory_renamed", "primary_retired"} & {x["name"] for x in out["steps"]}
    assert len(store.roadrunner_repos()) == 1


@needs_db
def test_renamed_repo_onboarded_primary_keeps_one_row(dsn):
    """A rename on a primary re-onboard (robot-sim-core style): one row, new name, still primary."""
    s = _settings(dsn, watch_repos="", roadrunner_extra_orgs=BOTH_ORGS)
    store = _store(dsn)
    files = {".woodpecker/ci.yaml": "steps: []\n", ".woodpecker/deploy.yaml": DEPLOY_EC2, "AGENTS.md": "`gh rr`"}
    args = dict(mode="primary", deploy=False, actor="github:alice-gh")
    wp = FakeRRWP()
    roadrunner.onboard(s, store, FakeBotGH(files=files, repo=OLD_NAME), wp, repo=OLD_NAME, now=T0, **args)
    wp.repo["active"] = True
    gh = RenamedBotGH(admin=False, team_push=True, files=files, repo=NEW_NAME)
    out = roadrunner.onboard(s, store, gh, wp, repo=OLD_NAME, now=T0 + MIN, **{**args, "actor": "github:x"})
    assert out["repo"] == NEW_NAME and "primary_retired" not in {x["name"] for x in out["steps"]}
    assert [(r["repo"], r["mode"], r["created_by"]) for r in store.roadrunner_repos()] == [
        (NEW_NAME, "primary", "github:alice-gh")
    ]
    # Webhook verified at the first onboarding is still known through the renamed row.
    assert {x["name"]: x["status"] for x in out["steps"]}["webhook"] == "skipped"


@needs_db
def test_rename_merges_into_an_existing_new_name_row(dsn):
    store = _store(dsn)
    base = dict(mode="primary", branch="main", wp_repo_id=360, forge_id=4242, hook_id=None, deploy_workflows="")
    store.roadrunner_upsert({**base, "repo": OLD_NAME}, "a", T0)
    store.roadrunner_upsert({**base, "repo": NEW_NAME, "mode": "ci"}, "b", T0 + MIN)
    assert store.roadrunner_rename(OLD_NAME, NEW_NAME, "c", T0 + 2 * MIN) == "merged"
    assert [(r["repo"], r["created_by"]) for r in store.roadrunner_repos()] == [(NEW_NAME, "b")]
    assert store.roadrunner_rename(OLD_NAME, NEW_NAME, "c", T0) is None


def test_moved_repo_outside_the_onboarding_orgs_is_refused(dsn):
    gh = RenamedBotGH(admin=False, team_push=True, repo="someone-else/robot-sim")
    with pytest.raises(roadrunner.OnboardError) as e:
        roadrunner.onboard(
            _settings(dsn, roadrunner_extra_orgs=BOTH_ORGS),
            _store(dsn),
            gh,
            FakeRRWP(),
            repo=OLD_NAME,
            mode="ci",
            deploy=False,
            actor="x",
            now=T0,
        )
    assert e.value.code == "bad_repo" and "someone-else/robot-sim" in e.value.message


def test_bot_github_follows_a_rename_once_on_the_api_host():
    """GitHub answers a renamed repo's old name with 301 → /repositories/<id>/…; BotGitHub follows it once,
    only on the API host, keeping the query (no duplicated params)."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        p = req.url.path
        if p.startswith("/repos/acme-labs/robot-sim"):
            rest = p[len("/repos/acme-labs/robot-sim") :]
            q = f"?{req.url.query.decode()}" if req.url.query else ""
            return httpx.Response(301, headers={"location": f"https://api.github.com/repositories/4242{rest}{q}"})
        if p == "/repositories/4242":
            return httpx.Response(200, json={"id": 4242, "full_name": NEW_NAME})
        if p == "/repositories/4242/contents/x":
            return httpx.Response(200, json={"type": "file", "content": _b64("hi")})
        if p.startswith("/repos/acme-org/away"):
            return httpx.Response(301, headers={"location": "https://evil.example/repositories/1"})
        return httpx.Response(404, json={"message": "Not Found"})

    gh = roadrunner.BotGitHub("https://api.github.com", "tok")
    gh._http = httpx.Client(transport=httpx.MockTransport(handler))
    assert gh.req("GET", f"/repos/{OLD_NAME}")["full_name"] == NEW_NAME
    assert gh.file(OLD_NAME, "x", "main") == "hi"
    assert seen[-1] == "https://api.github.com/repositories/4242/contents/x?ref=main"
    with pytest.raises(roadrunner.BotGitHubError) as e:
        gh.req("GET", "/repos/acme-org/away")
    assert e.value.status == 301 and not any("evil" in u for u in seen)


@needs_db
def test_onboard_warns_without_agent_note(dsn):
    gh = FakeBotGH()
    del gh.files["CLAUDE.md"]
    out = _onboard(dsn, gh, FakeRRWP())
    assert any("CLAUDE.md nor AGENTS.md" in w for w in out["warnings"])
    gh = FakeBotGH()
    del gh.files["CLAUDE.md"]
    gh.files["AGENTS.md"] = "Builds: `gh rr watch`.\n"
    out = _onboard(dsn, gh, FakeRRWP(), now=T0 + MIN)
    assert out["warnings"] == []


@needs_db
def test_onboard_reports_missing_org_secrets(dsn):
    wp = FakeRRWP()
    wp.org_secrets = {"provisioning_api_key"}
    out = _onboard(dsn, FakeBotGH(), wp)
    assert any("gh_failsafe_app_key" in w for w in out["warnings"])


@needs_db
def test_offboard_owner_or_admin_only(dsn):
    gh, wp = FakeBotGH(), FakeRRWP()
    _onboard(dsn, gh, wp)
    s, st = _settings(dsn), _store(dsn)
    with pytest.raises(roadrunner.OnboardError) as e:
        roadrunner.offboard(s, st, wp, repo=REPO, actor="bob@example.com", now=T0)
    assert e.value.status == 403
    gh.direct = gh.admin = True  # the teardown grant (Woodpecker needs it to remove the webhook)
    out = roadrunner.offboard(s, st, wp, repo=REPO, actor="alice@example.com", now=T0, gh=gh)
    assert wp.repo["active"] is False and st.roadrunner_repos() == [] and out["steps"][-1]["name"] == "inventory"
    assert not gh.direct  # dropped, so the next tick can't auto-onboard the repo again
    assert roadrunner.auto_onboard(s, st, gh, wp, T0 + MIN) == [] and st.roadrunner_repos() == []


@needs_db
def test_regrant_on_registered_repo_reverifies_without_deploying(dsn):
    gh, wp = FakeBotGH(), FakeRRWP()
    _onboard(dsn, gh, wp)
    s, st = _settings(dsn), _store(dsn)
    created = list(wp.created)
    gh.direct = gh.admin = True
    out = roadrunner.auto_onboard(s, st, gh, wp, T0 + MIN)
    assert out[0]["pipeline"] is None and wp.created == created and not gh.direct
    assert st.roadrunner_repo(REPO)["created_by"] == "alice@example.com"


# --------------------------------------------------------------------------- watcher


@needs_db
def test_primary_repo_in_the_tick_alerts_once_and_never_actuates(dsn):
    s = _settings(dsn, watch_repos="")  # no GitHub Actions-primary repos at all
    store = _store(dsn)
    roadrunner.onboard(
        s, store, FakeBotGH(), FakeRRWP(), repo=REPO, mode="primary", deploy=False, actor="alice@example.com", now=T0
    )
    gh, wp = FakeGH(), FakeWP()
    gh.head = MainHead(sha=SHA, message="feat: x", files=("a.py",))
    for i in range(25):  # HEAD gets no deploy at all
        r = run_tick(s, store=store, gh=gh, wp=wp, now=T0 + i * MIN, status_fetcher=healthy)
        assert r.errors == [] and not r.tripped and not r.effective
    assert wp.secret == [] and wp.created == []  # no switch, no hand-off
    kinds = [e["kind"] for e in store.events(limit=50)]
    assert kinds.count("roadrunner_missing_deploy") == 1
    assert store.roadrunner_repo(REPO)["last_check"]["verdict"] == "missing"

    # Roadrunner deploys it → settled; later ticks only read the sha (GraphQL).
    gh.status[SHA] = "success"
    run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 26 * MIN, status_fetcher=healthy)
    assert store.roadrunner_repo(REPO)["last_check"]["verdict"] == "deployed"
    gh.calls.clear()
    run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 27 * MIN, status_fetcher=healthy)
    assert set(gh.calls) == {"main_shas"}  # no per-repo REST reads for a settled HEAD

    # A failed deploy of the next commit alerts once, at once.
    nxt = "b" * 40
    gh.head = MainHead(sha=nxt, message="fix: y", files=("a.py",))
    gh.status[nxt] = "failure"
    for i in range(3):
        run_tick(s, store=store, gh=gh, wp=wp, now=T0 + (28 + i) * MIN, status_fetcher=healthy)
    assert [e["kind"] for e in store.events(limit=50)].count("roadrunner_deploy_failed") == 1


@needs_db
def test_primary_long_pipeline_is_not_a_missing_deploy(dsn):
    """A repo whose CI outlasts the thresholds (robot-sim: ~75 min) waits while its pipeline runs."""
    s = _settings(dsn, watch_repos="")
    store = _store(dsn)
    roadrunner.onboard(
        s, store, FakeBotGH(), FakeRRWP(), repo=REPO, mode="primary", deploy=False, actor="alice@example.com", now=T0
    )
    store.prune = lambda *a, **k: None  # T0 is in the past: the hourly prune would forget the HEAD's first sighting
    gh, wp = FakeGH(), FakeWP()
    gh.head = MainHead(sha=SHA, message="feat: x", files=("a.py",))
    wp.pipes = [{"commit": SHA, "status": "running", "number": 7}]
    for i in range(80):
        if i == 70:
            gh.status[SHA] = "pending"  # the deploy step started: still not stuck while the pipeline runs
        run_tick(s, store=store, gh=gh, wp=wp, now=T0 + i * MIN, status_fetcher=healthy)
    kinds = [e["kind"] for e in store.events(limit=100)]
    assert "roadrunner_missing_deploy" not in kinds and "roadrunner_deploy_stuck" not in kinds
    assert store.roadrunner_repo(REPO)["last_check"]["verdict"] == "deploying"
    wp.pipes = [{"commit": SHA, "status": "failure", "number": 7}]  # it ended without a deploy result
    run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 81 * MIN, status_fetcher=healthy)
    assert [e["kind"] for e in store.events(limit=100)].count("roadrunner_deploy_stuck") == 1


@needs_db
def test_primary_emergency_gha_deploy_counts(dsn):
    s = _settings(dsn, watch_repos="")
    store = _store(dsn)
    roadrunner.onboard(
        s, store, FakeBotGH(), FakeRRWP(), repo=REPO, mode="primary", deploy=False, actor="alice@example.com", now=T0
    )
    gh = FakeGH()
    gh.head = MainHead(sha=SHA, message="feat: x", files=("a.py",))
    gh.runs = [
        Run(id=9, head_sha=SHA, status="completed", conclusion="success", created_at=T0, event="workflow_dispatch")
    ]
    for i in range(22):
        run_tick(s, store=store, gh=gh, wp=FakeWP(), now=T0 + i * MIN, status_fetcher=healthy)
    assert "roadrunner_missing_deploy" not in [e["kind"] for e in store.events(limit=50)]
    assert store.roadrunner_repo(REPO)["last_check"]["verdict"] == "deployed_gha"


def test_api_needs_sso(client):
    assert client.post("/api/roadrunner/repos", json={"repo": REPO}).status_code == 401
    assert client.delete(f"/api/roadrunner/repos/{REPO}").status_code == 401


def test_api_unconfigured(auth_client, monkeypatch):
    monkeypatch.setattr(rr_router, "get_settings", lambda: Settings(environment="development", app_env="local"))
    r = auth_client.post("/api/roadrunner/repos", json={"repo": REPO})
    assert r.status_code == 503
    assert auth_client.get("/api/roadrunner/repos").json() == []


# --------------------------------------------------------------------------- auto-onboarding


@needs_db
def test_admin_grant_is_the_request(dsn, monkeypatch):
    s = _settings(dsn, watch_repos="", github_bot_token="t")
    store = _store(dsn)
    gh, wp = FakeBotGH(), FakeRRWP()
    monkeypatch.setattr(roadrunner, "BotGitHub", lambda *a, **k: gh)
    r = run_tick(s, store=store, gh=FakeGH(), wp=wp, now=T0, status_fetcher=healthy)
    assert r.errors == [] and r.actions == [f"{REPO}: onboarded on Roadrunner (primary)"]
    row = store.roadrunner_repo(REPO)
    assert row["mode"] == "primary" and row["created_by"] == "auto:admin-grant"
    assert not gh.direct and gh.team_push and wp.created == ["main"]
    # The grant is gone, so the next tick has nothing to do.
    r = run_tick(s, store=store, gh=FakeGH(), wp=wp, now=T0 + MIN, status_fetcher=healthy)
    assert r.actions == [] and wp.activated == [4242] and wp.created == ["main"]


@needs_db
def test_auto_onboard_modes_and_refusals(dsn):
    s, store = _settings(dsn), _store(dsn)
    gh = FakeBotGH()
    gh.template = True
    assert roadrunner.auto_mode(gh, REPO) == "ci"
    out = roadrunner.auto_onboard(s, store, gh, FakeRRWP(), T0)
    assert out[0]["mode"] == "ci" and out[0]["pipeline"] is None
    store.roadrunner_delete(REPO)

    gh = FakeBotGH()
    gh.files[".woodpecker/deploy.yaml"] = DEPLOY_FAILSAFE  # GitHub Actions-primary repo: never switched here
    wp = FakeRRWP()
    assert roadrunner.auto_onboard(s, store, gh, wp, T0) == [] and wp.activated == [] and gh.direct
    gh = FakeBotGH()
    gh.files["app-manifest.yml"] = "name: my-app\n"  # a fresh app, not named yet: waiting, not failing
    for i in range(3):  # retried every tick, logged once an hour
        assert roadrunner.auto_onboard(s, store, gh, FakeRRWP(), T0 + i * MIN) == []
    kinds = [e["kind"] for e in store.events(limit=20)]
    assert kinds.count("roadrunner_auto_waiting") == 1 and kinds.count("roadrunner_auto_skipped") == 1
    assert "roadrunner_auto_failed" not in kinds
    del gh.files["app-manifest.yml"]  # a real refusal
    for i in range(3):
        assert roadrunner.auto_onboard(s, store, gh, FakeRRWP(), T0 + (3 + i) * MIN) == []
    kinds = [e["kind"] for e in store.events(limit=20)]
    assert kinds.count("roadrunner_auto_failed") == 1 and kinds.count("roadrunner_auto_waiting") == 1
    gh.files["app-manifest.yml"] = "name: my-app\n"
    roadrunner.auto_onboard(s, store, gh, FakeRRWP(), T0 + 61 * MIN)  # an hour on: logged again
    kinds = [e["kind"] for e in store.events(limit=20)]
    assert kinds.count("roadrunner_auto_waiting") == 2 and kinds.count("roadrunner_auto_failed") == 1


@needs_db
def test_template_repo_cannot_be_primary(dsn):
    gh = FakeBotGH()
    gh.template = True
    with pytest.raises(roadrunner.OnboardError) as e:
        _onboard(dsn, gh, FakeRRWP())
    assert e.value.code == "template_repo"


# --------------------------------------------------------------------------- auto-onboarding: many grants


class MultiBotGH:
    """Several FakeBotGH repos behind one bot token; /user/repos lists every direct grant."""

    def __init__(self, fakes: list[FakeBotGH]):
        self.fakes = {f.repo: f for f in fakes}
        self.order = [f.repo for f in fakes]  # GitHub's sort=updated order
        self.calls: list[str] = []
        self.broken: set[str] = set()

    def close(self):
        pass

    def _fake(self, path: str) -> FakeBotGH:
        for name, f in self.fakes.items():
            if path == f"/repos/{name}" or path.startswith(f"/repos/{name}/") or path.endswith(f"/repos/{name}"):
                return f
        raise AssertionError(f"no repo for {path}")

    def file(self, repo, path, ref):
        self.calls.append(f"FILE {repo} {path}")
        return self.fakes[repo].file(repo, path, ref)

    def req(self, method, path, ok404=False, **kw):
        if path == "/user/repos":
            if kw["params"].get("page", 1) > 1:
                return []
            rows = [
                {"full_name": n, "owner": {"login": "acme-org"}, "permissions": {"admin": self.fakes[n].direct}}
                for n in self.order
            ]
            return rows
        f = self._fake(path)
        self.calls.append(f"{method} {path}")
        if f.repo in self.broken:
            raise roadrunner.BotGitHubError(f"{method} {path}: HTTP 502", 502)
        return f.req(method, path, ok404=ok404, **kw)

    def repos_read(self) -> set[str]:
        return {n for n in self.fakes if any(f" /repos/{n}" in c or f" {n} " in c for c in self.calls)}


class MultiRRWP(FakeRRWP):
    """Woodpecker with one repo row per GitHub repo."""

    def __init__(self, forge_names: dict[int, str]):
        super().__init__()
        self.forge_names = forge_names
        self.repos: dict[str, dict] = {}

    def lookup(self, full):
        return self.repos.get(full)

    def activate(self, forge_id):
        self.activated.append(forge_id)
        r = {"id": 300 + len(self.repos), "active": True, "require_approval": "forks", "timeout": 60, "allow_pr": True}
        self.repos[self.forge_names[forge_id]] = r
        return r

    def _by_id(self, repo_id):
        return next(r for r in self.repos.values() if r["id"] == repo_id)

    def chown(self, repo_id):
        return self._by_id(repo_id)

    def patch_repo(self, repo_id, body):
        self._by_id(repo_id).update(body)
        return self._by_id(repo_id)


def _many(n: int, ready: set[int] = frozenset()) -> tuple[MultiBotGH, MultiRRWP]:
    fakes = []
    for i in range(n):
        f = FakeBotGH(repo=f"acme-org/app-{i:02d}", forge_id=5000 + i)
        if i not in ready:
            f.files["app-manifest.yml"] = "name: my-app\n"
        fakes.append(f)
    return MultiBotGH(fakes), MultiRRWP({f.forge_id: f.repo for f in fakes})


def _ready(gh: MultiBotGH, name: str) -> None:
    gh.fakes[name].files["app-manifest.yml"] = f"name: {name.split('/')[1]}\n"


@needs_db
def test_waiting_repos_never_starve_a_ready_one(dsn):
    """Five unnamed apps ahead of a ready one in GitHub's order: the old [:2] never reached it."""
    s, store = _settings(dsn), _store(dsn)
    gh, wp = _many(6, ready={5})
    onboarded = []
    for i in range(3):
        onboarded += [o["repo"] for o in roadrunner.auto_onboard(s, store, gh, wp, T0 + i * MIN)]
        if onboarded:
            break
    assert onboarded == ["acme-org/app-05"] and i <= 1
    assert not gh.fakes["acme-org/app-05"].direct and wp.activated == [5005]


@needs_db
def test_a_waiting_repo_that_becomes_ready_is_reached_round_robin(dsn):
    s, store = _settings(dsn), _store(dsn)
    n = 9
    gh, wp = _many(n)
    t = T0
    for _ in range(4):  # every repo tried and logged as waiting
        assert roadrunner.auto_onboard(s, store, gh, wp, t) == []
        t += MIN
    assert len(store.event_repos(roadrunner.AUTO_EVENT_KINDS, T0)) == n
    assert wp.activated == []
    # Name the apps one at a time, in every position of the rotation: each is onboarded
    # within ceil(waiting / scan) ticks, however many others keep waiting.
    for k in reversed(range(n)):
        name = f"acme-org/app-{k:02d}"
        _ready(gh, name)
        waiting = sum(f.direct for f in gh.fakes.values())
        bound = -(-waiting // roadrunner.AUTO_SCAN)
        for tick in range(1, bound + 1):
            out = roadrunner.auto_onboard(s, store, gh, wp, t)
            t += MIN
            if out:
                break
        assert [o["repo"] for o in out] == [name], (name, tick, bound)
    kinds = [e["kind"] for e in store.events(limit=200)]
    assert "roadrunner_auto_failed" not in kinds and kinds.count("roadrunner_onboarded") == n


@needs_db
def test_auto_onboard_per_tick_bounds(dsn):
    s, store = _settings(dsn), _store(dsn)
    gh, wp = _many(6, ready=set(range(6)))
    out = roadrunner.auto_onboard(s, store, gh, wp, T0)
    assert len(out) == roadrunner.AUTO_LIMIT == 2 and len(wp.activated) == 2
    assert len(gh.repos_read()) == 2  # stops reading once the onboard limit is reached

    gh, wp = _many(10)  # all waiting
    for i in range(3):
        gh.calls.clear()
        assert roadrunner.auto_onboard(s, store, gh, wp, T0 + (i + 1) * MIN) == []
        assert len(gh.repos_read()) == roadrunner.AUTO_SCAN and wp.activated == []


@needs_db
def test_one_repos_upstream_error_does_not_stop_the_others(dsn):
    s, store = _settings(dsn), _store(dsn)
    gh, wp = _many(2, ready={1})
    gh.broken.add("acme-org/app-00")
    errors: list[str] = []
    out = roadrunner.auto_onboard(s, store, gh, wp, T0, errors=errors)
    assert [o["repo"] for o in out] == ["acme-org/app-01"]
    assert len(errors) == 1 and "app-00" in errors[0]
    ev = store.events(kinds=["roadrunner_auto_failed"])
    assert [e["repo"] for e in ev] == ["acme-org/app-00"]


def test_pending_grants_pages_through():
    class Paged:
        def __init__(self):
            self.pages = []

        def req(self, method, path, **kw):
            page = kw["params"]["page"]
            self.pages.append(page)
            rows = [
                {"full_name": f"acme-org/old-{page}-{i}", "owner": {"login": "acme-org"}, "permissions": {}}
                for i in range(100)
            ]
            if page == 2:
                admin = {"admin": True}
                rows = rows[:30] + [
                    {"full_name": "acme-org/granted", "owner": {"login": "acme-org"}, "permissions": admin},
                    {
                        "full_name": "acme-org/gone",
                        "owner": {"login": "acme-org"},
                        "archived": True,
                        "permissions": admin,
                    },
                    {"full_name": "other/x", "owner": {"login": "other"}, "permissions": admin},
                ]
            return rows

    gh = Paged()
    assert roadrunner.pending_grants(gh, _settings()) == ["acme-org/granted"] and gh.pages == [1, 2]

    class Endless(Paged):
        def req(self, method, path, **kw):
            self.pages.append(kw["params"]["page"])
            return [{"full_name": "x/y", "owner": {"login": "x"}, "permissions": {}}] * 100

    gh = Endless()
    assert roadrunner.pending_grants(gh, _settings()) == [] and len(gh.pages) == roadrunner.GRANT_PAGES

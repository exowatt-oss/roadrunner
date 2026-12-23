"""GitHub App / Woodpecker clients against an in-process fake API (httpx MockTransport).

Covers what the multi-repo watcher needs: per-owner installations from one App
key, deploy runs merged across several workflows without PR runs, the
hosted-runner filter of the stuck-queue probe, and creating the Woodpecker
switch for a newly onboarded repo.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import Settings
from app.watcher.rules import RepoConfig, Run, parse_watch_repos
from app.watcher.sources import GitHubApp, GitHubError, Woodpecker, ghost_runs, now_utc
from app.watcher.tick import repo_configs


@pytest.fixture(scope="module")
def pem() -> str:
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def iso(delta: timedelta) -> str:
    return (now_utc() - delta).isoformat().replace("+00:00", "Z")


def run(i: int, sha: str, event: str = "push", status: str = "completed", age=timedelta(minutes=5), path="x"):
    return {
        "id": i,
        "head_sha": sha,
        "status": status,
        "conclusion": "success" if status == "completed" else None,
        "event": event,
        "run_attempt": 1,
        "created_at": iso(age),
        "path": path,
        "html_url": f"https://github.com/r/{i}",
    }


class FakeGitHub:
    def __init__(self):
        self.calls: list[str] = []
        self.installations = {"acme-apps": 168556923, "acme-org": 168650303}
        self.minted: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        p = req.url.path
        self.calls.append(f"{req.method} {p}")
        auth = req.headers.get("authorization", "")
        if p.endswith("/installation"):
            assert auth.startswith("Bearer ey"), "installation lookup must use the App JWT"
            owner = p.split("/")[2].lower()
            if owner not in self.installations or p.split("/")[3] == "not-installed":
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"id": self.installations[owner]})
        if p.startswith("/app/installations/") and p.endswith("/access_tokens"):
            inst = p.split("/")[3]
            self.minted.append(inst)
            return httpx.Response(201, json={"token": f"ghs_{inst}", "expires_at": iso(-timedelta(hours=1))})
        owner = p.split("/")[2].lower()
        want = f"Bearer ghs_{self.installations.get(owner)}"
        if auth != want:
            return httpx.Response(401, json={"message": f"wrong installation token {auth} for {owner}"})
        if p == "/repos/acme-apps/agent-core/actions/workflows/deploy.yml/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        run(3, "pr", event="pull_request", status="in_progress", age=timedelta(minutes=1)),
                        run(1, "a", age=timedelta(minutes=30)),
                    ]
                },
            )
        if p == "/repos/acme-apps/agent-core/actions/workflows/legacy.yml/runs":
            return httpx.Response(200, json={"workflow_runs": [run(2, "b", event="workflow_dispatch")]})
        if p == "/repos/acme-org/inventory-management/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        run(10, "c", status="queued", age=timedelta(minutes=40)),  # self-hosted backlog
                        run(11, "d", status="queued", age=timedelta(minutes=40)),  # hosted, stuck
                        run(12, "e", status="queued", age=timedelta(minutes=2)),  # young: not checked
                        run(13, "f", status="queued", age=timedelta(minutes=40)),  # no jobs yet
                    ]
                },
            )
        if p.endswith("/runs/10/jobs"):
            return httpx.Response(200, json={"jobs": [{"status": "queued", "labels": ["self-hosted", "app-deploy"]}]})
        if p.endswith("/runs/11/jobs"):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {"status": "completed", "labels": ["self-hosted", "docker"]},
                        {"status": "queued", "labels": ["ubuntu-latest"]},
                    ]
                },
            )
        if p.endswith("/runs/13/jobs"):
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(404, json={"message": f"no fake for {p}"})


def app_with(fake: FakeGitHub, pem: str) -> GitHubApp:
    gh = GitHubApp("https://api.github.test", "5212390", "", pem)
    gh._http = httpx.Client(transport=httpx.MockTransport(fake))
    return gh


def test_one_key_serves_both_orgs_with_per_owner_installations(pem):
    fake = FakeGitHub()
    gh = app_with(fake, pem)
    ems = RepoConfig(repo="acme-apps/agent-core", deploy_workflows=("deploy.yml", "legacy.yml"))
    labs = RepoConfig(repo="acme-org/inventory-management", deploy_workflows=("deploy-app.yml",))
    gh.deploy_runs(ems)
    gh.queued_runs(labs)
    gh.deploy_runs(ems)
    assert sorted(set(fake.minted)) == ["168556923", "168650303"]
    assert fake.minted.count("168556923") == 1, "tokens are cached per installation"
    lookups = [c for c in fake.calls if c.endswith("/installation")]
    assert len(lookups) == 2, "one installation lookup per owner"
    with pytest.raises(GitHubError, match="not installed"):
        gh.deploy_runs(RepoConfig(repo="Other-Org/not-installed", deploy_workflows=("x.yml",)))
    # Same org, repo outside the installation's selected repos: the API call fails loudly.
    with pytest.raises(GitHubError, match="HTTP 404"):
        gh.deploy_runs(RepoConfig(repo="acme-org/not-installed", deploy_workflows=("x.yml",)))


def test_deploy_runs_merge_workflows_and_drop_pull_request_runs(pem):
    gh = app_with(FakeGitHub(), pem)
    rc = RepoConfig(repo="acme-apps/agent-core", deploy_workflows=("deploy.yml", "legacy.yml"))
    runs = gh.deploy_runs(rc)
    assert [r.id for r in runs] == [2, 1], "newest first, the in-progress PR synth run is not a deploy"


def test_stuck_queue_ignores_self_hosted_backlogs(pem):
    gh = app_with(FakeGitHub(), pem)
    rc = RepoConfig(repo="acme-org/inventory-management", deploy_workflows=("deploy-app.yml",))
    ids = [r.id for r in gh.queued_runs(rc, hosted_check_after=timedelta(minutes=15))]
    assert ids == [11, 12, 13]
    assert [r.id for r in gh.queued_runs(rc)] == [10, 11, 12, 13], "no filter without a threshold"


def test_parse_watch_repos():
    rcs = parse_watch_repos(
        "acme-apps/web-app=ecr-image.yml, acme-org/inventory-sync=deploy-prod-v2.yml ,"
        "acme-apps/agent-core=deploy.yml|other.yaml,acme-org/old"
    )
    assert [(r.repo, r.deploy_workflows) for r in rcs] == [
        ("acme-apps/web-app", ("ecr-image.yml",)),
        ("acme-org/inventory-sync", ("deploy-prod-v2.yml",)),
        ("acme-apps/agent-core", ("deploy.yml", "other.yaml")),
        ("acme-org/old", ("ecr-image.yml",)),
    ]
    assert rcs[2].deploy_workflow == "deploy.yml | other.yaml"
    for bad in ("nope=x.yml", "a/b=x.txt", "a/b=x.yml,a/B=y.yml", "a/b/c=x.yml", "a/b=.github/workflows/x.yml"):
        with pytest.raises(ValueError):
            parse_watch_repos(bad)
    errors: list[str] = []
    ok = parse_watch_repos("acme-apps/web-app=ecr-image.yml,broken=x.yml", errors)
    assert [r.repo for r in ok] == ["acme-apps/web-app"] and len(errors) == 1


def test_default_watch_repos_is_unchanged():
    s = Settings(environment="development", app_env="local")
    assert [(r.repo, r.deploy_workflows) for r in repo_configs(s)] == [("acme-apps/web-app", ("ecr-image.yml",))]


def test_woodpecker_creates_the_switch_for_a_new_repo():
    seen: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content or b"{}")
        seen.append((req.method, req.url.path, body))
        if req.method == "PATCH" and req.url.path == "/api/repos/7/secrets/ci_failsafe_deploy":
            return httpx.Response(404, text="secret not found")
        if req.method == "POST" and req.url.path == "/api/repos/7/secrets":
            return httpx.Response(200, json={"id": 1})
        if req.method == "PATCH" and req.url.path == "/api/repos/1/secrets/ci_failsafe_deploy":
            return httpx.Response(200, json={"id": 2})
        return httpx.Response(500)

    wp = Woodpecker("https://ci.test", "t")
    wp._http = httpx.Client(transport=httpx.MockTransport(handler))
    wp.set_secret(1, "off")
    assert [s[0] for s in seen] == ["PATCH"], "existing switch: one PATCH"
    wp.set_secret(7, "off")
    assert seen[-1] == (
        "POST",
        "/api/repos/7/secrets",
        {"name": "ci_failsafe_deploy", "value": "off", "events": ["push", "manual"]},
    )


def test_main_shas_one_graphql_query_per_owner(pem):
    """Settled HEADs are read with one GraphQL query per owner instead of one REST
    commits call per repo; repos GraphQL cannot resolve are left to the REST path."""
    fake = FakeGitHub()
    queries: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path != "/graphql":
            return fake(req)
        q = json.loads(req.content)["query"]
        queries.append((req.headers["authorization"], q))
        if "acme-apps" in q:
            return httpx.Response(200, json={"data": {"r0": {"ref": {"target": {"oid": "e" * 40}}}}})
        return httpx.Response(
            200,
            json={
                "data": {"r0": {"ref": {"target": {"oid": "a" * 40}}}, "r1": None, "r2": {"ref": None}},
                "errors": [{"type": "NOT_FOUND", "path": ["r1"]}],
            },
        )

    gh = GitHubApp("https://api.github.test", "5212390", "", pem)
    gh._http = httpx.Client(transport=httpx.MockTransport(handler))
    rcs = parse_watch_repos(
        "acme-org/kiosk=deploy-app.yml,acme-apps/web-app=ecr-image.yml,"
        "acme-org/gone=deploy-app.yml,acme-org/empty=deploy-app.yml"
    )
    assert gh.main_shas(rcs) == {"acme-org/kiosk": "a" * 40, "acme-apps/web-app": "e" * 40}
    assert len(queries) == 2
    auths = {q.split("(")[1].split(",")[0]: a for a, q in queries}
    assert auths == {'owner: "acme-org"': "Bearer ghs_168650303", 'owner: "acme-apps"': "Bearer ghs_168556923"}
    assert 'ref(qualifiedName: "refs/heads/main")' in queries[0][1]


def test_renamed_repo_is_followed_for_reads_and_writes(pem):
    """GitHub answers a renamed repo's old name with 301 (GET) / 307 (other methods) to
    /repositories/{id}/…: resolve the canonical name once, retry there, remember it."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        seen.append(f"{req.method} {p}")
        if p == "/repos/acme-org/finance-app/installation":
            return httpx.Response(301, headers={"location": "https://api.github.com/repositories/42/installation"})
        if p == "/repositories/42/installation":
            return httpx.Response(200, json={"id": 168650303})
        if p.startswith("/app/installations/"):
            return httpx.Response(201, json={"token": "ghs_x", "expires_at": iso(-timedelta(hours=1))})
        if p.startswith("/repos/acme-org/finance-app/"):
            loc = "https://api.github.com/repositories/42/" + p.split("/", 4)[4]
            return httpx.Response(301 if req.method == "GET" else 307, headers={"location": loc})
        if p == "/repositories/42":
            return httpx.Response(200, json={"full_name": "acme-org/pulse-app"})
        if p == "/repos/acme-org/pulse-app/actions/workflows/deploy-app.yml":
            return httpx.Response(200, json={"state": "disabled_manually"})
        if p.startswith("/repos/acme-org/pulse-app/"):
            return httpx.Response(204)
        if p == "/graphql":
            q = json.loads(req.content)["query"]
            name = "acme-org/pulse-app" if '"pulse-app"' in q or '"kiosk2"' in q else None
            node = {"nameWithOwner": name, "ref": {"target": {"oid": "a" * 40}}} if name else None
            return httpx.Response(200, json={"data": {"r0": node}})
        return httpx.Response(404)

    gh = GitHubApp("https://api.github.test", "5212390", "", pem)
    gh._http = httpx.Client(transport=httpx.MockTransport(handler))
    rc = RepoConfig(repo="acme-org/finance-app", deploy_workflows=("deploy-app.yml",))
    assert gh.workflow_state(rc, "deploy-app.yml") == "disabled_manually"
    assert gh.renames == {"acme-org/finance-app": "acme-org/pulse-app"}
    gh.set_workflow(rc, "deploy-app.yml", enabled=True)
    gh.cancel(rc, 9)
    assert seen.count("GET /repositories/42") == 1
    assert "PUT /repos/acme-org/pulse-app/actions/workflows/deploy-app.yml/enable" in seen
    assert "POST /repos/acme-org/pulse-app/actions/runs/9/cancel" in seen
    assert not any(s.startswith(("PUT /repos/acme-org/finance-app", "POST /repos/acme-org/finance-app")) for s in seen)
    # GraphQL queries the canonical name; one that follows a rename itself is learned too.
    assert gh.main_shas([rc]) == {"acme-org/finance-app": "a" * 40}
    other = RepoConfig(repo="acme-org/kiosk2", deploy_workflows=("deploy-app.yml",))
    assert gh.main_shas([other]) == {"acme-org/kiosk2": "a" * 40}
    assert gh.renames["acme-org/kiosk2"] == "acme-org/pulse-app"


def test_workflow_state_of_a_missing_file_is_not_found(pem):
    fake = FakeGitHub()
    gh = app_with(fake, pem)
    rc = RepoConfig(repo="acme-org/inventory-management", deploy_workflows=("nope.yml",))
    assert gh.workflow_state(rc, "nope.yml") == "not_found"


@pytest.mark.parametrize(
    "deploy,verify,expected",
    [
        ("success", "success", True),
        ("skipped", "skipped", False),
        ("success", "failure", False),
        ("success", "skipped", False),
    ],
)
def test_chained_deploy_wrapper_success_requires_actual_jobs(pem, deploy, verify, expected):
    api = FakeGitHub()
    rc = RepoConfig(
        repo="acme-org/network-service",
        deploy_workflows=("deploy-app.yml",),
        after=("tests.yml", "quality.yml", "security-scan.yml"),
    )
    raw = run(101, "a" * 40, path=".github/workflows/deploy-app.yml")
    raw["head_branch"] = "main"

    def transport(req):
        if req.url.path.endswith("/actions/runs/101/jobs"):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "name": "Require green gates for exact commit",
                            "status": "completed",
                            "conclusion": "success",
                        },
                        {"name": "deploy / deploy", "status": "completed", "conclusion": deploy},
                        {"name": "deploy / verify", "status": "completed", "conclusion": verify},
                    ]
                },
            )
        return api(req)

    gh = app_with(transport, pem)
    try:
        assert gh.deployment_succeeded(rc, gh._run(raw)) is expected
        raw["head_branch"] = "other"
        assert gh.deployment_succeeded(rc, gh._run(raw)) is False
    finally:
        gh.close()


def test_ghost_runs_reads_jobs_only_for_old_queued_runs_and_fails_closed(pem):
    seen: list[tuple[str, dict]] = []
    counts = {21: {"total_count": 0, "jobs": []}, 22: {"total_count": 1, "jobs": [{}]}, 23: {"jobs": []}}

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p.endswith("/installation"):
            return httpx.Response(200, json={"id": 1})
        if p.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_1", "expires_at": iso(-timedelta(hours=1))})
        rid = int(p.split("/")[-2])
        seen.append((p, dict(req.url.params)))
        if rid == 24:
            return httpx.Response(502, json={"message": "bad gateway"})
        return httpx.Response(200, json=counts[rid])

    gh = GitHubApp("https://api.github.test", "5212390", "", pem)
    gh._http = httpx.Client(transport=httpx.MockTransport(handler))
    rc = RepoConfig(repo="acme-org/DOCS", deploy_workflows=("deploy-app.yml",))
    now = now_utc()
    old, young = now - timedelta(minutes=20), now - timedelta(minutes=5)

    def r(i, status="queued", at=old):
        return Run(id=i, head_sha="a" * 40, status=status, conclusion=None, created_at=at)

    runs = [r(20, "in_progress"), r(21), r(22), r(23), r(24), r(25, at=young)]
    assert ghost_runs(gh, rc, runs, now, timedelta(minutes=15)) == {21}
    assert sorted(int(p.split("/")[-2]) for p, _ in seen) == [21, 22, 23, 24], "young / running: no jobs read"
    assert seen[0][1] == {"filter": "all", "per_page": "1"}
    assert ghost_runs(object(), rc, runs, now, timedelta(minutes=15)) == frozenset()

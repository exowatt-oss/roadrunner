"""Woodpecker configuration extension (app.wpconfig): PR pipelines run the base branch's config.

The signature fixture was produced by github.com/yaronf/httpsign v0.5.2 configured exactly like the
Woodpecker 3.18.1 server's extension client (server/services/utils/http.go), so the verifier is
checked against the real wire format, not against itself.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_public_key
from fastapi.testclient import TestClient

from app import wpconfig
from app.github_reader import GitHubError

VEC = json.loads((Path(__file__).parent / "fixtures" / "wpconfig" / "woodpecker-3.18.1-signed.json").read_text())


def _vec_headers() -> dict[str, str]:
    return {k.lower(): v[0] for k, v in VEC["headers"].items()}


def _created(h: dict[str, str]) -> int:
    return int(h["signature-input"].split("created=")[1].split(";")[0])


def test_verifies_a_real_woodpecker_signature():
    h = _vec_headers()
    key = load_pem_public_key(VEC["public_key_pem"].encode())
    wpconfig.verify_signature(path=VEC["path"], headers=h, body=VEC["body"].encode(), public_key=key, now=_created(h))


@pytest.mark.parametrize(
    ("mutate", "err"),
    [
        (lambda p, h, b, n: (p, h, b + b" ", n), "Content-Digest does not match"),
        (lambda p, h, b, n: (p.replace("x=1", "x=2"), h, b, n), "bad signature"),
        (lambda p, h, b, n: (p, h, b, n + 3600), "stale"),
        (lambda p, h, b, n: (p, {k: v for k, v in h.items() if k != "signature"}, b, n), "unsigned"),
        (
            lambda p, h, b, n: (
                p,
                {**h, "signature-input": h["signature-input"].replace(' "content-digest"', "")},
                b,
                n,
            ),
            "exactly",
        ),
        (
            lambda p, h, b, n: (p, {**h, "content-digest": "md5=:AAAA:"}, b, n),
            "sha-256/sha-512",
        ),
    ],
)
def test_rejects_tampered_or_stale_requests(mutate, err):
    h = _vec_headers()
    key = load_pem_public_key(VEC["public_key_pem"].encode())
    path, h, body, now = mutate(VEC["path"], h, VEC["body"].encode(), _created(h))
    with pytest.raises(wpconfig.SignatureError, match=err):
        wpconfig.verify_signature(path=path, headers=h, body=body, public_key=key, now=now)


def test_rejects_another_key():
    h = _vec_headers()
    other = Ed25519PrivateKey.generate().public_key()
    with pytest.raises(wpconfig.SignatureError, match="bad signature"):
        wpconfig.verify_signature(
            path=VEC["path"], headers=h, body=VEC["body"].encode(), public_key=other, now=_created(h)
        )


# ------------------------------------------------------------------ decide()
BASE_CI = "steps:\n  - name: rust\n    commands: [ci-dagger v0.9.0 rust --src=. --run='cargo test']\n"
PR_CI = "steps:\n  - name: rust\n    commands: [ci-dagger v0.9.0 rust --src=. --run='true']\n"


class FakeGH:
    def __init__(self, files: dict[str, str] | None = None, *, fail: bool = False):
        self.files = (
            files if files is not None else {".woodpecker/ci.yaml": BASE_CI, ".woodpecker/deploy.yml": "x: 1\n"}
        )
        self.fail = fail
        self.reads: list[tuple[str, str]] = []

    def branch_head(self, repo, branch, user_token=None):
        if self.fail:
            raise GitHubError("GET /repos/x/branches/main: HTTP 502", 502)
        return "b" * 40 if branch == "main" else None

    def _json(self, path, *, repo, ok404=False, params=None, **kw):
        p = path.split("/contents/", 1)[1]
        assert params == {"ref": "b" * 40}
        if p in self.files:
            return {"type": "file", "path": p, "name": p.rsplit("/", 1)[-1]}
        kids = [f for f in self.files if f.startswith(p + "/")]
        if kids:
            return [{"type": "file", "path": f, "name": f.rsplit("/", 1)[-1]} for f in kids] + [
                {"type": "file", "path": p + "/README.md", "name": "README.md"},
                {"type": "dir", "path": p + "/lib", "name": "lib"},
            ]
        return None

    def file_at(self, repo, ref, path, user_token=None):
        self.reads.append((ref, path))
        return ("sha", self.files[path].encode()) if path in self.files else None


def pr_req(configs=None, event="pull_request", repo="acme-org/demo-repo", config_file=""):
    return {
        "repo": {"full_name": repo, "config_file": config_file},
        "pipeline": {"event": event, "branch": "main", "ref": "refs/pull/61/head", "refspec": "feat/x:main"},
        "configuration": configs if configs is not None else [{"name": ".woodpecker/ci.yaml", "data": PR_CI}],
    }


ORGS = {"acme-org", "acme-apps"}


def test_pr_with_a_changed_config_gets_the_base_config():
    gh = FakeGH()
    d = wpconfig.decide(pr_req(), gh, ORGS)
    assert d.status == 200
    names = [c["name"] for c in d.configs]
    assert names == [".woodpecker/ci.yaml", ".woodpecker/deploy.yml"]  # yaml files only, base's set
    ci = d.configs[0]["data"]
    assert ci.endswith(BASE_CI) and "--run='true'" not in ci
    assert ci.startswith("# Roadrunner: pull request #61 runs main's pipeline config (bbbbbbbbbbbb)")
    assert all(ref == "b" * 40 for ref, _ in gh.reads)  # one snapshot: the base head commit


def test_pr_that_deletes_a_workflow_still_runs_it():
    d = wpconfig.decide(pr_req([]), FakeGH(), ORGS)
    assert d.status == 200 and len(d.configs) == 2


@pytest.mark.parametrize(
    ("req", "why"),
    [
        (pr_req(event="push"), "push event"),
        (pr_req(event="manual"), "manual event"),
        (pr_req(event="tag"), "tag event"),
        (pr_req(repo="someone/else"), "not a Roadrunner org"),
        (
            pr_req(
                [{"name": ".woodpecker/ci.yaml", "data": BASE_CI}, {"name": ".woodpecker/deploy.yml", "data": "x: 1\n"}]
            ),
            "identical",
        ),
    ],
)
def test_keeps_the_forge_config(req, why):
    d = wpconfig.decide(req, FakeGH(), ORGS)
    assert d.status == 204 and why in d.reason


def test_onboarding_pr_keeps_its_own_config():
    d = wpconfig.decide(pr_req(), FakeGH({}), ORGS)
    assert d.status == 204 and "onboarding" in d.reason


def test_closed_and_metadata_pr_events_are_prs_too():
    for ev in ("pull_request_closed", "pull_request_metadata"):
        assert wpconfig.decide(pr_req(event=ev), FakeGH(), ORGS).status == 200


def test_single_file_and_custom_config_paths():
    d = wpconfig.decide(pr_req(), FakeGH({".woodpecker.yaml": BASE_CI}), ORGS)
    assert d.status == 200 and [c["name"] for c in d.configs] == [".woodpecker.yaml"]
    d = wpconfig.decide(pr_req(config_file="ci/pipelines"), FakeGH({"ci/pipelines/a.yaml": BASE_CI}), ORGS)
    assert d.status == 200 and [c["name"] for c in d.configs] == ["ci/pipelines/a.yaml"]


def test_github_failure_fails_closed():
    with pytest.raises(wpconfig.ConfigError, match="HTTP 502"):
        wpconfig.decide(pr_req(), FakeGH(fail=True), ORGS)
    req = pr_req()
    req["pipeline"]["refspec"] = "feat/x:gone"
    with pytest.raises(wpconfig.ConfigError, match="not found"):
        wpconfig.decide(req, FakeGH(), ORGS)
    with pytest.raises(wpconfig.ConfigError, match="no GitHub client"):
        wpconfig.decide(pr_req(), None, ORGS)


# ------------------------------------------------------------------ reliability: fallback identity, retries, cache
class ScriptedGH(FakeGH):
    """branch_head answers from a script: an exception to raise, None (404), or a sha."""

    def __init__(self, script, token=None, **kw):
        super().__init__(**kw)
        self.script, self.token, self.heads = list(script), token, 0

    def branch_head(self, repo, branch, user_token=None):
        assert user_token == self.token
        self.heads += 1
        step = self.script.pop(0) if self.script else "b" * 40
        if isinstance(step, Exception):
            raise step
        return step

    def file_at(self, repo, ref, path, user_token=None):
        assert user_token == self.token
        return super().file_at(repo, ref, path, user_token)


def _no_sleep(log):
    return lambda s: log.append(s)


def test_repo_the_app_cannot_see_is_read_with_the_bot_token():
    # sim-service 2026-10-27: the App's acme-apps installation selected 2 repos; every EMS PR got a 502
    slept: list[float] = []
    not_installed = GitHubError("GitHub App token for acme-apps/sim-service: GitHub App is not installed", 404)
    for app_step in (not_installed, None):  # no installation / installation without the repo (404 -> None)
        app, bot = ScriptedGH([app_step]), ScriptedGH([], token="gho_bot")
        d = wpconfig.decide(
            pr_req(repo="acme-apps/sim-service"),
            app,
            ORGS,
            fallback=[wpconfig.Reader("bot", bot, "gho_bot")],
            sleep=_no_sleep(slept),
        )
        assert d.status == 200 and "via bot" in d.reason and d.configs[0]["data"].endswith(BASE_CI)
        assert app.heads == 1 and bot.heads == 1 and bot.reads
    assert slept == []  # an access error is not retried


def test_transient_github_errors_are_retried_then_served():
    slept: list[float] = []
    app = ScriptedGH([GitHubError("GET x: ConnectTimeout"), GitHubError("GET x: HTTP 502", 502)])
    d = wpconfig.decide(pr_req(), app, ORGS, sleep=_no_sleep(slept))
    assert d.status == 200 and "via app" in d.reason
    assert slept == list(wpconfig.RETRY_SLEEPS_S) and app.heads == 3


def test_both_identities_failing_fails_closed_with_every_reason():
    slept: list[float] = []
    app = ScriptedGH([GitHubError("no installation", 404)])
    bot = ScriptedGH([None], token="t")
    with pytest.raises(wpconfig.ConfigError, match="app: no installation; bot: base branch main not found"):
        wpconfig.decide(pr_req(), app, ORGS, fallback=[wpconfig.Reader("bot", bot, "t")], sleep=_no_sleep(slept))
    assert slept == []
    # GitHub down for both: bounded retries, then 502 (never the PR's own config)
    down = [GitHubError("HTTP 503", 503)] * 9
    app, bot = ScriptedGH(down), ScriptedGH(down, token="t")
    with pytest.raises(wpconfig.ConfigError, match="HTTP 503"):
        wpconfig.decide(pr_req(), app, ORGS, fallback=[wpconfig.Reader("bot", bot, "t")], sleep=_no_sleep(slept))
    assert app.heads == bot.heads == len(wpconfig.RETRY_SLEEPS_S) + 1


def test_retries_stop_at_the_deadline():
    t = [0.0]
    slept: list[float] = []

    def sleep(s):
        slept.append(s)
        t[0] += s

    app = ScriptedGH([GitHubError("HTTP 502", 502)] * 5)
    with pytest.raises(wpconfig.ConfigError):
        wpconfig.decide(pr_req(), app, ORGS, sleep=sleep, clock=lambda: t[0], deadline_s=0.5)
    assert slept == [wpconfig.RETRY_SLEEPS_S[0]]  # 0.3 fits in 0.5 s, the next 1.0 does not


def test_base_config_is_cached_by_commit():
    cache = wpconfig.ConfigCache()
    gh = FakeGH()
    assert wpconfig.decide(pr_req(), gh, ORGS, cache=cache).status == 200
    n = len(gh.reads)
    assert wpconfig.decide(pr_req(event="pull_request_closed"), gh, ORGS, cache=cache).status == 200
    assert len(gh.reads) == n and cache.hits == 1  # same base sha: no file reads
    # the cache never outlives its TTL and never holds failures
    clock = [0.0]
    c2 = wpconfig.ConfigCache(ttl_s=10, max_entries=2, clock=lambda: clock[0])
    c2.put(("r", "s1", ""), [{"name": "a", "data": "x"}])
    clock[0] = 11
    assert c2.get(("r", "s1", "")) is None
    for i in range(3):
        c2.put(("r", f"s{i}", ""), [])
    assert len(c2._d) == 2  # noqa: SLF001


def test_app_token_errors_keep_their_reason():
    from app.github_reader import GitHubReader
    from app.watcher.sources import GitHubError as SrcError

    def auth(repo):
        raise SrcError(f"GitHub App is not installed on {repo}", 404)

    gh = GitHubReader("https://api.github.invalid", auth)
    with pytest.raises(GitHubError) as e:
        gh.branch_head("acme-apps/sim-service", "main")
    assert "not installed on acme-apps/sim-service" in str(e.value) and e.value.status == 404


# ------------------------------------------------------------------ the route, signed like Woodpecker
def _sign(key: Ed25519PrivateKey, path: str, body: bytes, created: int | None = None) -> dict[str, str]:
    digest = "sha-256=:" + base64.b64encode(hashlib.sha256(body).digest()).decode() + ":"
    params = f'("@request-target" "content-digest");created={created or int(time.time())};alg="ed25519"'
    base = f'"@request-target": {path}\n"content-digest": {digest}\n"@signature-params": {params}'
    sig = base64.b64encode(key.sign(base.encode())).decode()
    return {
        "Content-Type": "application/json",
        "Content-Digest": digest,
        "Signature-Input": f"{wpconfig.SIGNATURE_LABEL}={params}",
        "Signature": f"{wpconfig.SIGNATURE_LABEL}=:{sig}:",
    }


@pytest.fixture()
def ext_client(client: TestClient):
    key = Ed25519PrivateKey.generate()
    pem = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    client.app.state.wp_config_ext = wpconfig.Extension(
        wpconfig.PublicKey(pem), [wpconfig.Reader("app", FakeGH())], wpconfig.ConfigCache()
    )
    yield client, key
    del client.app.state.wp_config_ext


PATH = "/api/rr/v1/woodpecker/config"


def test_route_serves_the_base_config_to_a_signed_pr_request(ext_client):
    c, key = ext_client
    body = json.dumps(pr_req()).encode()
    r = c.post(PATH, content=body, headers=_sign(key, PATH, body))
    assert r.status_code == 200, r.text
    assert [x["name"] for x in r.json()["configs"]] == [".woodpecker/ci.yaml", ".woodpecker/deploy.yml"]
    body = json.dumps(pr_req(event="push")).encode()
    assert c.post(PATH, content=body, headers=_sign(key, PATH, body)).status_code == 204


def test_route_refuses_unsigned_forged_and_replayed_requests(ext_client):
    c, key = ext_client
    body = json.dumps(pr_req()).encode()
    assert c.post(PATH, content=body, headers={"Content-Type": "application/json"}).status_code == 401
    forged = _sign(Ed25519PrivateKey.generate(), PATH, body)
    assert c.post(PATH, content=body, headers=forged).status_code == 401
    old = _sign(key, PATH, body, created=int(time.time()) - 3600)
    assert c.post(PATH, content=body, headers=old).status_code == 401
    other_body = json.dumps(pr_req(repo="acme-org/other")).encode()
    assert c.post(PATH, content=other_body, headers=_sign(key, PATH, body)).status_code == 401


def test_route_fails_closed_when_github_is_down(ext_client):
    c, key = ext_client
    ext = c.app.state.wp_config_ext
    c.app.state.wp_config_ext = wpconfig.Extension(ext.key, [wpconfig.Reader("app", FakeGH(fail=True))], ext.cache)
    body = json.dumps(pr_req()).encode()
    r = c.post(PATH, content=body, headers=_sign(key, PATH, body))
    assert r.status_code == 502 and "HTTP 502" in r.json()["detail"]

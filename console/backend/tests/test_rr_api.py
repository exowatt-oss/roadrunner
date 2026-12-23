"""Agent build-status API (/api/rr/*, app.rr_api) against fake GitHub + Woodpecker.

No database: the repo mode is injected. Tokens here are fake strings; the tests assert
they never show up in responses or logs.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import UTC

import httpx
import pytest
from fastapi.testclient import TestClient

from app import rr_api
from app.config import Settings
from app.main import app
from app.upstreams.base import Upstream

REPO = "acme-org/app"
SHA_MAIN = "a" * 40
SHA_PR = "b" * 40
SHA_NONE = "c" * 40
WP_ID = 61
TOKENS = {
    "tok-reader-123": ("reader", {"pull": True}),
    "tok-writer-456": ("writer", {"pull": True, "push": True}),
    "tok-nobody-789": ("nobody", None),
}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _status(context: str, state: str, url: str, desc: str = "") -> dict:
    return {"context": context, "state": state, "target_url": url, "description": desc, "updated_at": "x"}


def github(calls: list[str], state: dict | None = None):
    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        tok = req.headers.get("authorization", "").removeprefix("Bearer ")
        if tok not in TOKENS:
            return httpx.Response(401, json={"message": "Bad credentials"})
        login, perms = TOKENS[tok]
        p = req.url.path
        if p == "/user":
            return httpx.Response(200, json={"login": login})
        if p in (f"/repos/{REPO}", "/repos/acme-org/gha-only"):
            if perms is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200, json={"full_name": p.removeprefix("/repos/"), "default_branch": "main", "permissions": perms}
            )
        # Transferred/renamed repos: GitHub redirects the old name to /repositories/<id>.
        moved = {"/repos/acme-org/old-app": 42, "/repos/acme-org/sold-off": 43}
        if p in moved:
            return httpx.Response(301, headers={"location": f"https://api.github.com/repositories/{moved[p]}"})
        if p in ("/repositories/42", "/repositories/43"):
            full = REPO if p.endswith("42") else "someone-else/sold-off"
            return httpx.Response(200, json={"full_name": full, "default_branch": "main", "permissions": perms})
        if p == f"/repos/{REPO}/pulls/7":
            return httpx.Response(
                200,
                json={
                    "title": "feat: thing",
                    "state": "open",
                    "merged_at": None,
                    "html_url": "https://github.com/x/pull/7",
                    "head": {"sha": SHA_PR, "ref": "feat"},
                    "base": {"ref": "main"},
                },
            )
        if p == f"/repos/{REPO}/contents/.woodpecker/setup.yaml":
            assert req.url.params.get("ref") == "main"
            if state is not None and not state.get("setup_file", True):
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"name": "setup.yaml", "type": "file"})
        if p.startswith(f"/repos/{REPO}/commits/") and p.endswith("/status"):
            ref = p.removeprefix(f"/repos/{REPO}/commits/").removesuffix("/status")
            sha = {"main": SHA_MAIN, SHA_MAIN: SHA_MAIN, "aaaaaaa": SHA_MAIN, SHA_PR: SHA_PR, SHA_NONE: SHA_NONE}.get(
                ref
            )
            if sha is None:
                return httpx.Response(404, json={"message": "No commit found"})
            wp = f"https://woodpecker.example.com/repos/{WP_ID}/pipeline"
            statuses = {
                SHA_MAIN: [
                    _status("ci/woodpecker/push/deploy", "success", f"{wp}/13/2"),
                    _status("ci/woodpecker/push/ci", "success", f"{wp}/13/1"),
                    _status("ci/failsafe-deploy", "success", f"{wp}/13", "Deployed by Roadrunner"),
                    _status("CodeQL", "success", "https://github.com/x"),
                ],
                SHA_PR: [_status("ci/woodpecker/pr/ci", "failure", f"{wp}/14/1")],
                SHA_NONE: [],
            }[sha]
            return httpx.Response(200, json={"sha": sha, "state": "success", "statuses": statuses})
        return httpx.Response(404, json={"message": "Not Found"})

    return handler


def _step(i: int, name: str, state: str, exit_code: int = 0, typ: str = "commands") -> dict:
    return {
        "id": i,
        "pid": i,
        "name": name,
        "state": state,
        "exit_code": exit_code,
        "type": typ,
        "started": 1791491600,
        "finished": 1791491610 if state not in ("running", "pending") else 0,
    }


PIPES = {
    13: {
        "number": 13,
        "status": "success",
        "event": "push",
        "branch": "main",
        "ref": "refs/heads/main",
        "commit": SHA_MAIN,
        "message": "feat: x\n\nbody",
        "author": "alice-gh",
        "created": 1791491590,
        "started": 1791491600,
        "finished": 1791491646,
        "workflows": [
            {
                "id": 1,
                "pid": 1,
                "name": "ci",
                "state": "success",
                "children": [_step(101, "clone", "success", typ="clone"), _step(102, "backend", "success")],
            },
            {
                "id": 2,
                "pid": 2,
                "name": "deploy",
                "state": "success",
                "children": [_step(103, "clone", "success", typ="clone"), _step(104, "failsafe-deploy", "success")],
            },
        ],
    },
    14: {
        "number": 14,
        "status": "failure",
        "event": "pull_request",
        "branch": "main",
        "ref": "refs/pull/7/merge",
        "refspec": "feat:main",
        "commit": SHA_PR,
        "message": "feat: thing",
        "created": 1791491700,
        "started": 1791491701,
        "finished": 1791491760,
        "workflows": [
            {
                "id": 3,
                "pid": 1,
                "name": "ci",
                "state": "failure",
                "children": [
                    _step(201, "clone", "success", typ="clone"),
                    _step(202, "backend", "failure", exit_code=1),
                    _step(203, "frontend", "success"),
                ],
            }
        ],
    },
    15: {
        "number": 15,
        "status": "running",
        "event": "pull_request",
        "ref": "refs/pull/7/merge",
        "commit": SHA_PR,
        "parent": 14,
        "workflows": [
            {"id": 4, "pid": 1, "name": "ci", "state": "running", "children": [_step(301, "clone", "running")]},
            {"id": 5, "pid": 2, "name": "docs", "state": "success", "children": [_step(302, "build", "success")]},
            {"id": 6, "pid": 3, "name": "deploy", "state": "pending", "children": [_step(303, "deploy", "pending")]},
        ],
    },
    # A later manual pipeline on the PR commit that already finished (e.g. a verify job).
    16: {
        "number": 16,
        "status": "success",
        "event": "manual",
        "ref": "refs/heads/feat",
        "commit": SHA_PR,
        "workflows": [
            {"id": 7, "pid": 1, "name": "verify", "state": "success", "children": [_step(401, "verify", "success")]}
        ],
    },
}


def _pipe(n: int, state: dict) -> dict:
    """PIPES[n] as Woodpecker shows it now: a cancelled one is killed (finished at the cancel), and
    so are its active workflows and steps, unless they are ghosts no agent holds (rows unchanged)."""
    p = PIPES[n]
    if n not in state["killed"]:
        return p
    out = {**p, "status": "killed", "finished": 1791491900}
    if state.get("ghost"):
        return out
    kill = lambda x: {**x, "state": "killed"} if x["state"] in ("running", "pending") else x  # noqa: E731
    return {**out, "workflows": [{**kill(w), "children": [kill(s) for s in w["children"]]} for w in p["workflows"]]}


def woodpecker(calls: list[str], state: dict):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer wp-secret"
        p = req.url.path
        calls.append(f"{req.method} {p}")
        if p == f"/api/repos/lookup/{REPO}":
            return httpx.Response(200, json={"id": WP_ID, "full_name": REPO, "active": True})
        if p.startswith("/api/repos/lookup/"):
            return httpx.Response(404, text="not found")
        if p == f"/api/repos/{WP_ID}/pipelines" and req.method == "GET":
            visible = [n for n in sorted(PIPES, reverse=True) if n in state["visible"]]
            rows = [
                {k: _pipe(n, state).get(k) for k in ("number", "commit", "status", "event", "branch", "variables")}
                for n in visible
            ]
            if state.get("setup_pipeline"):
                rows.insert(0, dict(state["setup_pipeline"]))
            rows.extend(state.get("extra_pipelines", []))
            page = int(req.url.params.get("page", 1))
            per_page = int(req.url.params.get("perPage", 50))
            state.setdefault("pipeline_pages", []).append(page)
            start = (page - 1) * per_page
            return httpx.Response(200, json=rows[start : start + per_page])
        if p == f"/api/repos/{WP_ID}/pipelines" and req.method == "POST":
            if state.get("setup_refusal"):
                return httpx.Response(state["setup_refusal"], text="refused")
            body = json.loads(req.content)
            state.setdefault("created", []).append(body)
            state["setup_pipeline"] = {
                "number": 17,
                "commit": SHA_MAIN,
                "status": "pending",
                "event": "manual",
                "branch": body["branch"],
                "variables": body["variables"],
            }
            return httpx.Response(200, json={"number": 17, "commit": SHA_MAIN})
        if p.startswith(f"/api/repos/{WP_ID}/pipelines/") and p.endswith("/cancel"):
            # Woodpecker 3.x Cancel: 204; 400 unless running/pending/blocked; 404 for an unknown number.
            assert req.method == "POST"
            n = int(p.split("/")[-2])
            if state.get("cancel_status"):
                return httpx.Response(state["cancel_status"], text="refused")
            if n not in state["visible"]:
                return httpx.Response(404)
            if _pipe(n, state)["status"] not in ("running", "pending", "blocked"):
                return httpx.Response(400, text="Cannot cancel a non-running or non-pending or non-blocked pipeline")
            state["killed"].add(n)
            return httpx.Response(204)
        if p.startswith(f"/api/repos/{WP_ID}/pipelines/"):
            n = int(p.rsplit("/", 1)[1])
            if req.method == "POST":
                state["visible"].add(15)
                return httpx.Response(200, json={"number": 15})
            return httpx.Response(200, json=_pipe(n, state)) if n in state["visible"] else httpx.Response(404)
        if p == f"/api/repos/{WP_ID}/logs/14/202":
            lines = [f"line {i}" for i in range(1, 301)] + ["FAILED tests/test_x.py::test_y"]
            return httpx.Response(
                200, json=[{"line": i, "data": base64.b64encode(t.encode()).decode()} for i, t in enumerate(lines)]
            )
        return httpx.Response(404)

    return handler


@pytest.fixture()
def wp_state() -> dict:
    """The fake Woodpecker's pipelines: which exist, which were cancelled, a forced cancel answer,
    and whether a cancel leaves ghost workflow rows (no agent holds them)."""
    return {
        "visible": {13, 14},
        "killed": set(),
        "cancel_status": None,
        "ghost": False,
        "setup_file": True,
        "setup_pipeline": None,
        "setup_refusal": None,
        "extra_pipelines": [],
        "pipeline_pages": [],
        "created": [],
    }


@pytest.fixture()
def env(wp_state):
    gh_calls: list[str] = []
    wp_calls: list[str] = []
    state = wp_state
    clock = Clock()
    s = Settings(
        woodpecker_url="http://wp",
        woodpecker_public_url="https://woodpecker.example.com",
        public_url="https://ci.example.com",
        rr_api_read_burst=50,
        rr_api_rerun_burst=2,
    )
    wp = Upstream(
        key="woodpecker",
        label="Woodpecker",
        base_url="http://wp",
        client=httpx.AsyncClient(transport=httpx.MockTransport(woodpecker(wp_calls, state))),
        token="wp-secret",
        requires_token=True,
        ttl_s=0,
    )
    gh = httpx.AsyncClient(transport=httpx.MockTransport(github(gh_calls, state)))
    rr = rr_api.Roadrunner(s, wp, gh, mode_of=lambda repo: "primary", clock=clock)
    with TestClient(app) as c:
        app.state.rr = rr
        yield c, rr, gh_calls, wp_calls, clock


def H(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def test_missing_and_bad_token(env):
    c, _, gh_calls, _, _ = env
    r = c.get("/api/rr/status", params={"repo": REPO})
    assert r.status_code == 401 and r.json()["detail"]["error"] == "missing_token"
    for _ in range(3):
        r = c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-garbage"))
        assert r.status_code == 401 and r.json()["detail"]["error"] == "bad_token"
    # The bad answer is cached: GitHub saw the garbage token once (two parallel calls).
    assert len(gh_calls) == 2


def test_no_access_and_bad_repo(env):
    c, *_ = env
    r = c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-nobody-789"))
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_access"
    r = c.get("/api/rr/status", params={"repo": "someone-else/app"}, headers=H("tok-reader-123"))
    assert r.status_code == 400 and r.json()["detail"]["error"] == "unsupported_org"
    r = c.get("/api/rr/status", params={"repo": "not a repo"}, headers=H("tok-reader-123"))
    assert r.status_code == 400 and r.json()["detail"]["error"] == "bad_repo"


@pytest.mark.parametrize("org", ["acme-labs", "acme-research"])
def test_org_is_served_by_default(env, org):
    c, *_ = env
    r = c.get("/api/rr/status", params={"repo": f"{org}/dodo-sim"}, headers=H("tok-reader-123"))
    # Past the org check: the fake GitHub does not know the repo.
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_access"


def test_moved_repo_follows_github_redirect(env):
    c, _, gh_calls, wp_calls, _ = env
    r = c.get("/api/rr/status", params={"repo": "acme-org/old-app"}, headers=H("tok-reader-123"))
    assert r.status_code == 200, r.text
    assert r.json()["repo"] == REPO
    assert "/repositories/42" in gh_calls
    assert f"GET /api/repos/lookup/{REPO}" in wp_calls
    # Moved out of the served orgs: refused with the new name.
    r = c.get("/api/rr/status", params={"repo": "acme-org/sold-off"}, headers=H("tok-reader-123"))
    assert r.status_code == 400 and r.json()["detail"]["error"] == "unsupported_org"
    assert "someone-else/sold-off" in r.json()["detail"]["message"]


def test_status_default_branch(env):
    c, _, gh_calls, wp_calls, _ = env
    r = c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["state"] == "success" and d["mode"] == "primary" and d["woodpecker_repo_id"] == WP_ID
    assert d["target"] == {"kind": "branch", "ref": "main", "sha": SHA_MAIN, "pr": None}
    assert [p["number"] for p in d["pipelines"]] == [13]
    p = d["pipelines"][0]
    assert p["cicd_url"] == "https://ci.example.com/pipelines/61/13"
    assert p["woodpecker_url"] == "https://woodpecker.example.com/repos/61/pipeline/13"
    assert p["message"] == "feat: x" and p["duration_s"] == 46
    assert [w["name"] for w in p["workflows"]] == ["ci", "deploy"]
    assert p["workflows"][1]["steps"][1] == {
        "id": 104,
        "name": "failsafe-deploy",
        "state": "success",
        "type": "commands",
        "exit_code": 0,
        "error": None,
        "duration_s": 10,
    }
    assert d["deploy"]["description"] == "Deployed by Roadrunner"
    assert {s["context"] for s in d["statuses"]} == {
        "ci/woodpecker/push/deploy",
        "ci/woodpecker/push/ci",
        "ci/failsafe-deploy",
    }
    assert d["caller"] == {"login": "reader", "permission": "read"}
    # Permission is cached: a second call asks GitHub only for the (5 s cached) status, not /user or /repos.
    before = list(gh_calls)
    assert c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123")).status_code == 200
    assert "/user" not in gh_calls[len(before) :]


def test_status_short_sha_and_pr(env):
    c, *_ = env
    d = c.get("/api/rr/status", params={"repo": REPO, "sha": "aaaaaaa"}, headers=H("tok-reader-123")).json()
    assert d["target"]["sha"] == SHA_MAIN and d["state"] == "success"
    d = c.get("/api/rr/status", params={"repo": REPO, "pr": 7}, headers=H("tok-reader-123")).json()
    assert d["target"]["kind"] == "pr" and d["target"]["sha"] == SHA_PR
    assert d["target"]["pr"]["head_branch"] == "feat" and d["state"] == "failure"
    assert d["pipelines"][0]["pr_number"] == 7
    r = c.get("/api/rr/status", params={"repo": REPO, "pr": 7, "sha": SHA_PR}, headers=H("tok-reader-123"))
    assert r.status_code == 400
    r = c.get("/api/rr/status", params={"repo": REPO, "branch": "nope"}, headers=H("tok-reader-123"))
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_ref"


def test_status_commit_without_pipeline(env):
    c, *_ = env
    d = c.get("/api/rr/status", params={"repo": REPO, "sha": SHA_NONE}, headers=H("tok-reader-123")).json()
    assert d["state"] == "none" and d["pipelines"] == []


def test_not_on_roadrunner(env):
    c, *_ = env
    r = c.get("/api/rr/status", params={"repo": "acme-org/gha-only"}, headers=H("tok-reader-123"))
    assert r.status_code == 404
    det = r.json()["detail"]
    assert det["error"] == "not_roadrunner" and "gh run" in det["message"]


def test_logs_default_failing_step(env):
    c, *_ = env
    d = c.get("/api/rr/logs", params={"repo": REPO, "pr": 7}, headers=H("tok-reader-123")).json()
    assert d["pipeline"] == 14 and d["workflow"] == "ci" and d["step"]["name"] == "backend"
    assert d["total_lines"] == 301 and len(d["lines"]) == 200 and d["truncated"]
    assert d["lines"][-1] == "FAILED tests/test_x.py::test_y"
    d = c.get(
        "/api/rr/logs",
        params={"repo": REPO, "pipeline": 14, "step": "ci/backend", "lines": 5},
        headers=H("tok-reader-123"),
    ).json()
    assert d["lines"] == ["line 297", "line 298", "line 299", "line 300", "FAILED tests/test_x.py::test_y"]
    r = c.get(
        "/api/rr/logs",
        params={"repo": REPO, "pipeline": 14, "lines": 2, "format": "text"},
        headers=H("tok-reader-123"),
    )
    assert r.text == "line 300\nFAILED tests/test_x.py::test_y\n"
    r = c.get("/api/rr/logs", params={"repo": REPO, "pipeline": 14, "step": "nope"}, headers=H("tok-reader-123"))
    assert r.status_code == 404 and "ci/backend" in r.json()["detail"]["steps"]


def test_rerun_needs_write(env):
    c, _, _, wp_calls, _ = env
    r = c.post("/api/rr/rerun", json={"repo": REPO, "pipeline": 14}, headers=H("tok-reader-123"))
    assert r.status_code == 403 and r.json()["detail"]["error"] == "needs_write"
    assert not [x for x in wp_calls if x.startswith("POST")]
    r = c.post("/api/rr/rerun", json={"repo": REPO, "pr": 7}, headers=H("tok-writer-456"))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "repo": REPO,
        "rerun_of": 14,
        "pipeline": 15,
        "commit": SHA_PR,
        "cicd_url": "https://ci.example.com/pipelines/61/15",
        "woodpecker_url": "https://woodpecker.example.com/repos/61/pipeline/15",
    }
    assert f"POST /api/repos/{WP_ID}/pipelines/14" in wp_calls
    # The new pipeline is running: status says so, and a second rerun is refused.
    d = c.get("/api/rr/status", params={"repo": REPO, "pr": 7}, headers=H("tok-reader-123")).json()
    assert d["state"] == "running" and d["pipelines"][0]["parent"] == 14
    r = c.post("/api/rr/rerun", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 409


def _wp_posts(wp_calls: list[str]) -> list[str]:
    return [x for x in wp_calls if x.startswith("POST")]


def test_setup_needs_write(env):
    c, _, _, wp_calls, _ = env
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-reader-123"))
    assert r.status_code == 403
    assert r.json()["detail"] == {
        "error": "needs_write",
        "message": f"reader has read access to {REPO}; setup needs write.",
    }
    assert not _wp_posts(wp_calls)


def test_setup_pipeline(env, wp_state, capsys):
    c, _, _, wp_calls, _ = env
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "repo": REPO,
        "pipeline": 17,
        "branch": "main",
        "cicd_url": "https://ci.example.com/pipelines/61/17",
        "woodpecker_url": "https://woodpecker.example.com/repos/61/pipeline/17",
    }
    assert wp_state["created"] == [
        {"branch": "main", "variables": {"APP_SETUP": "1", "CI_ROADRUNNER_TRIGGER": "rr-setup"}}
    ]
    assert _wp_posts(wp_calls) == [f"POST /api/repos/{WP_ID}/pipelines"]
    line = next(x for x in capsys.readouterr().out.splitlines() if '"rr_setup"' in x)
    assert '"login": "writer"' in line and f'"repo": "{REPO}"' in line and '"pipeline": 17' in line
    # The newly created setup is visible as pending, so a repeat is refused before posting again.
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "setup_running"
    assert len(_wp_posts(wp_calls)) == 1


def test_setup_without_setup_pipeline(env, wp_state):
    c, _, _, wp_calls, _ = env
    wp_state["setup_file"] = False
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "no_setup_pipeline"
    assert "template predates .woodpecker/setup.yaml" in r.json()["detail"]["message"]
    assert not _wp_posts(wp_calls)


def test_setup_finds_active_pipeline_beyond_first_page(env, wp_state):
    c, _, _, wp_calls, _ = env
    wp_state["extra_pipelines"] = [
        {"number": n, "status": "success", "event": "push", "branch": "main", "variables": None}
        for n in range(100, 148)
    ] + [
        {
            "number": 148,
            "status": "running",
            "event": "manual",
            "branch": "main",
            "variables": {"APP_SETUP": "1"},
        }
    ]
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "setup_running"
    assert r.json()["detail"]["pipeline"] == 148
    assert wp_state["pipeline_pages"] == [1, 2]
    assert not _wp_posts(wp_calls)


def test_setup_guard_ignores_inflight_stale_pipeline_read(env, wp_state):
    c, rr, _, _, _ = env
    params = {"page": 1, "perPage": rr_api.LIST_PAGE}
    key = f"j:/api/repos/{WP_ID}/pipelines?{sorted(params.items())}"
    loop = asyncio.new_event_loop()
    stale = loop.create_future()
    rr.wp._inflight[key] = stale
    try:
        r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
        assert r.status_code == 200, r.text
        assert wp_state["created"]
    finally:
        rr.wp._inflight.pop(key, None)
        stale.cancel()
        loop.close()


def test_setup_woodpecker_refusal(env, wp_state):
    c, _, _, wp_calls, _ = env
    wp_state["setup_refusal"] = 500
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
    assert r.status_code == 502 and r.json()["detail"]["error"] == "woodpecker_refused"
    assert _wp_posts(wp_calls) == [f"POST /api/repos/{WP_ID}/pipelines"]


def test_setup_already_running(env, wp_state):
    c, _, _, wp_calls, _ = env
    wp_state["setup_pipeline"] = {
        "number": 16,
        "commit": SHA_MAIN,
        "status": "running",
        "event": "manual",
        "branch": "main",
        "variables": {"APP_SETUP": "1"},
    }
    r = c.post("/api/rr/setup", json={"repo": REPO}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "setup_running"
    assert r.json()["detail"]["pipeline"] == 16
    assert not _wp_posts(wp_calls)


def test_cancel_needs_write(env, wp_state):
    c, _, _, wp_calls, _ = env
    wp_state["visible"].add(15)
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-reader-123"))
    assert r.status_code == 403
    assert r.json()["detail"] == {
        "error": "needs_write",
        "message": f"reader has read access to {REPO}; cancel needs write.",
    }
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-nobody-789"))
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_access"
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15})
    assert r.status_code == 401 and r.json()["detail"]["error"] == "missing_token"
    assert not _wp_posts(wp_calls)
    assert wp_state["killed"] == set()


def test_cancel_running_pipeline(env, wp_state, capsys):
    c, _, _, wp_calls, _ = env
    wp_state["visible"].add(15)
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "repo": REPO,
        "pipeline": 15,
        "commit": SHA_PR,
        "was": "running",
        "status": "killed",
        "workflows": ["ci", "deploy"],  # the running + pending ones; docs had finished
        "still_marked_running": [],
        "cicd_url": "https://ci.example.com/pipelines/61/15",
        "woodpecker_url": "https://woodpecker.example.com/repos/61/pipeline/15",
    }
    assert _wp_posts(wp_calls) == [f"POST /api/repos/{WP_ID}/pipelines/15/cancel"]
    # Who cancelled is on record (Woodpecker only sees the console's bot).
    line = next(x for x in capsys.readouterr().out.splitlines() if '"rr_cancel"' in x)
    assert '"login": "writer"' in line and f'"repo": "{REPO}"' in line and '"pipeline": 15' in line
    # The next status read sees it killed (no stale cache), and a second cancel is refused.
    d = c.get("/api/rr/status", params={"repo": REPO, "pr": 7}, headers=H("tok-reader-123")).json()
    assert d["pipelines"][0]["number"] == 15 and d["pipelines"][0]["status"] == "killed"
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "not_running"
    assert len(_wp_posts(wp_calls)) == 1


def test_cancel_ghost_pipeline(env, wp_state):
    """Ghosts: the agent dropped the workflows without reporting. Woodpecker's cancel answers 204
    and kills the pipeline, but the workflow rows keep saying running: still a success, and
    status reads the pipeline as killed, not running."""
    c, rr, *_ = env
    wp_state["visible"].add(15)
    wp_state["ghost"] = True
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "killed" and d["was"] == "running"
    assert d["workflows"] == ["ci", "deploy"] and d["still_marked_running"] == ["ci", "deploy"]
    d = c.get("/api/rr/status", params={"repo": REPO, "pr": 7}, headers=H("tok-reader-123")).json()
    assert d["state"] == "failure"
    p = d["pipelines"][0]
    assert p["number"] == 15 and p["status"] == "killed"
    assert [(w["name"], w["state"]) for w in p["workflows"]] == [
        ("ci", "killed"),
        ("docs", "success"),
        ("deploy", "killed"),
    ]
    clone = p["workflows"][0]["steps"][0]
    # Timed up to the cancel (Woodpecker's finished), not growing forever.
    assert clone["state"] == "killed" and clone["duration_s"] == 300
    assert p["workflows"][2]["steps"][0]["state"] == "killed"
    # A pipeline that is still running keeps its running rows.
    wp_state["killed"].clear()
    rr._forget_pipelines(WP_ID)
    d = c.get("/api/rr/status", params={"repo": REPO, "pr": 7}, headers=H("tok-reader-123")).json()
    assert d["state"] == "running" and d["pipelines"][0]["workflows"][0]["state"] == "running"


def test_cancel_finished_pipeline_is_409(env):
    c, _, _, wp_calls, _ = env
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 13}, headers=H("tok-writer-456"))
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "error": "not_running",
        "message": "Pipeline #13 is success, not running or pending; there is nothing to cancel.",
        "pipeline_status": "success",
    }
    # By ref: main's newest pipeline (#13) is finished too.
    r = c.post("/api/rr/cancel", json={"repo": REPO, "branch": "main"}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["pipeline_status"] == "success"
    assert not _wp_posts(wp_calls)


def test_cancel_by_ref_picks_the_running_pipeline(env, wp_state):
    c, _, _, wp_calls, _ = env
    # PR #7's commit: #16 (newest) finished, #15 still running, #14 failed.
    wp_state["visible"] |= {15, 16}
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pr": 7}, headers=H("tok-writer-456"))
    assert r.status_code == 200, r.text
    assert r.json()["pipeline"] == 15 and r.json()["was"] == "running"
    assert _wp_posts(wp_calls) == [f"POST /api/repos/{WP_ID}/pipelines/15/cancel"]
    # Nothing running any more: the commit's newest (#16) answers.
    r = c.post("/api/rr/cancel", json={"repo": REPO, "sha": SHA_PR}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and "#16 is success" in r.json()["detail"]["message"]
    r = c.post("/api/rr/cancel", json={"repo": REPO, "sha": SHA_NONE}, headers=H("tok-writer-456"))
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_pipeline"
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 99}, headers=H("tok-writer-456"))
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_pipeline"
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pr": 7, "sha": SHA_PR}, headers=H("tok-writer-456"))
    assert r.status_code == 400 and r.json()["detail"]["error"] == "bad_target"
    assert len(_wp_posts(wp_calls)) == 1


def test_cancel_race_and_woodpecker_refusal(env, wp_state):
    c, *_ = env
    wp_state["visible"].add(15)
    # It finished between the console's read and the cancel: Woodpecker answers 400.
    wp_state["cancel_status"] = 400
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 409 and r.json()["detail"]["error"] == "not_running"
    assert "finished before" in r.json()["detail"]["message"]
    wp_state["cancel_status"] = 500
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 502 and r.json()["detail"]["error"] == "woodpecker_refused"
    assert wp_state["killed"] == set()


def test_cancel_rate_limit_is_its_own(env, wp_state):
    c, rr, _, _, clock = env
    wp_state["visible"].add(15)
    rr.cancel_limit = rr_api.RateLimiter(burst=1, per_s=1 / 60, clock=clock)
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 13}, headers=H("tok-writer-456"))
    assert r.status_code == 409
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 429 and r.headers["Retry-After"] == "60"
    assert r.json()["detail"]["error"] == "rate_limited"
    # Reruns have their own bucket.
    assert c.post("/api/rr/rerun", json={"repo": REPO, "pipeline": 13}, headers=H("tok-writer-456")).status_code == 200
    clock.t += 60
    r = c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 15}, headers=H("tok-writer-456"))
    assert r.status_code == 200 and r.json()["status"] == "killed"


def test_rate_limit_per_user_and_permission_ttl(env):
    c, rr, gh_calls, _, clock = env
    rr.read_limit = rr_api.RateLimiter(burst=3, per_s=0.5, clock=clock)
    for _ in range(3):
        assert c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123")).status_code == 200
    r = c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123"))
    assert r.status_code == 429 and r.headers["Retry-After"] == "2"
    # Another user has their own bucket.
    assert c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-writer-456")).status_code == 200
    clock.t += 2
    assert c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123")).status_code == 200
    # After the permission TTL GitHub is asked again.
    n = gh_calls.count("/user")
    clock.t += 301
    assert c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123")).status_code == 200
    assert gh_calls.count("/user") == n + 1


def test_token_never_logged_or_returned(env, caplog, capsys):
    c, *_ = env
    caplog.set_level(logging.DEBUG)
    bodies = []
    for tok in ("tok-reader-123", "tok-writer-456", "tok-garbage-000"):
        bodies.append(c.get("/api/rr/status", params={"repo": REPO, "pr": 7}, headers=H(tok)).text)
        bodies.append(c.get("/api/rr/logs", params={"repo": REPO, "pr": 7}, headers=H(tok)).text)
        bodies.append(c.post("/api/rr/rerun", json={"repo": REPO, "pipeline": 13}, headers=H(tok)).text)
        bodies.append(c.post("/api/rr/cancel", json={"repo": REPO, "pipeline": 13}, headers=H(tok)).text)
    out = capsys.readouterr()
    text = "\n".join(bodies) + caplog.text + out.out + out.err
    for tok in ("tok-reader-123", "tok-writer-456", "tok-garbage-000", "wp-secret"):
        assert tok not in text


def test_overall_and_pick_step():
    assert rr_api.overall([]) == "none"
    assert rr_api.overall([{"status": "success"}, {"status": "running"}]) == "running"
    assert rr_api.overall([{"status": "success"}, {"status": "failure"}]) == "success"
    assert rr_api.overall([{"status": "killed"}]) == "failure"
    assert rr_api.overall([{"status": "blocked"}]) == "blocked"
    p = {
        "workflows": [
            {"name": "ci", "steps": [{"id": 1, "name": "clone", "state": "success", "type": "clone"}]},
            {"name": "deploy", "steps": [{"id": 2, "name": "deploy", "state": "success", "type": "commands"}]},
        ]
    }
    assert rr_api.pick_step(p, None)[1]["id"] == 2
    assert rr_api.pick_step(p, "deploy/clone") is None
    assert rr_api.pick_step(p, "2")[1]["name"] == "deploy"
    assert rr_api.bearer_token("token abc") == "abc"
    with pytest.raises(rr_api.RRError):
        rr_api.bearer_token("Basic abc")


# ---- mode / mode_note per repo (roadrunner_repos, watch_repo_lanes, WATCH_REPOS)


def _lane(**kw):
    row = {"mode": "roadrunner_first", "fallback_since": None, "fallback_reason": None, "held": False}
    row.update(kw)
    return row


def test_describe_mode_roadrunner_first_normal():
    mode, note = rr_api.describe_mode(None, _lane(), watched=True)
    assert mode == "roadrunner-first"
    assert note == "Roadrunner deploys; GitHub Actions is the automatic fallback."
    assert "still deploys" not in note


def test_describe_mode_roadrunner_first_in_fallback_and_held():
    from datetime import datetime

    t = datetime(2026, 10, 10, 14, 5, tzinfo=UTC)
    mode, note = rr_api.describe_mode(None, _lane(fallback_since=t, fallback_reason="stuck"), watched=True)
    assert mode == "roadrunner-first"
    assert "In fallback: GitHub Actions deploying since 2026-10-10 14:05 UTC (stuck)." in note
    assert note.startswith("Roadrunner deploys; GitHub Actions is the automatic fallback.")
    mode, note = rr_api.describe_mode(None, _lane(fallback_since=t, held=True), watched=True)
    assert mode == "roadrunner-first" and "Held on GitHub Actions" in note and "2026-10-10 14:05 UTC" in note


def test_describe_mode_keeps_existing_modes():
    assert rr_api.describe_mode({"mode": "primary"}, None, watched=False) == ("primary", rr_api.MODE_NOTES["primary"])
    assert rr_api.describe_mode({"mode": "ci"}, None, watched=False) == ("ci", rr_api.MODE_NOTES["ci"])
    # gha_first lane row or plain WATCH_REPOS entry → failsafe, unchanged
    assert rr_api.describe_mode(None, _lane(mode="gha_first"), watched=True) == (
        "failsafe",
        rr_api.MODE_NOTES["failsafe"],
    )
    assert rr_api.describe_mode(None, None, watched=True) == ("failsafe", rr_api.MODE_NOTES["failsafe"])
    assert rr_api.describe_mode(None, None, watched=False) == ("ci-only", rr_api.MODE_NOTES["ci-only"])


def test_describe_mode_primary_with_lane_fallback_state():
    from datetime import datetime

    t = datetime(2026, 10, 10, 14, 5, tzinfo=UTC)
    mode, note = rr_api.describe_mode({"mode": "primary"}, _lane(fallback_since=t), watched=False)
    assert mode == "primary" and note.startswith(rr_api.MODE_NOTES["primary"]) and "In fallback" in note


def test_default_mode_of_reads_lane(monkeypatch):
    import app.routers.outage as outage
    import app.services.pipelines as pipelines

    class FakeStore:
        def roadrunner_repo(self, repo):
            return None

        def lane(self, repo):
            return _lane() if repo.lower() == "acme-org/inventory-sync" else None

    monkeypatch.setattr(outage, "_maybe_store", lambda s: FakeStore())
    monkeypatch.setattr(
        pipelines, "lane_repos", lambda s: {"acme-org/inventory-sync": ["deploy.yml"], "acme-org/x": []}
    )
    mode_of = rr_api.default_mode_of(object())
    assert mode_of("acme-org/inventory-sync")[0] == "roadrunner-first"
    assert mode_of("acme-org/x")[0] == "failsafe"
    assert mode_of("acme-org/y")[0] == "ci-only"


def test_status_reports_mode_note_from_pair(env):
    c, rr, _, _, _ = env
    rr.mode_of = lambda repo: ("roadrunner-first", "Roadrunner deploys; GitHub Actions is the automatic fallback.")
    rr._mode = rr_api.TTLCache(max_items=8, clock=rr.clock)
    d = c.get("/api/rr/status", params={"repo": REPO}, headers=H("tok-reader-123")).json()
    assert d["mode"] == "roadrunner-first"
    assert d["mode_note"] == "Roadrunner deploys; GitHub Actions is the automatic fallback."

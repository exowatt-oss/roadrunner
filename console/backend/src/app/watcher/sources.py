"""The watcher's I/O: githubstatus.com, GitHub (as the rr-ci-failsafe App)
and Woodpecker. Thin, synchronous, short timeouts; never logs a token."""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt

from app.watcher.rules import (
    ACTIONS_BOT_EMAILS,
    ACTIONS_BOT_LOGINS,
    ACTIONS_COMPONENT,
    ACTIVE_RUN_STATES,
    Incident,
    RepoConfig,
    Run,
    StatusView,
)

FAILSAFE_CONTEXT = "ci/failsafe-deploy"
SECRET_NAME = "ci_failsafe_deploy"
# Status-triggered deploy callers whose gate can skip the deploy when production already
# serves the SHA. A green gate plus skipped deploy is settled only when the repo's health
# URL reports ``{"commit": <exact sha>}``. ``ROADRUNNER_STATUS_DEPLOY_HEALTH``:
# ``owner/name=https://app.example.com/api/health,...``.
STATUS_DEPLOY_HEALTH = {
    repo.strip().casefold(): url.strip()
    for repo, _, url in (
        item.partition("=") for item in os.environ.get("ROADRUNNER_STATUS_DEPLOY_HEALTH", "").split(",")
    )
    if repo.strip() and url.strip()
}
_REQUEST_GUARD: ContextVar[Callable[[], None] | None] = ContextVar("watcher_request_guard", default=None)


@contextmanager
def request_guard(callback: Callable[[], None]) -> Iterator[None]:
    """Invocation-scoped lease check; callers copy context per threadpool worker."""
    token = _REQUEST_GUARD.set(callback)
    try:
        yield
    finally:
        _REQUEST_GUARD.reset(token)


def _before_send(callback=None) -> None:
    guard = _REQUEST_GUARD.get()
    if guard is not None:
        guard()
    if callback is not None:
        callback()


def _ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


# --------------------------------------------------------------------------- statuspage


def fetch_status(base_url: str, timeout: float = 8.0) -> StatusView:
    """githubstatus.com summary → Actions component state + unresolved incidents."""
    try:
        r = httpx.get(f"{base_url}/api/v2/summary.json", timeout=timeout)
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return StatusView(actions_component=None, ok=False)
    comp = next((c["status"] for c in data.get("components", []) if c.get("name") == ACTIONS_COMPONENT), None)
    incidents = tuple(
        Incident(
            id=i["id"],
            name=i["name"],
            status=i["status"],
            components=tuple(c["name"] for c in i.get("components") or []),
            impact=i.get("impact", "none"),
            created_at=_ts(i.get("created_at")),
            shortlink=i.get("shortlink"),
        )
        for i in data.get("incidents", [])
    )
    return StatusView(actions_component=comp, incidents=incidents, ok=comp is not None)


# --------------------------------------------------------------------------- GitHub


class GitHubError(RuntimeError):
    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status  # HTTP status when GitHub answered (e.g. 404: the App is not installed)


class _Budget:
    """One installation's GitHub REST budget, shared by every thread of a tick.

    The rr-ci-failsafe installation token is also what ci-dagger's interlock uses in
    every Roadrunner deploy, so a tick must never spend the whole hourly budget. Each answer's
    ``x-ratelimit-remaining``/``-reset`` gives the *sustainable* rate, (remaining − reserve) /
    seconds-to-reset; a tick may burst one minute of that allowance at up to ``max_rps``
    (GitHub's secondary limit is 900 GET/min), then is paced at the sustainable rate. At or
    below the reserve every request fails fast, the interlock keeps what is left.
    """

    def __init__(self, max_rps: float, reserve: int):
        self.max_rps = max(0.1, max_rps)
        self.reserve = max(0, reserve)
        self.remaining: int | None = None
        self.reset_at: float | None = None  # epoch seconds
        self._tokens: float | None = None
        self._at = time.monotonic()
        self._next = 0.0
        self._lock = threading.Lock()

    def observe(self, headers: httpx.Headers) -> None:
        if (headers.get("x-ratelimit-resource") or "core") != "core":
            return  # GraphQL / search budgets are separate
        try:
            rem, reset = int(headers["x-ratelimit-remaining"]), float(headers["x-ratelimit-reset"])
        except (KeyError, ValueError):
            return
        with self._lock:
            self.remaining, self.reset_at = rem, reset

    def rate(self, wall: float) -> float:
        """Requests per second this installation can afford right now (0 = at the reserve)."""
        if self.remaining is None or self.reset_at is None or self.reset_at <= wall:
            return self.max_rps  # unknown, or the window has reset since the last answer
        spare = self.remaining - self.reserve
        if spare <= 0:
            return 0.0
        return min(self.max_rps, spare / max(60.0, self.reset_at - wall))

    def acquire(self, deadline: float | None = None) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                rate = self.rate(time.time())
                if rate <= 0:
                    mins = max(0, int(((self.reset_at or 0) - time.time()) // 60))
                    raise GitHubError(
                        f"GitHub API budget at its reserve ({self.remaining} left, keeps {self.reserve} for "
                        f"Roadrunner's interlock; resets in {mins} min)"
                    )
                cap = rate * 60.0
                self._tokens = cap if self._tokens is None else min(cap, self._tokens + (now - self._at) * rate)
                self._at = now
                wait = max(self._next - now, 0.0 if self._tokens >= 1 else (1 - self._tokens) / rate)
                if wait <= 0:
                    self._tokens -= 1
                    self._next = now + 1 / self.max_rps
                    if self.remaining is not None:
                        self.remaining -= 1  # until the answer says otherwise
                    return
            if deadline is not None and time.monotonic() + wait > deadline:
                raise GitHubError("tick read budget used up (GitHub API pacing); the next tick continues")
            time.sleep(min(wait, 5.0))


@dataclass
class MainHead:
    sha: str
    message: str
    files: tuple[str, ...] | None
    actions_bot: bool = False  # committed as GitHub Actions (GITHUB_TOKEN push)


# Deploy-workflow runs triggered by these events validate a PR head; they are
# never deploys (e.g. agent-core's deploy.yml runs `cdk synth` on PRs).
IGNORED_RUN_EVENTS = frozenset(
    {"pull_request", "pull_request_target", "pull_request_review", "pull_request_review_comment", "merge_group"}
)
# Labels of GitHub-hosted runners. A job waiting for a self-hosted label (busy
# or offline lab runners) is our capacity problem, not a GitHub outage.
HOSTED_LABEL_PREFIXES = ("ubuntu-", "windows-", "macos-")
# GitHub answers a renamed (or transferred) repo's old name with a redirect to
# /repositories/{id}/…; httpx does not follow it.
MOVED = (301, 307, 308)


class GitHubApp:
    """Installation-token client for rr-ci-failsafe.

    One App key serves every org the App is installed on (acme-apps and
    acme-org): each repo owner's installation is looked up once per process
    with ``GET /repos/{owner}/{repo}/installation`` and tokens are minted per
    installation. ``installation_id`` is kept for configuration compatibility
    and is not needed.

    A renamed repo is followed transparently: the old name's redirect is resolved to
    the canonical ``Owner/name`` once, the request retried there, and the alias kept
    in :attr:`renames` (old → new) for this process, so the tick can say so.
    """

    def __init__(
        self,
        api: str,
        app_id: str,
        installation_id: str,
        key_pem: str,
        timeout: float = 10.0,
        *,
        max_rps: float = 12.0,
        reserve: int = 3000,
        before_request=None,
    ):
        self.api = api.rstrip("/")
        self.app_id = app_id
        self.installation_id = installation_id
        self._key = key_pem
        # owner (lowercase) -> installation id / token / expiry
        self._installations: dict[str, str] = {}
        self._tokens: dict[str, tuple[str, float]] = {}
        self.renames: dict[str, str] = {}
        # Thread-safe: a tick reads many repos at once (tick.WATCH_GH_WORKERS). The lock guards
        # installation lookups, token minting and the rename map; httpx.Client is thread-safe.
        self._lock = threading.RLock()
        self._max_rps, self._reserve = max_rps, reserve
        self._budgets: dict[str, _Budget] = {}
        self.requests = 0  # REST/GraphQL requests sent with an installation token
        # time.monotonic() after which paced reads give up (set per tick); None = no limit
        self.deadline: float | None = None
        self._http = httpx.Client(
            timeout=timeout,
            event_hooks={"request": [lambda request: _before_send(before_request)]},
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "roadrunner-outage-watcher",
            },
        )

    @classmethod
    def from_b64(cls, api: str, app_id: str, installation_id: str, key_b64: str, **kw: Any) -> GitHubApp:
        return cls(api, app_id, installation_id, base64.b64decode(key_b64).decode(), **kw)

    def budget_remaining(self) -> int | None:
        """Lowest ``x-ratelimit-remaining`` seen across installations (None = no answer yet)."""
        known = [b.remaining for b in self._budgets.values() if b.remaining is not None]
        return min(known) if known else None

    def close(self) -> None:
        self._http.close()

    def _jwt(self) -> str:
        now = int(time.time())
        try:
            return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self._key, algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError) as e:
            raise GitHubError(f"GitHub App key unusable: {type(e).__name__}") from e

    def _installation(self, repo: str) -> str:
        owner = repo.split("/", 1)[0].lower()
        if owner in self._installations:
            return self._installations[owner]
        with self._lock:
            if owner not in self._installations:
                self._installations[owner] = self._lookup_installation(repo)
            return self._installations[owner]

    def _lookup_installation(self, repo: str) -> str:
        try:
            jwt_auth = {"Authorization": f"Bearer {self._jwt()}"}
            r = self._http.get(f"{self.api}/repos/{repo}/installation", headers=jwt_auth)
            if r.status_code in MOVED and r.headers.get("location"):  # renamed repo
                r = self._http.get(f"{self.api}{httpx.URL(r.headers['location']).path}", headers=jwt_auth)
        except httpx.HTTPError as e:
            raise GitHubError(f"find installation for {repo}: {type(e).__name__}") from e
        if r.status_code == 404:
            raise GitHubError(f"GitHub App is not installed on {repo}", 404)
        if r.status_code >= 300:
            raise GitHubError(f"find installation for {repo}: HTTP {r.status_code}")
        return str(r.json()["id"])

    def _budget(self, repo: str) -> _Budget:
        """The budget of the repo owner's installation (one installation per owner)."""
        owner = repo.split("/", 1)[0].lower()
        with self._lock:
            if owner not in self._budgets:
                self._budgets[owner] = _Budget(self._max_rps, self._reserve)
            return self._budgets[owner]

    def _auth(self, repo: str) -> dict[str, str]:
        inst = self._installation(repo)
        with self._lock:
            return self._auth_locked(inst)

    def _auth_locked(self, inst: str) -> dict[str, str]:
        tok, exp = self._tokens.get(inst, (None, 0.0))
        if not tok or time.time() > exp - 120:
            try:
                r = self._http.post(
                    f"{self.api}/app/installations/{inst}/access_tokens",
                    headers={"Authorization": f"Bearer {self._jwt()}"},
                )
            except httpx.HTTPError as e:
                raise GitHubError(f"mint installation token: {type(e).__name__}") from e
            if r.status_code >= 300:
                raise GitHubError(f"mint installation token: HTTP {r.status_code}")
            body = r.json()
            tok = body["token"]
            exp = _ts(body["expires_at"]).timestamp() if body.get("expires_at") else time.time() + 3000
            self._tokens[inst] = (tok, exp)
        return {"Authorization": f"Bearer {tok}"}

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        # Every path is /repos/{owner}/{repo}/…: the token is the repo owner's installation.
        parts = path.split("/")
        repo = f"{parts[2]}/{parts[3]}" if len(parts) > 3 and parts[1] == "repos" else ""
        if not repo:
            raise GitHubError(f"{method} {path}: not a repository path")
        rest = "".join("/" + p for p in parts[4:])
        canon = self.renames.get(repo, repo)
        r = self._send(method, f"/repos/{canon}{rest}", canon, **kw)
        if r.status_code in MOVED and canon == repo:
            canon = self._resolve_rename(repo, r.headers.get("location", ""))
            r = self._send(method, f"/repos/{canon}{rest}", canon, **kw)
        if r.status_code >= 300:
            raise GitHubError(f"{method} {path}: HTTP {r.status_code}")
        return r.json() if r.content else None

    def _send(self, method: str, path: str, repo: str, **kw: Any) -> httpx.Response:
        budget = self._budget(repo)
        budget.acquire(self.deadline)
        with self._lock:
            self.requests += 1
        try:
            r = self._http.request(method, f"{self.api}{path}", headers=self._auth(repo), **kw)
        except httpx.HTTPError as e:
            raise GitHubError(f"{method} {path}: {type(e).__name__}") from e
        budget.observe(r.headers)
        return r

    def _resolve_rename(self, repo: str, location: str) -> str:
        """Old ``Owner/name`` → the canonical one, from the redirect's /repositories/{id}."""
        m = re.search(r"/repositories/(\d+)", location)
        if not m:
            raise GitHubError(f"{repo} moved, but the redirect names no repository id")
        try:
            r = self._http.get(f"{self.api}/repositories/{m[1]}", headers=self._auth(repo))
        except httpx.HTTPError as e:
            raise GitHubError(f"GET /repositories/{m[1]}: {type(e).__name__}") from e
        if r.status_code >= 300:
            raise GitHubError(f"GET /repositories/{m[1]} ({repo} moved): HTTP {r.status_code}")
        with self._lock:
            self.renames[repo] = r.json()["full_name"]
            return self.renames[repo]

    def main_head(self, rc: RepoConfig) -> MainHead:
        c = self._req("GET", f"/repos/{rc.repo}/commits/{rc.deploy_branch}")
        files = c.get("files")
        committer = (c.get("commit") or {}).get("committer") or {}
        return MainHead(
            sha=c["sha"],
            message=(c.get("commit", {}).get("message") or "").split("\n")[0][:200],
            files=tuple(f["filename"] for f in files) if files is not None and len(files) < 300 else None,
            actions_bot=((c.get("committer") or {}).get("login") in ACTIONS_BOT_LOGINS)
            or (str(committer.get("email") or "").lower() in ACTIONS_BOT_EMAILS),
        )

    def main_shas(self, rcs: list[RepoConfig]) -> dict[str, str]:
        """repo → deploy-branch HEAD sha, one GraphQL query per owner (cost 1, GraphQL budget).

        Replaces one REST ``commits/main`` call per repo and tick for HEADs that are
        already settled. Repos GraphQL cannot resolve are left out (the caller falls
        back to :meth:`main_head`).
        """
        by_owner: dict[str, list[RepoConfig]] = {}
        for rc in rcs:
            by_owner.setdefault(rc.repo.split("/", 1)[0], []).append(rc)
        out: dict[str, str] = {}
        for group in by_owner.values():
            parts = []
            for i, rc in enumerate(group):
                owner, name = self.renames.get(rc.repo, rc.repo).split("/", 1)
                ref = f"refs/heads/{rc.deploy_branch}"
                parts.append(
                    f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                    f"{{ nameWithOwner ref(qualifiedName: {json.dumps(ref)}) {{ target {{ oid }} }} }}"
                )
            self._budget(group[0].repo).acquire(self.deadline)
            with self._lock:
                self.requests += 1
            try:
                r = self._http.post(
                    f"{self.api}/graphql",
                    headers=self._auth(group[0].repo),
                    json={"query": "query { " + " ".join(parts) + " }"},
                )
            except httpx.HTTPError as e:
                raise GitHubError(f"POST /graphql: {type(e).__name__}") from e
            if r.status_code >= 300:
                raise GitHubError(f"POST /graphql: HTTP {r.status_code}")
            data = (r.json() or {}).get("data") or {}
            for i, rc in enumerate(group):
                node = data.get(f"r{i}") or {}
                full = node.get("nameWithOwner")
                if full and full.lower() != self.renames.get(rc.repo, rc.repo).lower():
                    with self._lock:
                        self.renames[rc.repo] = full  # GraphQL followed a rename
                oid = (((node.get("ref") or {}).get("target")) or {}).get("oid")
                if oid:
                    out[rc.repo] = oid
        return out

    @staticmethod
    def _run(r: dict) -> Run:
        return Run(
            id=r["id"],
            head_sha=r["head_sha"],
            status=r["status"],
            conclusion=r.get("conclusion"),
            created_at=_ts(r["created_at"]),
            event=r.get("event", ""),
            run_attempt=r.get("run_attempt") or 1,
            workflow_path=r.get("path", ""),
            html_url=r.get("html_url", ""),
            updated_at=_ts(r["updated_at"]) if r.get("updated_at") else None,
            head_branch=r.get("head_branch", ""),
        )

    def raw_deploy_runs(
        self, rc: RepoConfig, per_page: int = 50, *, head_sha: str | None = None, active_only: bool = False
    ) -> list[Run]:
        """Raw workflow runs, separate from qualified status-wrapper deploy evidence.

        Preserve the legacy newest-page read. Exact-SHA and active-state queries
        paginate so unrelated/skipped wrappers cannot hide a deploy or queued owner.
        """
        runs: dict[int, Run] = {}
        for wf in rc.deploy_workflows:
            for state in sorted(ACTIVE_RUN_STATES) if active_only else (None,):
                page = 1
                while True:
                    params: dict = {"per_page": per_page}
                    if head_sha is not None:
                        params["head_sha"] = head_sha
                    if state is not None:
                        params["status"] = state
                    if head_sha is not None or active_only:
                        params["page"] = page
                    d = self._req("GET", f"/repos/{rc.repo}/actions/workflows/{wf}/runs", params=params)
                    rows = d.get("workflow_runs", [])
                    for r in rows:
                        if r.get("event") in IGNORED_RUN_EVENTS:
                            continue
                        runs[r["id"]] = self._run(r)
                    if not (head_sha is not None or active_only) or len(rows) < per_page:
                        break
                    page += 1
        return sorted(runs.values(), key=lambda r: r.created_at, reverse=True)

    def deploy_runs(self, rc: RepoConfig, per_page: int = 50, *, head_sha: str | None = None) -> list[Run]:
        """Deployment evidence; status callers need real jobs or exact live-SHA proof."""
        if not rc.status_contexts:
            return self.raw_deploy_runs(rc, per_page)
        head_sha = head_sha or self.main_head(rc).sha
        # Current-SHA history plus active owners for ANY SHA. The guard reads raw
        # active runs separately: queued wrappers without jobs must remain cancellable.
        by_id = {r.id: r for r in self.raw_deploy_runs(rc, per_page, head_sha=head_sha)}
        by_id.update({r.id: r for r in self.raw_deploy_runs(rc, per_page, active_only=True)})
        live: dict = {}
        qualified = [
            evidence
            for run in sorted(by_id.values(), key=lambda r: r.created_at, reverse=True)
            if (evidence := self._status_deploy(rc, run, live)) is not None
        ]
        proven = {r.head_sha for r in qualified if r.deployment in {"deployed", "already_live"}}
        # One uncertain wrapper must not discard independent job evidence, nor
        # abort sampling before the guard can inspect its raw queued owners.
        return [r for r in qualified if r.deployment != "unknown" or r.head_sha not in proven]

    def _status_deploy(self, rc: RepoConfig, run: Run, live: dict) -> Run | None:
        """Ignore unrelated/failed/skipped status gates, not actual deploy/verify jobs.

        Queued/running eligible gates own the deployment too (e.g. waiting for CAD).
        A terminal wrapper alone is never success evidence.
        """
        if run.head_branch != rc.deploy_branch or run.conclusion == "skipped":
            return None  # all jobs skipped: an unrelated status, not an already-live gate
        raw = self._req("GET", f"/repos/{rc.repo}/actions/runs/{run.id}/jobs", params={"per_page": 100})
        jobs = {str(j.get("name") or "").casefold(): j for j in raw.get("jobs") or []}
        deploy = jobs.get("deploy / deploy") or {}
        verify = jobs.get("deploy / verify") or {}
        gate = jobs.get("gate") or {}
        actual = [j for j in (deploy, verify) if j and j.get("conclusion") != "skipped"]
        if actual:
            verified = all(
                j.get("status") == "completed" and j.get("conclusion") == "success" for j in (deploy, verify)
            )
            evidence = "deployed" if verified else "active" if run.status != "completed" else "failed"
        elif gate.get("status") in {"queued", "in_progress", "waiting", "pending", "requested"}:
            evidence = "active"
        elif gate.get("conclusion") == "success" and run.status == "completed":
            url = STATUS_DEPLOY_HEALTH.get(rc.repo.casefold())
            if not url:
                return None  # no reviewed live-SHA contract for this caller
            if url not in live:
                try:
                    response = httpx.get(url, timeout=8.0)
                    response.raise_for_status()
                    live[url] = response.json()
                except (httpx.HTTPError, ValueError):
                    live[url] = "unreadable"
            health = live[url]
            if health == "unreadable":
                return replace(run, deployment="unknown", conclusion=None)
            if not isinstance(health, dict) or health.get("commit") != run.head_sha:
                return None
            evidence = "already_live"
        else:
            return None
        # Downstream hand-off uses conclusion; never let a green skipped wrapper
        # become run_ok unless actual deploy/verify or exact live-SHA proof qualified.
        return replace(
            run,
            deployment=evidence,
            conclusion="success"
            if evidence in {"deployed", "already_live"}
            else "failure"
            if run.status == "completed"
            else None,
        )

    def deployment_succeeded(self, rc: RepoConfig, run: Run) -> bool:
        """Reviewed chained callers settle only after actual deploy AND verification jobs.

        A workflow_run gate can exit green while its reusable deploy is skipped.
        Wrapper conclusion alone is never deployment evidence for these callers.
        """
        if run.status != "completed" or run.conclusion != "success" or run.head_branch != rc.deploy_branch:
            return False
        if rc.status_contexts:
            return run.deployment in {"deployed", "already_live"}
        raw = self._req("GET", f"/repos/{rc.repo}/actions/runs/{run.id}/jobs", params={"per_page": 100})
        jobs = raw.get("jobs") or []
        required = {}
        for job in jobs:
            name = (job.get("name") or "").casefold()
            if name in {"deploy / deploy", "deploy / verify"}:
                required[name] = job
        return len(required) == 2 and all(
            job.get("status") == "completed" and job.get("conclusion") == "success" for job in required.values()
        )

    def trigger_runs(self, rc: RepoConfig, sha: str) -> list[Run]:
        """Runs of the repo's ``after`` workflows (what its workflow_run deploy waits
        for) for one commit, without PR runs."""
        if rc.status_contexts:
            return self._status_triggers(rc, sha)
        out: list[Run] = []
        for wf in rc.after:
            d = self._req(
                "GET", f"/repos/{rc.repo}/actions/workflows/{wf}/runs", params={"head_sha": sha, "per_page": 20}
            )
            out += [self._run(r) for r in d.get("workflow_runs", []) if r.get("event") not in IGNORED_RUN_EVENTS]
        return out

    def _status_triggers(self, rc: RepoConfig, sha: str) -> list[Run]:
        """Latest commit status per configured context; paginated, exact-SHA read.

        Combined status returns one latest entry/context, unlike /statuses history.
        Adapt to the probe's trigger contract without changing workflow-run policy.
        """
        latest = {}
        page = 1
        while True:
            raw = self._req("GET", f"/repos/{rc.repo}/commits/{sha}/status", params={"per_page": 100, "page": page})
            if not isinstance(raw, dict) or raw.get("sha") != sha or not isinstance(raw.get("statuses"), list):
                raise GitHubError("invalid exact-SHA commit status listing")
            for status in raw["statuses"]:
                context = status.get("context")
                if context in rc.status_contexts:
                    latest.setdefault(context, status)
            if len(raw["statuses"]) < 100:
                break
            page += 1
        out = []
        for context, status in latest.items():
            state = status.get("state")
            if state not in {"pending", "success", "failure", "error"}:
                raise GitHubError("invalid prerequisite commit status state")
            out.append(
                Run(
                    id=status["id"],
                    head_sha=sha,
                    status="pending" if state == "pending" else "completed",
                    conclusion=None if state == "pending" else state,
                    created_at=_ts(status.get("created_at")) or now_utc(),
                    updated_at=_ts(status.get("updated_at")),
                    workflow_path=f"status:{context}",
                    event="status",
                    head_branch=rc.deploy_branch,
                )
            )
        return out

    def required_ci_state(self, rc: RepoConfig, sha: str) -> dict:
        """All configured deployment prerequisites, for the actual SHA and branch.

        Unifi requires push runs; AutoGen preserves its original any-event Tests
        policy. A passing old attempt cannot mask a newer pending or failing run.
        Unknown completion time never starts the missing-deploy clock.
        """
        if rc.status_contexts:
            runs = self._status_triggers(rc, sha)
            if any(r.conclusion in {"failure", "error"} for r in runs):
                return {"state": "failed", "detail": "required commit status failed", "ready_at": None}
            if len(runs) != len(rc.status_contexts) or any(
                r.conclusion != "success" or r.updated_at is None for r in runs
            ):
                return {"state": "waiting", "detail": "waiting for required commit status success", "ready_at": None}
            return {
                "state": "ready",
                "detail": "all exact-SHA commit statuses passed",
                "ready_at": max(r.updated_at for r in runs),
            }
        # AutoGen's original Tests workflow_run has no event filter; unifi
        # explicitly requires push runs. Preserve those actual policies.
        any_event = rc.repo.casefold() == "acme-org/build-matrix-service"
        done = []
        for wf in rc.after:
            raw = self._req(
                "GET",
                f"/repos/{rc.repo}/actions/workflows/{wf}/runs",
                params={
                    "head_sha": sha,
                    "branch": rc.deploy_branch,
                    "per_page": 50,
                    **({} if any_event else {"event": "push"}),
                },
            )
            runs = [
                self._run(r)
                for r in raw.get("workflow_runs", [])
                if r.get("head_sha") == sha
                and r.get("head_branch") == rc.deploy_branch
                and (any_event or r.get("event") == "push")
            ]
            if not runs:
                return {"state": "waiting", "detail": f"{wf}: no exact-SHA branch push run", "ready_at": None}
            latest = max(runs, key=lambda r: (r.updated_at or r.created_at, r.id))
            if latest.status != "completed":
                return {"state": "waiting", "detail": f"{wf}: {latest.status}", "ready_at": None}
            if latest.conclusion != "success":
                return {"state": "failed", "detail": f"{wf}: {latest.conclusion}", "ready_at": None}
            if latest.updated_at is None:
                return {"state": "waiting", "detail": f"{wf}: completion time unknown", "ready_at": None}
            done.append(latest.updated_at)
        return {
            "state": "ready",
            "detail": "all exact-SHA branch deployment gates passed",
            "ready_at": max(done) if done else None,
        }

    def queued_runs(
        self, rc: RepoConfig, hosted_check_after: timedelta | None = None, max_age: timedelta | None = None
    ) -> list[Run]:
        """Queued runs of the repo. Runs queued longer than ``hosted_check_after``
        are kept only if a queued job waits for a GitHub-hosted runner (or GitHub
        has not created jobs yet): a backlog on self-hosted runners, busy or
        offline lab pools, must never read as a GitHub Actions outage."""
        d = self._req("GET", f"/repos/{rc.repo}/actions/runs", params={"status": "queued", "per_page": 50})
        out = []
        now = now_utc()
        for raw in d.get("workflow_runs", []):
            r = self._run(raw)
            if max_age is not None and now - r.created_at >= max_age:
                out.append(r)  # zombie: kept for the probe's count, no jobs lookup
                continue
            if hosted_check_after is not None and now - r.created_at >= hosted_check_after:
                if not self._waits_on_github(rc, r.id):
                    continue
            out.append(r)
        return out

    def _waits_on_github(self, rc: RepoConfig, run_id: int) -> bool:
        try:
            d = self._req("GET", f"/repos/{rc.repo}/actions/runs/{run_id}/jobs", params={"per_page": 100})
        except GitHubError:
            return True  # unknown: keep the historical behaviour (count it)
        jobs = [j for j in d.get("jobs", []) if j.get("status") in ("queued", "waiting", "pending")]
        if not d.get("jobs"):
            return True  # GitHub has not even created the jobs
        for j in jobs:
            labels = [str(x).lower() for x in j.get("labels") or []]
            if "self-hosted" in labels:
                continue
            if any(lb.startswith(HOSTED_LABEL_PREFIXES) for lb in labels):
                return True
        return False

    def run(self, rc: RepoConfig, run_id: int) -> Run:
        return self._run(self._req("GET", f"/repos/{rc.repo}/actions/runs/{run_id}"))

    def job_count(self, rc: RepoConfig, run_id: int) -> int:
        """How many jobs GitHub created for a run (every attempt). One cheap read; see
        :func:`ghost_runs`. Raises GitHubError when the answer carries no count."""
        d = self._req("GET", f"/repos/{rc.repo}/actions/runs/{run_id}/jobs", params={"filter": "all", "per_page": 1})
        n = (d or {}).get("total_count")
        if not isinstance(n, int):
            raise GitHubError(f"run {run_id} jobs: no total_count")
        return n

    def failsafe_state(self, rc: RepoConfig, sha: str) -> str:
        """Latest ci/failsafe-deploy status on sha ('' if none)."""
        for s in self._req("GET", f"/repos/{rc.repo}/commits/{sha}/statuses", params={"per_page": 100}) or []:
            if s.get("context") == FAILSAFE_CONTEXT:
                return s.get("state", "")
        return ""

    def is_older(self, rc: RepoConfig, sha: str, than: str) -> bool:
        """True if `than` is strictly ahead of `sha` (sha is an ancestor)."""
        d = self._req("GET", f"/repos/{rc.repo}/compare/{sha}...{than}", params={"per_page": 1})
        return d.get("status") == "ahead"

    def cancel(self, rc: RepoConfig, run_id: int) -> None:
        self._req("POST", f"/repos/{rc.repo}/actions/runs/{run_id}/cancel")

    def workflow_state(self, rc: RepoConfig, workflow: str) -> str:
        """GitHub's state of a workflow file: active | disabled_manually | disabled_inactivity |
        …; ``not_found`` when the repo has no such workflow."""
        try:
            d = self._req("GET", f"/repos/{rc.repo}/actions/workflows/{workflow}")
        except GitHubError as e:
            if "HTTP 404" in str(e):
                return "not_found"
            raise
        return str((d or {}).get("state") or "unknown")

    def set_workflow(self, rc: RepoConfig, workflow: str, enabled: bool) -> None:
        """Enable or disable a workflow (needs actions:write; idempotent on GitHub's side)."""
        self._req("PUT", f"/repos/{rc.repo}/actions/workflows/{workflow}/{'enable' if enabled else 'disable'}")

    def dispatch(self, rc: RepoConfig, workflow: str, ref: str) -> bool:
        """Dispatch a branch/tag (GitHub rejects raw SHAs). False on HTTP 422.

        The resulting run uses the branch HEAD when GitHub accepts it, not a pinned
        requested commit. Callers must check/reconcile actual SHA rather than claim
        immutable-SHA dispatch semantics.
        """
        try:
            self._req("POST", f"/repos/{rc.repo}/actions/workflows/{workflow}/dispatches", json={"ref": ref})
        except GitHubError as e:
            if "HTTP 422" in str(e):
                return False
            raise
        return True

    def rerun(self, rc: RepoConfig, run_id: int) -> None:
        self._req("POST", f"/repos/{rc.repo}/actions/runs/{run_id}/rerun")


def ghost_runs(gh: Any, rc: RepoConfig, runs: list[Run], now: datetime, after: timedelta) -> frozenset[int]:
    """Ids of GitHub "ghost" runs: ``queued`` at least ``after`` and GitHub never created a
    job for them. Seen when a workflow is dispatched seconds after it was enabled: the run
    stays queued forever and GitHub refuses to cancel it (HTTP 409) or delete it (403), so it
    must not count as an active deploy. Only queued runs that old are read (rare: one jobs
    call each); an unreadable count is not a ghost (fail closed)."""
    read = getattr(gh, "job_count", None)
    if read is None:
        return frozenset()
    out = set()
    for r in runs:
        if r.status != "queued" or now - r.created_at < after:
            continue
        try:
            if read(rc, r.id) == 0:
                out.add(r.id)
        except GitHubError:
            continue
    return frozenset(out)


# --------------------------------------------------------------------------- Woodpecker


class WoodpeckerError(RuntimeError):
    pass


class Woodpecker:
    def __init__(self, base_url: str, token: str, timeout: float = 10.0, *, before_request=None):
        self.base = base_url.rstrip("/")
        self._http = httpx.Client(
            timeout=timeout,
            headers={"Authorization": f"Bearer {token}"},
            event_hooks={"request": [lambda request: _before_send(before_request)]},
        )

    def close(self) -> None:
        self._http.close()

    def _req(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            r = self._http.request(method, f"{self.base}/api{path}", **kw)
        except httpx.HTTPError as e:
            raise WoodpeckerError(f"{method} {path}: {type(e).__name__}") from e
        if r.status_code >= 300:
            raise WoodpeckerError(f"{method} {path}: HTTP {r.status_code}")
        return r

    def repo_id(self, full_name: str) -> int:
        return int(self._req("GET", f"/repos/lookup/{full_name}").json()["id"])

    def set_secret(self, repo_id: int, value: str) -> None:
        body = {"value": value, "events": ["push", "manual"]}
        try:
            self._req("PATCH", f"/repos/{repo_id}/secrets/{SECRET_NAME}", json=body)
        except WoodpeckerError as e:
            if "HTTP 404" not in str(e):
                raise
            # Newly onboarded repo: create the switch (same name, events).
            self._req("POST", f"/repos/{repo_id}/secrets", json={"name": SECRET_NAME, **body})

    def pipelines(self, repo_id: int, per_page: int = 30) -> list[dict]:
        # Woodpecker's paging parameter is perPage (per_page is silently ignored).
        return self._req("GET", f"/repos/{repo_id}/pipelines", params={"perPage": per_page}).json() or []

    def queue_running(self) -> frozenset[str] | None:
        """Workflow (task) ids the queue has handed to agents; None if unreadable
        (needs an admin token)."""
        try:
            info = self._req("GET", "/queue/info").json() or {}
        except (WoodpeckerError, ValueError):
            return None
        return frozenset(str(t.get("id")) for t in info.get("running") or [] if t.get("id") is not None)

    def busy_agents(self) -> frozenset[int]:
        """Ids of agents running a workflow right now (queue info; admin token)."""
        info = self._req("GET", "/queue/info").json() or {}
        return frozenset(int(t["agent_id"]) for t in info.get("running") or [] if t.get("agent_id"))

    def agents(self) -> list[dict]:
        """Every registered agent (admin token): name, capacity, last_contact (epoch s), no_schedule."""
        return self._req("GET", "/agents", params={"perPage": 50}).json() or []

    def agent(self, agent_id: int) -> dict:
        """One agent as Woodpecker stores it (admin token; carries the agent token: never log it)."""
        return self._req("GET", f"/agents/{agent_id}").json() or {}

    def patch_agent(self, agent_id: int, body: dict) -> dict:
        """PATCH /agents/:id replaces name, filters and no_schedule all at once: send the whole
        agent (GET, modify, PATCH back), never a partial body."""
        return self._req("PATCH", f"/agents/{agent_id}", json=body).json() or {}

    def pipeline(self, repo_id: int, number: int) -> dict:
        """One pipeline with its workflows and their steps (``children``)."""
        return self._req("GET", f"/repos/{repo_id}/pipelines/{number}").json() or {}

    def step_log(self, repo_id: int, number: int, step_id: int) -> list[str]:
        """A step's log lines (Woodpecker returns base64 ``data`` entries)."""
        out = []
        for e in self._req("GET", f"/repos/{repo_id}/logs/{number}/{step_id}").json() or []:
            data = e.get("data") if isinstance(e, dict) else None
            if isinstance(data, str):
                try:
                    out.append(base64.b64decode(data, validate=True).decode("utf-8", "replace").rstrip("\n"))
                except ValueError:
                    out.append(data)
        return out

    def create_pipeline(self, repo_id: int, branch: str, variables: dict[str, str] | None = None) -> int | None:
        r = self._req(
            "POST",
            f"/repos/{repo_id}/pipelines",
            json={"branch": branch, "variables": variables or {"CI_FAILSAFE_TRIGGER": "outage-watcher"}},
        )
        if r.status_code == 204:  # Pipeline-Filtered: no workflow applies
            return None
        return r.json().get("number")

    # ---- Roadrunner onboarding (the token is rr-woodpecker-bot's, a Woodpecker admin)

    def lookup(self, full_name: str) -> dict | None:
        """The Woodpecker repo (active or not), or None if Woodpecker has never seen it."""
        try:
            r = self._http.get(f"{self.base}/api/repos/lookup/{full_name}")
        except httpx.HTTPError as e:
            raise WoodpeckerError(f"GET /repos/lookup/{full_name}: {type(e).__name__}") from e
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise WoodpeckerError(f"GET /repos/lookup/{full_name}: HTTP {r.status_code}")
        return r.json()

    def user(self) -> dict:
        return self._req("GET", "/user").json()

    def activate(self, forge_id: int) -> dict:
        """Activate a repo as the token's user; Woodpecker creates the GitHub webhook
        (needs GitHub admin on the repo)."""
        try:
            r = self._http.post(f"{self.base}/api/repos", params={"forge_remote_id": str(forge_id)})
        except httpx.HTTPError as e:
            raise WoodpeckerError(f"POST /repos: {type(e).__name__}") from e
        if r.status_code >= 300:
            raise WoodpeckerError(f"POST /repos: HTTP {r.status_code}: {r.text.strip()[:200]}")
        return r.json()

    def patch_repo(self, repo_id: int, body: dict) -> dict:
        return self._req("PATCH", f"/repos/{repo_id}", json=body).json()

    def chown(self, repo_id: int) -> dict:
        return self._req("POST", f"/repos/{repo_id}/chown").json()

    def deactivate(self, repo_id: int) -> None:
        self._req("DELETE", f"/repos/{repo_id}", params={"remove": "false"})

    def org_secret_names(self, org: str) -> set[str] | None:
        """Names of the org's Woodpecker secrets (values are never returned); None if unknown."""
        try:
            oid = self._req("GET", f"/orgs/lookup/{org}").json()["id"]
            return {x.get("name") for x in self._req("GET", f"/orgs/{oid}/secrets").json() or []}
        except (WoodpeckerError, KeyError, ValueError):
            return None


def now_utc() -> datetime:
    return datetime.now(UTC)

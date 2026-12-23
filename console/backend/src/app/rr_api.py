"""Roadrunner build status for coding agents (``gh roadrunner`` / ``gh rr``, acme-org/gh-roadrunner).

    GET  /api/rr/status  ?repo=Owner/name [&sha=… | &pr=N | &branch=…]   (default: the default branch's HEAD)
    GET  /api/rr/logs    ?repo=Owner/name [&pipeline=N] [&step=name|workflow/name|id] [&lines=200] [&sha|pr|branch]
    POST /api/rr/rerun   {"repo": "Owner/name", "pipeline": N}   (or sha/pr/branch: that commit's newest pipeline)
    POST /api/rr/cancel  {"repo": "Owner/name", "pipeline": N}   (or sha/pr/branch: that commit's newest running one)
    POST /api/rr/setup   {"repo": "Owner/name"}   (manual APP_SETUP=1 pipeline on the default branch)

Auth is the caller's own GitHub token (``Authorization: Bearer $(gh auth token)``; the edge's
``api_auth: both`` passes Bearer requests straight to the app). The console asks GitHub whether that
person can read (status, logs) or write (rerun, cancel, setup) the repo and caches the answer in memory for
``RR_API_AUTH_TTL_S`` (5 min) under an HMAC of the token with a per-process key: the token is
used for the caller's own GitHub reads (permission, PR/branch → commit, commit statuses, and the
setup-file check), never stored, never logged, never returned. Woodpecker is read and written with
the console's own token, so it sees only the bot: the ``rr_rerun``, ``rr_cancel`` and ``rr_setup`` log
lines record who reran, cancelled or started setup (GitHub login, repo, pipeline).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from app.services.pipelines import _decode, to_detail
from app.upstreams.base import Upstream, UpstreamError
from app.util import as_int, seconds_between

log = structlog.get_logger("rr_api")

REPO_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
PIPELINE_URL_RE = re.compile(r"/repos/(\d+)/pipeline/(\d+)")

ACTIVE = {"pending", "running"}
FAILED = {"failure", "error", "killed", "declined"}
MAX_PIPELINES = 8
LIST_PAGE = 50
DEFAULT_LOG_LINES = 200
MAX_LOG_LINES = 5000


def _has_app_setup_variable(raw: Any) -> bool:
    """Whether a Woodpecker pipeline's variables set APP_SETUP to exactly ``1``."""
    if isinstance(raw, dict):
        return str(raw.get("APP_SETUP") or "").strip() == "1"
    if isinstance(raw, list):
        return any(
            isinstance(item, dict) and item.get("name") == "APP_SETUP" and str(item.get("value") or "").strip() == "1"
            for item in raw
        )
    return False


MODE_NOTES = {
    "primary": "Roadrunner builds and deploys this repo (every push to main); GitHub Actions has at most a manual "
    "emergency deploy.",
    "ci": "Roadrunner runs this repo's checks (no deploy).",
    "failsafe": "Roadrunner runs CI here; GitHub Actions still deploys, and Roadrunner's deploy step is the "
    "failsafe (it deploys only while the failsafe switch is on).",
    "ci-only": "Roadrunner runs this repo's CI; deploys happen elsewhere.",
    "roadrunner-first": "Roadrunner deploys; GitHub Actions is the automatic fallback.",
}


def _when(t: Any) -> str:
    if isinstance(t, datetime):
        if t.tzinfo is not None:
            t = t.astimezone(UTC)
        return t.strftime("%Y-%m-%d %H:%M UTC")
    return str(t)


def lane_state_note(lane: dict | None) -> str:
    """The live fallback/hold state of a watch_repo_lanes row, as a sentence ('' if none)."""
    if not lane or lane.get("fallback_since") is None:
        return ""
    since = _when(lane["fallback_since"])
    reason = f" ({lane['fallback_reason']})" if lane.get("fallback_reason") else ""
    if lane.get("fallback_cause") == "fleet":
        return (
            f"Fleet switch on GitHub Actions: GitHub Actions deploying since {since}{reason}; "
            "back on Roadrunner when the fleet switch is (gh rr mode)."
        )
    if lane.get("fallback_cause") == "outage" and not lane.get("held"):
        return f"Automatic failover (Roadrunner was down): GitHub Actions deploying since {since}{reason}."
    if lane.get("held"):
        return (
            f"Held on GitHub Actions after repeated fallbacks: GitHub Actions deploying since {since}{reason}; "
            "an operator must re-arm Roadrunner-first."
        )
    return f"In fallback: GitHub Actions deploying since {since}{reason}."


def describe_mode(registry: dict | None, lane: dict | None, watched: bool) -> tuple[str, str]:
    """(mode, note) for a repo from its roadrunner_repos row, watch_repo_lanes row and
    WATCH_REPOS membership. A roadrunner_first lane is Roadrunner-deployed by default with
    GitHub Actions only as the automatic fallback; gha_first WATCH_REPOS repos are failsafe."""
    if registry and registry.get("mode"):
        mode = str(registry["mode"])
        extra = lane_state_note(lane)
        note = MODE_NOTES.get(mode, "")
        return mode, f"{note} {extra}".strip()
    if lane and lane.get("mode") == "roadrunner_first":
        return "roadrunner-first", f"{MODE_NOTES['roadrunner-first']} {lane_state_note(lane)}".strip()
    if watched:
        return "failsafe", MODE_NOTES["failsafe"]
    return "ci-only", MODE_NOTES["ci-only"]


class RRError(Exception):
    """An answer for the caller: HTTP status + machine code + one human sentence."""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def body(self) -> dict:
        return {"error": self.code, "message": self.message, **self.extra}


# --------------------------------------------------------------------------- small pieces


class TTLCache:
    def __init__(self, max_items: int = 4096, clock: Callable[[], float] = time.monotonic):
        self._d: dict[Any, tuple[float, Any]] = {}
        self._max = max_items
        self._clock = clock

    def get(self, key: Any) -> Any:
        hit = self._d.get(key)
        if hit is None:
            return None
        if hit[0] <= self._clock():
            self._d.pop(key, None)
            return None
        return hit[1]

    def put(self, key: Any, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        now = self._clock()
        self._d[key] = (now + ttl, value)
        if len(self._d) > self._max:
            for k in [k for k, v in self._d.items() if v[0] <= now] or list(self._d)[: self._max // 4]:
                self._d.pop(k, None)


class RateLimiter:
    """Token bucket per key: ``burst`` requests at once, refilled at ``per_s``."""

    def __init__(self, burst: float, per_s: float, clock: Callable[[], float] = time.monotonic):
        self.burst = burst
        self.per_s = per_s
        self._b: dict[str, tuple[float, float]] = {}
        self._clock = clock

    def take(self, key: str) -> float | None:
        """None if allowed, else seconds until the next request would be."""
        now = self._clock()
        tokens, at = self._b.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - at) * self.per_s)
        if tokens < 1:
            self._b[key] = (tokens, now)
            return (1 - tokens) / self.per_s if self.per_s > 0 else 3600.0
        self._b[key] = (tokens - 1, now)
        if len(self._b) > 10_000:
            self._b.clear()
        return None


def bearer_token(authorization: str | None) -> str:
    scheme, _, tok = (authorization or "").partition(" ")
    tok = tok.strip()
    if scheme.lower() not in ("bearer", "token") or not tok:
        raise RRError(
            401,
            "missing_token",
            "Send your GitHub token: `Authorization: Bearer $(gh auth token)` (the gh roadrunner extension does).",
        )
    return tok


@dataclass
class Caller:
    login: str
    permission: str  # admin | write | read
    repo: str  # GitHub's canonical Owner/name
    default_branch: str


@dataclass
class Target:
    kind: str  # sha | pr | branch
    ref: str
    sha: str
    pr: dict | None = None
    statuses: list[dict] = field(default_factory=list)


def _perm(p: dict | None) -> str | None:
    p = p or {}
    if p.get("admin") or p.get("maintain") or p.get("push"):
        return "admin" if p.get("admin") else "write"
    if p.get("pull") or p.get("triage"):
        return "read"
    return None


def overall(pipelines: list[dict]) -> str:
    """One word for a commit: the newest pipeline's outcome, unless any pipeline is still going."""
    if not pipelines:
        return "none"
    states = [p["status"] for p in pipelines]
    if "running" in states:
        return "running"
    if "pending" in states:
        return "pending"
    newest = pipelines[0]["status"]
    if newest == "blocked":
        return "blocked"
    if newest in FAILED:
        return "failure"
    if newest in ("success", "skipped"):
        return "success"
    return newest


def pick_step(pipeline: dict, want: str | None) -> tuple[dict, dict] | None:
    """(workflow, step) for the logs endpoint. ``want``: step name, ``workflow/step``, or step id;
    default = the first failed step, else the running one, else the last real step."""
    flat = [(w, s) for w in pipeline.get("workflows") or [] for s in w.get("steps") or []]
    if not flat:
        return None
    if want:
        wf, _, name = want.rpartition("/")
        hits = [
            (w, s) for w, s in flat if s["name"].lower() == name.lower() and (not wf or w["name"].lower() == wf.lower())
        ]
        if not hits and want.isdigit():
            hits = [(w, s) for w, s in flat if s["id"] == int(want)]
        if not hits:
            return None
        failed = [h for h in hits if h[1]["state"] in FAILED]
        return (failed or hits)[0]
    for pred in (
        lambda s: s["state"] in FAILED and (s.get("exit_code") or 0) != 0,
        lambda s: s["state"] in FAILED,
        lambda s: s["state"] == "running",
    ):
        hits = [(w, s) for w, s in flat if pred(s)]
        if hits:
            return hits[0]
    real = [(w, s) for w, s in flat if s["state"] != "skipped" and s.get("type") != "clone"]
    return (real or flat)[-1]


# --------------------------------------------------------------------------- the service


class Roadrunner:
    def __init__(
        self,
        settings: Any,
        wp: Upstream,
        gh: httpx.AsyncClient,
        mode_of: Callable[[str], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.s = settings
        self.wp = wp
        self.gh = gh
        self.mode_of = mode_of or (lambda repo: "ci-only")
        self.clock = clock
        self._key = secrets.token_bytes(32)
        self.auth_ttl = float(settings.rr_api_auth_ttl_s)
        self._auth = TTLCache(clock=clock)
        self._gh_cache = TTLCache(clock=clock)
        self._mode = TTLCache(max_items=1024, clock=clock)
        self.read_limit = RateLimiter(settings.rr_api_read_burst, settings.rr_api_read_per_s, clock)
        self.rerun_limit = RateLimiter(settings.rr_api_rerun_burst, settings.rr_api_rerun_per_s, clock)
        self.cancel_limit = RateLimiter(settings.rr_api_cancel_burst, settings.rr_api_cancel_per_s, clock)
        self._setup_locks: dict[str, asyncio.Lock] = {}
        self.orgs = {o.strip().lower() for o in settings.rr_api_orgs.split(",") if o.strip()}

    async def aclose(self) -> None:
        await self.gh.aclose()

    # ---- GitHub, as the caller

    def _fp(self, token: str) -> str:
        return hmac.new(self._key, token.encode(), hashlib.sha256).hexdigest()

    async def _gh(self, token: str, path: str, accept: str = "application/vnd.github+json") -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci.example.com (roadrunner agent API)",
        }
        try:
            r = await self.gh.get(f"{self.s.github_api_url}{path}", headers=headers, timeout=10)
        except httpx.HTTPError as e:
            raise RRError(502, "github_unavailable", f"GitHub did not answer ({type(e).__name__}).") from None
        if r.status_code == 401:
            raise RRError(401, "bad_token", "GitHub rejected this token; run `gh auth login` (or `gh auth refresh`).")
        if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
            raise RRError(429, "github_rate_limited", "Your GitHub API rate limit is used up; try again later.")
        if r.status_code >= 500:
            raise RRError(502, "github_unavailable", f"GitHub returned HTTP {r.status_code}.")
        return r

    async def authorize(self, token: str, repo: str, need: str, action: str = "rerun") -> Caller:
        """Who the caller is and whether they may ``need`` (read|write) ``repo``; cached ~5 min.
        ``action`` names the write in the needs_write answer."""
        m = REPO_RE.match(repo or "")
        if not m:
            raise RRError(400, "bad_repo", "repo must be Owner/name, e.g. acme-org/web-app.")
        if m.group(1).lower() not in self.orgs:
            orgs = ", ".join(sorted(self.orgs))
            raise RRError(400, "unsupported_org", f"Roadrunner only builds repos in {orgs}.")
        fp = self._fp(token)
        key = (fp, repo.lower())
        hit = self._auth.get(key)
        if hit is None:
            hit = await self._verify(token, repo)
            self._auth.put(key, hit, self.auth_ttl if isinstance(hit, Caller) else min(60.0, self.auth_ttl))
        if isinstance(hit, RRError):
            raise hit
        if need == "write" and hit.permission not in ("write", "admin"):
            raise RRError(403, "needs_write", f"{hit.login} has read access to {hit.repo}; {action} needs write.")
        return hit

    async def _verify(self, token: str, repo: str) -> Caller | RRError:
        try:
            ur, rr = await asyncio.gather(self._gh(token, "/user"), self._gh(token, f"/repos/{repo}"))
        except RRError as e:
            if e.code == "bad_token":
                return e  # cached briefly: a bad token doesn't reach GitHub on every call
            raise
        if ur.status_code != 200:
            return RRError(401, "bad_token", "GitHub could not identify this token's user; run `gh auth login`.")
        login = str(ur.json().get("login") or "")
        if rr.status_code in (301, 302, 307, 308):
            # A transferred or renamed repo: GitHub answers the old name with a redirect to
            # /repositories/<id>. Follow it once, on the GitHub API host only.
            base = self.s.github_api_url.rstrip("/")
            loc = rr.headers.get("location", "")
            if loc.startswith(base + "/"):
                rr = await self._gh(token, loc[len(base) :])
        if rr.status_code != 200:
            who = login or "This token"
            return RRError(404, "no_access", f"{who} cannot read {repo} on GitHub (or it does not exist).")
        body = rr.json()
        perm = _perm(body.get("permissions"))
        if perm is None:
            return RRError(404, "no_access", f"{login} cannot read {repo} on GitHub.")
        full = str(body.get("full_name") or repo)
        if full.split("/", 1)[0].lower() not in self.orgs:
            orgs = ", ".join(sorted(self.orgs))
            return RRError(400, "unsupported_org", f"{repo} is now {full}; Roadrunner only builds repos in {orgs}.")
        return Caller(
            login=login,
            permission=perm,
            repo=full,
            default_branch=str(body.get("default_branch") or "main"),
        )

    async def _gh_json(self, token: str, path: str, ttl: float = 5.0) -> tuple[int, Any]:
        hit = self._gh_cache.get(path)
        if hit is not None:
            return hit
        r = await self._gh(token, path)
        try:
            out = (r.status_code, r.json())
        except ValueError:
            out = (r.status_code, None)
        if r.status_code in (200, 404, 422):
            self._gh_cache.put(path, out, ttl)
        return out

    async def resolve(self, token: str, caller: Caller, sha: str | None, pr: int | None, branch: str | None) -> Target:
        """The commit an agent means, plus its GitHub commit statuses (latest per context)."""
        given = [x for x in (sha, pr, branch) if x not in (None, "")]
        if len(given) > 1:
            raise RRError(400, "bad_target", "Give at most one of sha, pr, branch.")
        repo = caller.repo
        pr_info = None
        if pr is not None:
            code, body = await self._gh_json(token, f"/repos/{repo}/pulls/{int(pr)}")
            if code != 200 or not isinstance(body, dict):
                raise RRError(404, "unknown_pr", f"{repo} has no pull request #{pr}.")
            head = body.get("head") or {}
            pr_info = {
                "number": int(pr),
                "title": body.get("title"),
                "state": "merged" if body.get("merged_at") else body.get("state"),
                "url": body.get("html_url"),
                "head_branch": head.get("ref"),
                "base_branch": (body.get("base") or {}).get("ref"),
            }
            kind, ref = "pr", str(pr)
            lookup = str(head.get("sha") or "")
        elif sha:
            if not SHA_RE.match(sha):
                raise RRError(400, "bad_sha", "sha must be 7-40 hex characters.")
            kind, ref, lookup = "sha", sha, sha.lower()
        else:
            kind, ref = "branch", branch or caller.default_branch
            lookup = ref
        code, body = await self._gh_json(token, f"/repos/{repo}/commits/{quote(lookup, safe='')}/status")
        if code != 200 or not isinstance(body, dict) or not body.get("sha"):
            what = {"sha": "commit", "branch": "branch", "pr": "PR head commit"}[kind]
            raise RRError(404, "unknown_ref", f"{repo} has no {what} {ref!r}.")
        statuses = [
            {
                "context": st.get("context"),
                "state": st.get("state"),
                "description": st.get("description"),
                "target_url": st.get("target_url"),
                "updated_at": st.get("updated_at"),
            }
            for st in body.get("statuses") or []
            if isinstance(st, dict) and str(st.get("context") or "").startswith(("ci/woodpecker/", "ci/failsafe"))
        ]
        return Target(kind=kind, ref=ref, sha=str(body["sha"]), pr=pr_info, statuses=statuses)

    # ---- Woodpecker, as the console

    async def wp_repo(self, caller: Caller) -> dict:
        try:
            raw = await self.wp.get_json(f"/api/repos/lookup/{caller.repo}", ttl=60)
        except UpstreamError as e:
            if e.status_code == 404:
                raw = None
            else:
                raise RRError(502, "woodpecker_unavailable", e.detail) from None
        if not isinstance(raw, dict) or not raw.get("active", False) or not as_int(raw.get("id")):
            raise RRError(
                404,
                "not_roadrunner",
                f"{caller.repo} is not on Roadrunner (no active Woodpecker repo): it builds on GitHub Actions, "
                "use `gh run list` / `gh run watch`.",
            )
        return raw

    async def mode(self, repo: str) -> tuple[str, str]:
        """(mode, note); mode_of may return a bare mode (note from MODE_NOTES) or a pair."""
        hit = self._mode.get(repo.lower())
        if hit is None:
            try:
                got = await asyncio.to_thread(self.mode_of, repo)
            except Exception:  # noqa: BLE001, the mode is a hint; never fail the answer for it
                got = "ci-only"
            hit = tuple(got) if isinstance(got, (tuple, list)) else (str(got), MODE_NOTES.get(str(got), ""))
            self._mode.put(repo.lower(), hit, 60)
        return hit

    async def _wp(self, path: str, params: dict | None = None, ttl: float = 3.0) -> Any:
        try:
            return await self.wp.get_json(path, params, ttl=ttl)
        except UpstreamError as e:
            raise RRError(502, "woodpecker_unavailable", e.detail) from None

    async def _wp_fresh(self, path: str, params: dict | None = None) -> Any:
        """Read Woodpecker without cache or in-flight coalescing for race-sensitive guards."""
        try:
            return await self.wp._request(path, params, as_json=True)
        except UpstreamError as e:
            raise RRError(502, "woodpecker_unavailable", e.detail) from None

    async def pipelines(self, repo_id: int, full_name: str, target: Target) -> list[dict]:
        numbers: set[int] = set()
        for st in target.statuses:
            m = PIPELINE_URL_RE.search(str(st.get("target_url") or ""))
            if m and int(m.group(1)) == repo_id:
                numbers.add(int(m.group(2)))
        recent = await self._wp(f"/api/repos/{repo_id}/pipelines", {"page": 1, "perPage": LIST_PAGE})
        for p in recent or []:
            if isinstance(p, dict) and str(p.get("commit") or "").lower() == target.sha.lower():
                n = as_int(p.get("number"))
                if n:
                    numbers.add(n)
        wanted = sorted(numbers, reverse=True)[:MAX_PIPELINES]
        raws = await asyncio.gather(*(self._wp(f"/api/repos/{repo_id}/pipelines/{n}") for n in wanted))
        return [self._pipeline(repo_id, full_name, raw) for raw in raws if isinstance(raw, dict)]

    def _links(self, repo_id: int, number: int) -> dict:
        wp = self.s.woodpecker_public_url or self.s.woodpecker_url
        return {
            "cicd_url": f"{self.s.public_url}/pipelines/{repo_id}/{number}",
            "woodpecker_url": f"{wp}/repos/{repo_id}/pipeline/{number}",
        }

    def _pipeline(self, repo_id: int, full_name: str, raw: dict) -> dict:
        d = to_detail(_LinkHub(self.s), raw, repo_id, full_name)

        # A killed (cancelled) pipeline is over, but Woodpecker keeps the rows of workflows and
        # steps no agent reported on: a ghost whose agent dropped it stays "running" forever, a
        # live one for the seconds its agent takes to stop. Report them killed, timed up to the
        # cancel, so nothing reads as still running.
        def state(s: str) -> str:
            return "killed" if d.status == "killed" and s in ACTIVE else s

        def took(x: Any) -> float | None:
            if state(x.state) != x.state:
                return seconds_between(x.started, d.finished)
            return x.duration_s

        return {
            "number": d.number,
            "status": d.status,
            "event": d.event,
            "branch": d.branch,
            "ref": d.ref,
            "pr_number": d.pr_number,
            "commit": d.commit,
            "message": d.message,
            "author": d.author,
            "parent": as_int(raw.get("parent")) or None,
            "created": d.created,
            "started": d.started,
            "finished": d.finished,
            "duration_s": d.duration_s,
            **self._links(repo_id, d.number),
            "errors": d.errors,
            "workflows": [
                {
                    "name": w.name,
                    "state": state(w.state),
                    "error": w.error,
                    "duration_s": took(w),
                    "steps": [
                        {
                            "id": s.id,
                            "name": s.name,
                            "state": state(s.state),
                            "type": s.type,
                            "exit_code": s.exit_code,
                            "error": s.error,
                            "duration_s": took(s),
                        }
                        for s in w.steps
                    ],
                }
                for w in d.workflows
            ],
        }

    # ---- the three operations

    def _limit(self, limiter: RateLimiter, caller: Caller) -> None:
        wait = limiter.take(caller.login.lower())
        if wait is not None:
            raise RRError(
                429,
                "rate_limited",
                f"Too many requests for {caller.login}; retry in {wait:.0f}s.",
                retry_after=max(1, int(wait + 0.999)),
            )

    async def status(self, token: str, repo: str, sha=None, pr=None, branch=None) -> dict:
        caller = await self.authorize(token, repo, "read")
        self._limit(self.read_limit, caller)
        wp_repo = await self.wp_repo(caller)
        repo_id = int(wp_repo["id"])
        target, (mode, mode_note) = await asyncio.gather(
            self.resolve(token, caller, sha, pr, branch), self.mode(caller.repo)
        )
        pipes = await self.pipelines(repo_id, caller.repo, target)
        deploy = next((st for st in target.statuses if st["context"] == "ci/failsafe-deploy"), None)
        wp = self.s.woodpecker_public_url or self.s.woodpecker_url
        return {
            "repo": caller.repo,
            "woodpecker_repo_id": repo_id,
            "mode": mode,
            "mode_note": mode_note,
            "target": {"kind": target.kind, "ref": target.ref, "sha": target.sha, "pr": target.pr},
            "state": overall(pipes),
            "pipelines": pipes,
            "statuses": target.statuses,
            "deploy": deploy,
            "links": {"cicd": f"{self.s.public_url}/repos/{repo_id}", "woodpecker": f"{wp}/repos/{repo_id}"},
            "caller": {"login": caller.login, "permission": caller.permission},
        }

    async def _pipeline_for(self, token, caller, repo_id, pipeline, sha, pr, branch, prefer_active=False) -> dict:
        """Pipeline ``pipeline``, else the commit's newest one (``prefer_active``: its newest
        running/pending one if any, so a later manual pipeline does not hide a hung push)."""
        if pipeline is not None:
            try:
                raw = await self.wp.get_json(f"/api/repos/{repo_id}/pipelines/{int(pipeline)}", ttl=3.0)
            except UpstreamError as e:
                if e.status_code != 404:
                    raise RRError(502, "woodpecker_unavailable", e.detail) from None
                raw = None
            if not isinstance(raw, dict) or not raw.get("number"):
                raise RRError(404, "unknown_pipeline", f"{caller.repo} has no pipeline #{pipeline}.")
            return self._pipeline(repo_id, caller.repo, raw)
        target = await self.resolve(token, caller, sha, pr, branch)
        pipes = await self.pipelines(repo_id, caller.repo, target)
        if not pipes:
            raise RRError(404, "no_pipeline", f"No Roadrunner pipeline for {caller.repo}@{target.sha[:7]} yet.")
        if prefer_active:
            return next((p for p in pipes if p["status"] in ACTIVE), pipes[0])
        return pipes[0]

    async def logs(
        self, token, repo, pipeline=None, step=None, lines=DEFAULT_LOG_LINES, sha=None, pr=None, branch=None
    ) -> dict:
        caller = await self.authorize(token, repo, "read")
        self._limit(self.read_limit, caller)
        repo_id = int((await self.wp_repo(caller))["id"])
        p = await self._pipeline_for(token, caller, repo_id, pipeline, sha, pr, branch)
        picked = pick_step(p, step)
        if picked is None:
            if step:
                names = sorted({f"{w['name']}/{s['name']}" for w in p["workflows"] for s in w["steps"]})
                raise RRError(404, "unknown_step", f"Pipeline #{p['number']} has no step {step!r}.", steps=names)
            raise RRError(404, "no_steps", f"Pipeline #{p['number']} has no steps.", errors=p["errors"])
        w, s = picked
        n = max(1, min(int(lines or DEFAULT_LOG_LINES), MAX_LOG_LINES))
        try:
            raw = await self.wp.get_json(
                f"/api/repos/{repo_id}/logs/{p['number']}/{s['id']}", ttl=300 if s["state"] not in ACTIVE else 1.5
            )
        except UpstreamError as e:
            if e.status_code != 404:
                raise RRError(502, "woodpecker_unavailable", e.detail) from None
            raw = []
        entries = [e for e in raw or [] if isinstance(e, dict)]
        text = [_decode(e.get("data")).rstrip("\n") for e in entries]
        return {
            "repo": caller.repo,
            "pipeline": p["number"],
            "status": p["status"],
            "commit": p["commit"],
            "workflow": w["name"],
            "step": s,
            "total_lines": len(text),
            "lines": text[-n:],
            "truncated": len(text) > n,
            "errors": p["errors"],
            "cicd_url": p["cicd_url"],
            "woodpecker_url": p["woodpecker_url"],
        }

    async def rerun(self, token, repo, pipeline=None, sha=None, pr=None, branch=None) -> dict:
        caller = await self.authorize(token, repo, "write")
        self._limit(self.rerun_limit, caller)
        repo_id = int((await self.wp_repo(caller))["id"])
        p = await self._pipeline_for(token, caller, repo_id, pipeline, sha, pr, branch)
        if p["status"] in ACTIVE:
            msg = f"Pipeline #{p['number']} is still {p['status']}; wait for it to finish."
            raise RRError(409, "still_running", msg)
        wp = self.wp
        r = await self._wp_post(f"/api/repos/{repo_id}/pipelines/{p['number']}")
        if r.status_code >= 300:
            raise RRError(502, "woodpecker_refused", f"Woodpecker refused the restart (HTTP {r.status_code}).")
        try:
            body = r.json()
        except ValueError:
            body = {}
        new = as_int((body or {}).get("number"))
        # The next status read must see the new pipeline (the list is cached a few seconds).
        for k in [k for k in wp._cache if f"/api/repos/{repo_id}/pipelines?" in k]:
            wp._cache.pop(k, None)
        log.info("rr_rerun", login=caller.login, repo=caller.repo, pipeline=p["number"], new_pipeline=new)
        out = {"repo": caller.repo, "rerun_of": p["number"], "pipeline": new, "commit": p["commit"]}
        if new:
            out.update(self._links(repo_id, new))
        return out

    async def setup(self, token: str, repo: str) -> dict:
        """Run the app's manual APP_SETUP=1 setup pipeline on its default branch."""
        caller = await self.authorize(token, repo, "write", action="setup")
        self._limit(self.rerun_limit, caller)
        wp_repo = await self.wp_repo(caller)
        repo_id = int(wp_repo["id"])
        repo_key = caller.repo.lower()
        lock = self._setup_locks.setdefault(repo_key, asyncio.Lock())
        async with lock:
            return await self._setup_locked(token, caller, repo_id)

    async def _setup_locked(self, token: str, caller: Caller, repo_id: int) -> dict:
        """Check for an active setup and create one, serialized per repo within this API process."""
        setup_path = f"/repos/{caller.repo}/contents/.woodpecker/setup.yaml?ref={quote(caller.default_branch, safe='')}"
        setup_file = await self._gh(token, setup_path)
        if setup_file.status_code == 404:
            raise RRError(
                409,
                "no_setup_pipeline",
                f"{caller.repo}'s template predates .woodpecker/setup.yaml; "
                "update the app's template before running setup.",
            )
        if setup_file.status_code != 200:
            raise RRError(
                502,
                "github_unavailable",
                f"GitHub returned HTTP {setup_file.status_code} while checking for .woodpecker/setup.yaml.",
            )

        # Drop the recent-pipeline cache first: it is the guard against double-clicks while an
        # APP_SETUP=1 manual pipeline is still pending or running.
        self._forget_pipelines(repo_id)
        page = 1
        while True:
            recent = await self._wp_fresh(f"/api/repos/{repo_id}/pipelines", {"page": page, "perPage": LIST_PAGE})
            if not isinstance(recent, list):
                raise RRError(502, "woodpecker_unavailable", "Woodpecker returned an invalid pipeline list.")
            for pipeline in recent:
                if not isinstance(pipeline, dict) or str(pipeline.get("event") or "").lower() != "manual":
                    continue
                status = str(pipeline.get("status") or "").lower()
                number = as_int(pipeline.get("number"))
                if status not in ACTIVE or not number:
                    continue
                details = pipeline
                variables = details.get("variables")
                if not isinstance(variables, (dict, list)) or not _has_app_setup_variable(variables):
                    full = await self._wp_fresh(f"/api/repos/{repo_id}/pipelines/{number}")
                    if not isinstance(full, dict):
                        raise RRError(
                            502,
                            "woodpecker_unavailable",
                            f"Woodpecker returned no details for active manual pipeline #{number}.",
                        )
                    details = full
                if _has_app_setup_variable(details.get("variables")):
                    raise RRError(
                        409,
                        "setup_running",
                        f"Setup pipeline #{number} is still {status}; wait for it to finish before starting another.",
                        pipeline=number,
                        pipeline_status=status,
                    )
            if len(recent) < LIST_PAGE:
                break
            page += 1

        body = {
            "branch": caller.default_branch,
            "variables": {"APP_SETUP": "1", "CI_ROADRUNNER_TRIGGER": "rr-setup"},
        }
        r = await self._wp_post(f"/api/repos/{repo_id}/pipelines", json_body=body)
        if r.status_code >= 300:
            raise RRError(502, "woodpecker_refused", f"Woodpecker refused the setup (HTTP {r.status_code}).")
        try:
            created = r.json()
        except ValueError:
            created = {}
        new = as_int((created or {}).get("number"))
        if not new:
            raise RRError(
                502, "woodpecker_refused", f"Woodpecker did not create a setup pipeline (HTTP {r.status_code})."
            )
        self._forget_pipelines(repo_id)
        log.info("rr_setup", login=caller.login, repo=caller.repo, pipeline=new, branch=caller.default_branch)
        out = {"repo": caller.repo, "pipeline": new, "branch": caller.default_branch}
        out.update(self._links(repo_id, new))
        return out

    async def cancel(self, token, repo, pipeline=None, sha=None, pr=None, branch=None) -> dict:
        """Woodpecker's Cancel for a running/pending pipeline: every running or pending workflow
        of it is killed. A ref means the commit's newest running/pending pipeline."""
        caller = await self.authorize(token, repo, "write", action="cancel")
        self._limit(self.cancel_limit, caller)
        repo_id = int((await self.wp_repo(caller))["id"])
        # Read the pipeline fresh: a cached "running" must not hide that it just finished.
        self._forget_pipelines(repo_id)
        p = await self._pipeline_for(token, caller, repo_id, pipeline, sha, pr, branch, prefer_active=True)
        if p["status"] not in ACTIVE:
            raise RRError(
                409,
                "not_running",
                f"Pipeline #{p['number']} is {p['status']}, not running or pending; there is nothing to cancel.",
                pipeline_status=p["status"],
            )
        workflows = [w["name"] for w in p["workflows"] if w["state"] in ACTIVE]
        r = await self._wp_post(f"/api/repos/{repo_id}/pipelines/{p['number']}/cancel")
        self._forget_pipelines(repo_id)
        if r.status_code == 400:
            # Woodpecker: "Cannot cancel a non-running or non-pending or non-blocked pipeline":
            # it finished between our read and the cancel.
            raise RRError(
                409,
                "not_running",
                f"Pipeline #{p['number']} finished before it could be cancelled; there is nothing to cancel.",
            )
        if r.status_code >= 300:
            raise RRError(502, "woodpecker_refused", f"Woodpecker refused the cancel (HTTP {r.status_code}).")
        # Woodpecker's 204 is the success: it marks the pipeline killed at once. Workflow rows an
        # agent still holds turn killed when it stops; a ghost's row (its agent dropped it
        # without reporting) keeps saying running. Both are reported, neither is a failure.
        status, still = None, []
        try:
            raw = await self.wp.get_json(f"/api/repos/{repo_id}/pipelines/{p['number']}", ttl=0)
        except UpstreamError:
            raw = None  # the cancel went through; the after-read is only a confirmation
        if isinstance(raw, dict):
            status = raw.get("status")
            still = [
                str(w.get("name") or "workflow")
                for w in raw.get("workflows") or []
                if isinstance(w, dict) and w.get("state") in ACTIVE
            ]
        log.info(
            "rr_cancel",
            login=caller.login,
            repo=caller.repo,
            pipeline=p["number"],
            was=p["status"],
            status=status,
            workflows=workflows,
            still_marked_running=still,
            commit=p["commit"],
        )
        return {
            "repo": caller.repo,
            "pipeline": p["number"],
            "commit": p["commit"],
            "was": p["status"],
            "status": status,
            "workflows": workflows,
            "still_marked_running": still,
            **self._links(repo_id, p["number"]),
        }

    async def _wp_post(self, path: str, json_body: dict | None = None) -> httpx.Response:
        """A Woodpecker write with the console's token; the caller checks the status code."""
        wp = self.wp
        kwargs: dict[str, Any] = {"headers": wp._headers(), "timeout": 20}
        if json_body is not None:
            kwargs["json"] = json_body
        try:
            return await wp.client.post(f"{wp.base_url}{path}", **kwargs)
        except httpx.HTTPError as e:
            raise RRError(502, "woodpecker_unavailable", f"Woodpecker did not answer ({type(e).__name__}).") from None

    def _forget_pipelines(self, repo_id: int) -> None:
        """Drop the cached pipeline list and details of one Woodpecker repo."""
        cache = self.wp._cache
        prefixes = (f"j:/api/repos/{repo_id}/pipelines?", f"j:/api/repos/{repo_id}/pipelines/")
        for k in [k for k in cache if k.startswith(prefixes)]:
            cache.pop(k, None)


@dataclass
class _LinkHub:
    """The bit of Hub that services.pipelines.to_detail reads (links)."""

    settings: Any


def default_mode_of(settings: Any) -> Callable[[str], tuple[str, str]]:
    """primary/ci from the console DB (roadrunner_repos), roadrunner-first from watch_repo_lanes
    (with its live fallback/hold state), failsafe from WATCH_REPOS, else ci-only."""
    from app.routers.outage import _maybe_store
    from app.services.pipelines import lane_repos

    def mode_of(repo: str) -> tuple[str, str]:
        store = _maybe_store(settings)
        registry = lane = None
        if store is not None:
            registry = store.roadrunner_repo(repo)
            try:
                lane = store.lane(repo)
            except Exception:  # noqa: BLE001, lane state only refines the note
                lane = None
        return describe_mode(registry, lane, repo.lower() in lane_repos(settings))

    return mode_of

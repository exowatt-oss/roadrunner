"""Who is calling the deploy-mode API (``/api/roadrunner/mode``; ``gh rr mode``)?

Two ways in, both non-interactive for people:

* **GitHub token** (``Authorization: Bearer $(gh auth token)``, what ``gh rr`` sends; the edge's
  ``api_auth: both`` passes Bearer requests to the app). The console asks GitHub ``GET /user`` and the
  caller's org memberships with it. Reads need an active membership of an ``RR_API_ORGS`` org;
  writes need a Roadrunner admin: a login in ``ROADRUNNER_ADMIN_LOGINS``, an owner (``role: admin``)
  of ``ROADRUNNER_ORG``, or an active member of ``ROADRUNNER_ADMIN_TEAM``. The answer is cached
  in memory for ``RR_API_AUTH_TTL_S`` under an HMAC of the token (per-process key); the token is
  never stored, logged or returned.
* **Signed-in person** (browser SSO session, or a Google ID token): any signed-in person reads;
  admins are ``ROADRUNNER_ADMINS`` (emails).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import HTTPException, Request

from app.auth import is_admin
from app.config import get_settings
from app.deps import get_current_user

# GitHub token shapes (classic/OAuth/user-to-server/server/fine-grained PAT, legacy 40-hex).
GITHUB_TOKEN_RE = re.compile(r"^(gh[opusr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|[0-9a-f]{40})$")


@dataclass(frozen=True)
class Actor:
    id: str  # email, or "github:<login>"
    admin: bool
    via: str  # "sso" | "github"


def _deny(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"error": code, "message": message})


class GitHubAuth:
    def __init__(self, settings: Any, http: httpx.Client | None = None, clock=time.monotonic):
        self.s = settings
        self.http = http or httpx.Client(timeout=10, follow_redirects=False)
        self.clock = clock
        self._key = secrets.token_bytes(32)
        self._cache: dict[str, tuple[float, Actor | HTTPException]] = {}

    def _get(self, token: str, path: str) -> httpx.Response:
        try:
            return self.http.get(
                f"{self.s.github_api_url}{path}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "ci.example.com (deploy-mode API)",
                },
            )
        except httpx.HTTPError as e:
            raise _deny(502, "github_unavailable", f"GitHub did not answer ({type(e).__name__}).") from None

    def actor(self, token: str) -> Actor:
        fp = hmac.new(self._key, token.encode(), hashlib.sha256).hexdigest()
        hit = self._cache.get(fp)
        now = self.clock()
        if hit and hit[0] > now:
            if isinstance(hit[1], HTTPException):
                raise hit[1]
            return hit[1]
        try:
            got: Actor | HTTPException = self._verify(token)
        except HTTPException as e:
            if e.status_code >= 500:
                raise
            got = e
        ttl = float(self.s.rr_api_auth_ttl_s) if isinstance(got, Actor) else min(60.0, float(self.s.rr_api_auth_ttl_s))
        if len(self._cache) > 4096:
            self._cache.clear()
        self._cache[fp] = (now + ttl, got)
        if isinstance(got, HTTPException):
            raise got
        return got

    def _verify(self, token: str) -> Actor:
        u = self._get(token, "/user")
        if u.status_code != 200:
            raise _deny(401, "bad_token", "GitHub rejected this token; run `gh auth login` (or `gh auth refresh`).")
        login = str(u.json().get("login") or "")
        orgs = [o.strip() for o in self.s.rr_api_orgs.split(",") if o.strip()]
        roles: dict[str, str] = {}
        for org in orgs:
            m = self._get(token, f"/user/memberships/orgs/{org}")
            if m.status_code == 200 and m.json().get("state") == "active":
                roles[org.lower()] = str(m.json().get("role") or "member")
        if not roles:
            raise _deny(
                403,
                "not_a_member",
                f"{login} is not an active member of {' or '.join(orgs)} on GitHub "
                "(or the token lacks read:org: `gh auth refresh -s read:org`).",
            )
        admins = {x.strip().lower() for x in self.s.roadrunner_admin_logins.split(",") if x.strip()}
        admin = login.lower() in admins or roles.get(self.s.roadrunner_org.lower()) == "admin"
        team = (self.s.roadrunner_admin_team or "").strip()
        if not admin and "/" in team:
            org, slug = team.split("/", 1)
            t = self._get(token, f"/orgs/{org}/teams/{slug}/memberships/{login}")
            admin = t.status_code == 200 and t.json().get("state") == "active"
        return Actor(id=f"github:{login}", admin=admin, via="github")


_github: GitHubAuth | None = None


def github_auth() -> GitHubAuth:
    global _github
    if _github is None:
        _github = GitHubAuth(get_settings())
    return _github


def mode_actor(request: Request) -> Actor:
    """FastAPI dependency: a GitHub token, else the platform's signed-in person (401 if neither)."""
    scheme, _, tok = (request.headers.get("authorization") or "").partition(" ")
    tok = tok.strip()
    if scheme.lower() in ("bearer", "token") and GITHUB_TOKEN_RE.match(tok):
        return github_auth().actor(tok)
    user = get_current_user(request)
    if user.is_bot:
        raise _deny(403, "not_a_person", "deploy modes are changed by people, not bot identities")
    return Actor(id=user.email, admin=is_admin(user, get_settings()), via="sso")


def require_admin(actor: Actor) -> None:
    if not actor.admin:
        how = (
            "ROADRUNNER_ADMIN_LOGINS, an owner of the org, or ROADRUNNER_ADMIN_TEAM"
            if actor.via == "github"
            else "ROADRUNNER_ADMINS"
        )
        raise _deny(
            403, "needs_admin", f"{actor.id} may read deploy modes; changing them is for Roadrunner admins ({how})."
        )

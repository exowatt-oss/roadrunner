"""Read-only GitHub repository client for the Woodpecker configuration extension (app.wpconfig).

Reads use an installation token of the failsafe GitHub App (minted by
:class:`app.watcher.sources.GitHubApp`, installation looked up per repo owner) when ``app_auth``
is given, else the given user token. A 403 on a GET with the App falls back to the user token.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from typing import Any

import httpx

MOVED = (301, 302, 307, 308)


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


AuthFn = Callable[[str], dict[str, str]]


class GitHubReader:
    def __init__(
        self,
        api: str = "https://api.github.com",
        app_auth: AuthFn | None = None,
        *,
        http: httpx.Client | None = None,
    ):
        self.api = api.rstrip("/")
        self.app_auth = app_auth
        self.http = http or httpx.Client(timeout=15, follow_redirects=False)
        self.calls = 0

    def _headers(self, repo: str | None, user_token: str | None) -> dict[str, str]:
        h = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "roadrunner-console",
        }
        if self.app_auth is not None and repo:
            try:
                h.update(self.app_auth(repo))
                return h
            except Exception as e:  # noqa: BLE001 - fall back to the caller's token
                if not user_token:
                    # GitHub errors carry no secret (repo, endpoint, status): keep the reason readable
                    why = str(e) if "GitHubError" in type(e).__name__ else type(e).__name__
                    raise GitHubError(f"GitHub App token for {repo}: {why}", getattr(e, "status", None)) from None
        if user_token:
            h["Authorization"] = f"Bearer {user_token}"
        return h

    def _req(
        self,
        method: str,
        path: str,
        *,
        repo: str | None,
        user_token: str | None = None,
        ok404: bool = False,
        **kw: Any,
    ) -> httpx.Response | None:
        self.calls += 1
        try:
            r = self.http.request(method, f"{self.api}{path}", headers=self._headers(repo, user_token), **kw)
            if r.status_code == 403 and method == "GET" and user_token and self.app_auth is not None and repo:
                # The App's installation may lack this permission on the repo; a read the caller's
                # own token can make is still a GitHub fact about that repo.
                self.calls += 1
                r = self.http.request(method, f"{self.api}{path}", headers=self._headers(None, user_token), **kw)
        except httpx.HTTPError as e:
            raise GitHubError(f"{method} {path}: {type(e).__name__}") from None
        if r.status_code == 404 and ok404:
            return None
        if r.status_code >= 300:
            raise GitHubError(f"{method} {path}: HTTP {r.status_code}", r.status_code)
        return r

    def _json(self, path: str, *, repo: str | None, user_token: str | None = None, ok404: bool = False, **kw):
        r = self._req("GET", path, repo=repo, user_token=user_token, ok404=ok404, **kw)
        return None if r is None else r.json()

    def branch_head(self, repo: str, branch: str, user_token: str | None = None) -> str | None:
        d = self._json(f"/repos/{repo}/git/ref/heads/{branch}", repo=repo, user_token=user_token, ok404=True)
        if not d:
            return None
        obj = d.get("object") or {}
        return obj.get("sha")

    def file_at(self, repo: str, ref: str, path: str, user_token: str | None = None) -> tuple[str, bytes] | None:
        """(blob id, content) of ``path`` at ``ref``, or None if absent."""
        d = self._json(
            f"/repos/{repo}/contents/{path}", repo=repo, user_token=user_token, ok404=True, params={"ref": ref}
        )
        if not d or not isinstance(d, dict) or d.get("type") != "file":
            return None
        content = d.get("content")
        if d.get("encoding") == "base64" and content is not None:
            raw = base64.b64decode(content)
        else:
            raw = self.blob(repo, d["sha"], user_token=user_token)
        return d["sha"], raw

    def blob(self, repo: str, sha: str, user_token: str | None = None) -> bytes:
        d = self._json(f"/repos/{repo}/git/blobs/{sha}", repo=repo, user_token=user_token)
        if d.get("encoding") == "base64":
            return base64.b64decode(d.get("content") or "")
        return (d.get("content") or "").encode()

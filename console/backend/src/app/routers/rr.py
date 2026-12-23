"""Roadrunner build status for coding agents, see ``app.rr_api`` and docs/roadrunner.md.

No SSO dependency on purpose: the caller authenticates with their own GitHub token
(``Authorization: Bearer $(gh auth token)``), which ``app.rr_api`` checks against GitHub.
"""

from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import rr_api, wpconfig
from app.config import get_settings

router = APIRouter(prefix="/rr", tags=["roadrunner-agents"])

Auth = Annotated[str | None, Header(alias="Authorization", description="Bearer <your GitHub token>")]


def get_rr(request: Request) -> rr_api.Roadrunner:
    rr = getattr(request.app.state, "rr", None)
    if rr is None:
        s = get_settings()
        client = httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=16))
        rr = rr_api.Roadrunner(s, request.app.state.hub.woodpecker, client, rr_api.default_mode_of(s))
        request.app.state.rr = rr
    return rr


def _err(e: rr_api.RRError) -> JSONResponse:
    headers = {"Retry-After": str(e.extra["retry_after"])} if "retry_after" in e.extra else None
    return JSONResponse(status_code=e.status, content={"detail": e.body()}, headers=headers)


async def _run(request: Request, authorization: str | None, fn: str, **kw: Any):
    try:
        token = rr_api.bearer_token(authorization)
        return await getattr(get_rr(request), fn)(token, **kw)
    except rr_api.RRError as e:
        return _err(e)


@router.get("/status")
async def rr_status(
    request: Request,
    authorization: Auth = None,
    repo: str = Query(description="Owner/name"),
    sha: str | None = Query(default=None, description="commit (7-40 hex)"),
    pr: int | None = Query(default=None, ge=1, description="pull request number (its head commit)"),
    branch: str | None = Query(default=None, description="branch (its head commit); default: the default branch"),
):
    """Roadrunner pipelines for one commit: CI + deploy workflows, per-step state and durations,
    the commit's ci/woodpecker/* and ci/failsafe-deploy statuses, console + Woodpecker links."""
    return await _run(request, authorization, "status", repo=repo, sha=sha, pr=pr, branch=branch)


@router.get("/logs")
async def rr_logs(
    request: Request,
    authorization: Auth = None,
    repo: str = Query(description="Owner/name"),
    pipeline: int | None = Query(default=None, ge=1, description="pipeline number; default: the commit's newest"),
    step: str | None = Query(default=None, description="step name, workflow/step, or step id; default: failing step"),
    lines: int = Query(default=rr_api.DEFAULT_LOG_LINES, ge=1, le=rr_api.MAX_LOG_LINES),
    sha: str | None = None,
    pr: int | None = Query(default=None, ge=1),
    branch: str | None = None,
    format: str = Query(default="json", pattern="^(json|text)$"),
):
    """The tail of one step's log (default: the first failing step of the newest pipeline)."""
    out = await _run(
        request,
        authorization,
        "logs",
        repo=repo,
        pipeline=pipeline,
        step=step,
        lines=lines,
        sha=sha,
        pr=pr,
        branch=branch,
    )
    if format == "text" and isinstance(out, dict):
        return PlainTextResponse("\n".join(out["lines"]) + ("\n" if out["lines"] else ""))
    return out


class RerunIn(BaseModel):
    repo: str = Field(description="Owner/name")
    pipeline: int | None = Field(default=None, ge=1, description="pipeline number; default: the commit's newest")
    sha: str | None = None
    pr: int | None = Field(default=None, ge=1)
    branch: str | None = None


class CancelIn(BaseModel):
    repo: str = Field(description="Owner/name")
    pipeline: int | None = Field(
        default=None, ge=1, description="pipeline number; default: the commit's newest running/pending one"
    )
    sha: str | None = None
    pr: int | None = Field(default=None, ge=1)
    branch: str | None = None


class SetupIn(BaseModel):
    repo: str = Field(description="Owner/name")


@router.post("/rerun")
async def rr_rerun(request: Request, body: RerunIn, authorization: Auth = None):
    """Restart a finished pipeline (needs write access to the repo). A rerun of a push to main
    runs its deploy workflow again, exactly like Woodpecker's Restart button."""
    return await _run(
        request,
        authorization,
        "rerun",
        repo=body.repo,
        pipeline=body.pipeline,
        sha=body.sha,
        pr=body.pr,
        branch=body.branch,
    )


@router.post("/setup")
async def rr_setup(request: Request, body: SetupIn, authorization: Auth = None):
    """Re-run app setup on its default branch (slack:/auth: capability provisioning).

    The platform-side setup is idempotent; callers need write access to the repository.
    """
    return await _run(request, authorization, "setup", repo=body.repo)


@router.post("/cancel")
async def rr_cancel(request: Request, body: CancelIn, authorization: Auth = None):
    """Cancel a running or pending pipeline (needs write access to the repo): Woodpecker's Cancel,
    every running/pending workflow of it is killed. A finished pipeline answers 409 not_running.
    Logged as ``rr_cancel`` with the caller's GitHub login (Woodpecker sees only the console's bot)."""
    return await _run(
        request,
        authorization,
        "cancel",
        repo=body.repo,
        pipeline=body.pipeline,
        sha=body.sha,
        pr=body.pr,
        branch=body.branch,
    )


# ------------------------------------------------------------------ Woodpecker configuration extension
def _wp_ext(request: Request) -> wpconfig.Extension:
    """Woodpecker's signing key, the GitHub readers and the base-config cache for the config
    extension (built once). Readers: the rr-ci-failsafe App, then rr-woodpecker-bot's
    token (``GITHUB_BOT_TOKEN``) for repos the App's installation cannot see."""
    ext = getattr(request.app.state, "wp_config_ext", None)
    if ext is None:
        import httpx

        from app.github_reader import GitHubReader
        from app.watcher.tick import github_app

        s = get_settings()
        # Short timeouts: Woodpecker gives one attempt 10 s, and a second identity may be asked.
        http = httpx.Client(timeout=httpx.Timeout(3.5, connect=3.0), follow_redirects=False)
        readers: list[wpconfig.Reader] = []
        gapp = github_app(s)
        if gapp is not None:
            readers.append(wpconfig.Reader("app", GitHubReader(s.github_api_url, gapp._auth, http=http)))  # noqa: SLF001
        bot = s.github_bot_token.get_secret_value()
        if bot:
            readers.append(wpconfig.Reader("bot", GitHubReader(s.github_api_url, None, http=http), bot))
        ext = wpconfig.Extension(
            wpconfig.PublicKey(s.woodpecker_extension_public_key, s.woodpecker_url), readers, wpconfig.ConfigCache()
        )
        request.app.state.wp_config_ext = ext
    return ext


@router.post("/v1/woodpecker/config", include_in_schema=False)
async def woodpecker_config(request: Request):
    """Woodpecker configuration extension: pull requests run their base branch's pipeline config
    (``app.wpconfig``). Signed by the Woodpecker server; 204 = keep the forge's config."""
    body = await request.body()
    raw_path = request.scope.get("raw_path") or request.url.path.encode()
    target = raw_path.decode("latin-1")
    if request.scope.get("query_string"):
        target += "?" + request.scope["query_string"].decode("latin-1")
    ext = _wp_ext(request)
    try:
        pub = await run_in_threadpool(ext.key.get)
        wpconfig.verify_signature(
            path=target, headers={k.lower(): v for k, v in request.headers.items()}, body=body, public_key=pub
        )
    except wpconfig.SignatureError as e:
        wpconfig.log.warning("wp_config_unauthorized", reason=str(e))
        return JSONResponse(status_code=401, content={"detail": f"signature: {e}"})
    try:
        import json

        req = json.loads(body)
        if not isinstance(req, dict):
            raise ValueError("not an object")
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "body is not a JSON object"})
    orgs = {o.strip().lower() for o in get_settings().rr_api_orgs.split(",") if o.strip()}
    try:
        mode = get_settings().rr_pr_host_guard
        d = await run_in_threadpool(
            lambda: wpconfig.decide(req, None, orgs, fallback=ext.readers, cache=ext.cache, guard=mode)
        )
    except wpconfig.ConfigError as e:
        wpconfig.log.error("wp_config_failed", error=str(e))
        return JSONResponse(status_code=502, content={"detail": str(e)})
    repo = str((req.get("repo") or {}).get("full_name") or "")
    for v in d.violations:
        ext.guard_findings += 1
        wpconfig.log.warning("wp_pr_host_guard", mode=mode, repo=repo, file=v.file, step=v.step, reason=v.reason)
    wpconfig.log.info("wp_config", status=d.status, reason=d.reason, guard_findings=len(d.violations))
    if d.status == 204:
        return Response(status_code=204)
    return JSONResponse(status_code=200, content={"configs": d.configs})

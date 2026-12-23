"""Authenticated JSON API. Every route requires a signed-in person (app.auth) and
proxies to the CI upstreams server-side (tokens never reach the browser)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.auth import User as AuthUser
from app.auth import is_admin
from app.config import get_settings
from app.deps import get_current_user, get_hub
from app.schemas import (
    OverviewOut,
    PipelineOut,
    PipelinesOut,
    QueueOut,
    ReposOut,
    StepLogsOut,
    TraceLogsOut,
    TraceOut,
    TraceSearchOut,
    UpstreamStatus,
    User,
    WebhookHealthOut,
)
from app.services import overview, pipelines, status, traces, webhooks
from app.upstreams.base import UpstreamError
from app.upstreams.hub import Hub

router = APIRouter(dependencies=[Depends(get_current_user)])
HubDep = Annotated[Hub, Depends(get_hub)]


@router.get("/me", response_model=User)
@router.get("/auth/me", response_model=User)
def me(user: Annotated[AuthUser, Depends(get_current_user)]) -> User:
    name = user.name if user.name and user.name != user.email else None
    s = get_settings()
    return User(email=user.email, name=name, picture=user.picture, admin=is_admin(user, s), auth_mode=s.auth_mode)


@router.get("/auth/logout")
def logout() -> dict:
    """Where the browser goes to sign out (ROADRUNNER_SIGN_OUT_URL), or null when there is none."""
    return {"logout_url": get_settings().sign_out_url or None}


@router.get("/status", response_model=list[UpstreamStatus])
async def upstream_status(hub: HubDep) -> list[UpstreamStatus]:
    return await status.probe_all(hub)


@router.get("/overview", response_model=OverviewOut)
async def get_overview(hub: HubDep) -> OverviewOut:
    return await overview.build_overview(hub)


@router.get("/webhooks/health", response_model=WebhookHealthOut)
async def get_webhook_health(hub: HubDep) -> WebhookHealthOut:
    return await webhooks.webhook_health(hub)


@router.get("/pipelines/repos", response_model=ReposOut)
async def get_repos(hub: HubDep) -> ReposOut:
    return await pipelines.list_repos(hub)


@router.get("/pipelines/queue", response_model=QueueOut)
async def get_queue(hub: HubDep) -> QueueOut:
    try:
        return await pipelines.queue_info(hub)
    except UpstreamError:
        return QueueOut(available=False)


@router.get("/pipelines/{repo_id}", response_model=PipelinesOut)
async def get_pipelines(
    hub: HubDep,
    repo_id: int,
    page: Annotated[int, Query(ge=1, le=200)] = 1,
    branch: Annotated[str | None, Query(max_length=200)] = None,
    status_filter: Annotated[str | None, Query(alias="status", pattern=r"^[a-z_]{1,20}$")] = None,
) -> PipelinesOut:
    return await pipelines.list_pipelines(hub, repo_id, page=page, branch=branch, status=status_filter)


@router.get("/pipelines/{repo_id}/{number}", response_model=PipelineOut)
async def get_pipeline(hub: HubDep, repo_id: int, number: int) -> PipelineOut:
    return await pipelines.get_pipeline(hub, repo_id, number)


@router.get("/pipelines/{repo_id}/{number}/logs/{step_id}", response_model=StepLogsOut)
async def get_step_logs(hub: HubDep, repo_id: int, number: int, step_id: int, finished: bool = False) -> StepLogsOut:
    return await pipelines.step_logs(hub, repo_id, number, step_id, finished)


@router.get("/traces", response_model=TraceSearchOut)
async def search_traces(
    hub: HubDep,
    sha: Annotated[str | None, Query(pattern=r"^[0-9a-fA-F]{7,64}$")] = None,
    repo: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9._/\-]{1,200}$")] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    pipeline: Annotated[int | None, Query(ge=1)] = None,
) -> TraceSearchOut:
    return await traces.search_traces(hub, sha=sha, repo=repo, since=since, until=until, limit=limit, pipeline=pipeline)


@router.get("/traces/{trace_id}", response_model=TraceOut)
async def get_trace(hub: HubDep, trace_id: str, live: bool = False) -> TraceOut:
    return await traces.get_trace(hub, trace_id, live=live)


@router.get("/traces/{trace_id}/logs", response_model=TraceLogsOut)
async def get_trace_logs(
    hub: HubDep,
    trace_id: str,
    start: datetime,
    duration_ms: Annotated[float, Query(ge=0, le=7 * 24 * 3600 * 1000)] = 0,
    span_id: Annotated[str | None, Query(pattern=r"^[0-9a-f]{16}$")] = None,
) -> TraceLogsOut:
    start = start if start.tzinfo else start.replace(tzinfo=UTC)
    end = start + timedelta(milliseconds=duration_ms)
    return await traces.trace_logs(hub, trace_id, start, end, span_id=span_id)

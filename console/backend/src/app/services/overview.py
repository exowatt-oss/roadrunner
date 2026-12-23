"""Overview: the pipeline lane's health, the queue, and the latest activity in one call."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.schemas import (
    Activity,
    LaneHealth,
    OverviewOut,
    PipelinesSummary,
    PipelineSummary,
    QueueOut,
    UpstreamStatus,
)
from app.services.pipelines import feed, list_repos, queue_info
from app.services.status import probe_all
from app.upstreams.base import UpstreamError
from app.upstreams.hub import Hub


def pipelines_lane(
    status: UpstreamStatus,
    summary: PipelinesSummary | None,
    queue: QueueOut | None,
    latest: PipelineSummary | None,
    problem_detail: str | None,
) -> LaneHealth:
    if status.state == "unconfigured":
        return LaneHealth(key="pipelines", state="unconfigured", headline="Not connected yet", detail=status.detail)
    if summary is None:
        return LaneHealth(
            key="pipelines", state="down", headline="Woodpecker unreachable", detail=problem_detail or status.detail
        )
    if queue and queue.agents_total is not None and queue.agents_online == 0:
        return LaneHealth(
            key="pipelines",
            state="degraded",
            headline="No agents online",
            detail=f"{queue.agents_total} registered, none checked in recently",
        )
    if queue and queue.paused:
        return LaneHealth(key="pipelines", state="degraded", headline="Queue paused", detail=None)
    if summary.running or summary.pending:
        parts = []
        if summary.running:
            parts.append(f"{summary.running} running")
        if summary.pending:
            parts.append(f"{summary.pending} pending")
        return LaneHealth(
            key="pipelines",
            state="busy",
            headline=" · ".join(parts).capitalize(),
            detail=f"{summary.repos_active} active repos",
        )
    if summary.repos_active == 0:
        return LaneHealth(
            key="pipelines",
            state="healthy",
            headline="Connected, no repositories activated yet",
            detail="Activate a repository in Woodpecker to start running pipelines.",
        )
    detail = f"{summary.repos_active} active repo{'s' if summary.repos_active != 1 else ''}"
    if latest:
        detail += f" · last pipeline {latest.status}"
    return LaneHealth(key="pipelines", state="healthy", headline="Idle", detail=detail)


def _activity(items: list[PipelineSummary]) -> list[Activity]:
    out: list[Activity] = []
    for p in items[:20]:
        out.append(
            Activity(
                lane="pipelines",
                title=f"#{p.number} {p.message or ''}".strip(),
                repo=p.repo,
                status=p.status,
                branch=p.source_branch or p.branch,
                commit=p.commit,
                started=p.started or p.created,
                finished=p.finished,
                duration_s=p.duration_s,
                route=f"/pipelines/{p.repo_id}/{p.number}",
                external_url=p.woodpecker_url or p.forge_url,
            )
        )
    epoch = datetime.min.replace(tzinfo=UTC)
    out.sort(key=lambda a: a.started or epoch, reverse=True)
    return out[:20]


async def build_overview(hub: Hub) -> OverviewOut:
    statuses, repos = await asyncio.gather(probe_all(hub), list_repos(hub))
    by_key = {s.key: s for s in statuses}

    items: list[PipelineSummary] = []
    queue: QueueOut | None = None
    psummary: PipelinesSummary | None = None
    wp_problem = repos.problem.detail if repos.problem else None
    if not repos.problem:
        feed_res, queue_res = await asyncio.gather(feed(hub), queue_info(hub), return_exceptions=True)
        if isinstance(feed_res, list):
            items = feed_res
        elif isinstance(feed_res, UpstreamError):
            # Feed is a convenience; fall back to each repo's last pipeline.
            items = [r.last_pipeline for r in repos.repos if r.last_pipeline]
        elif isinstance(feed_res, BaseException):
            raise feed_res
        if isinstance(queue_res, QueueOut):
            queue = queue_res
        epoch = datetime.min.replace(tzinfo=UTC)
        items.sort(key=lambda p: p.created or p.started or epoch, reverse=True)
        day_ago = datetime.now(UTC) - timedelta(days=1)
        recent = [p for p in items if (p.created or epoch) >= day_ago]
        psummary = PipelinesSummary(
            repos_active=len(repos.repos),
            running=sum(1 for p in items if p.status == "running"),
            pending=sum(1 for p in items if p.status in ("pending", "blocked")),
            recent_success=sum(1 for p in recent if p.status == "success"),
            recent_failed=sum(1 for p in recent if p.status in ("failure", "error", "killed")),
            recent_total=sum(1 for p in recent if p.status not in ("running", "pending", "blocked")),
        )
        if queue and queue.available:
            psummary.running = max(psummary.running, queue.running)
            psummary.pending = max(psummary.pending, queue.pending + queue.waiting_on_deps)

    lanes = [
        pipelines_lane(by_key["woodpecker"], psummary, queue, items[0] if items else None, wp_problem),
    ]
    # Prefer the fresh snapshots from the data calls over the probe results.
    statuses = [repos.upstream if s.key == "woodpecker" else s for s in statuses]
    return OverviewOut(
        upstreams=statuses,
        lanes=lanes,
        pipelines=psummary,
        queue=queue,
        activity=_activity(items),
        generated_at=datetime.now(UTC),
    )

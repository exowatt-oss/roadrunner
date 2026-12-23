"""Woodpecker v3 REST adapter (server/router/api.go @ v3.18.1).

Only whitelisted fields are copied into our response models, Woodpecker
objects carry things like agent tokens that must never reach a browser.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

from app.schemas import (
    LogLine,
    PipelineDetail,
    PipelineOut,
    PipelinesOut,
    PipelineSummary,
    QueueOut,
    ReposOut,
    RepoSummary,
    Step,
    StepLogsOut,
    Workflow,
)
from app.services import runkind
from app.services.status import problem, snapshot
from app.upstreams.base import UpstreamError
from app.upstreams.hub import Hub
from app.util import as_int, first_line, parse_time, seconds_between

PAGE_SIZE = 25
MAX_LOG_LINES = 20_000
ACTIVE_STATES = {"running", "pending", "blocked"}


def _duration(started: datetime | None, finished: datetime | None, status: str) -> float | None:
    if started and finished:
        return seconds_between(started, finished)
    if started and status == "running":
        return seconds_between(started, datetime.now(UTC))
    return None


def woodpecker_link(hub: Hub, repo_id: int, number: int | None = None) -> str | None:
    base = hub.settings.woodpecker_public_url
    if not base:
        return None
    return f"{base}/repos/{repo_id}/pipeline/{number}" if number else f"{base}/repos/{repo_id}"


def commit_url(hub: Hub, full_name: str | None, sha: str | None) -> str | None:
    if not full_name or not sha or "/" not in full_name:
        return None
    return f"{hub.settings.github_url}/{full_name}/commit/{sha}"


_PR_REF = re.compile(r"^refs/pull/(\d+)/")


def pr_info(p: dict[str, Any]) -> tuple[int | None, str | None]:
    """(PR number, source branch) for pull-request pipelines, else (None, None).

    Woodpecker v3 keeps the *target* branch in `branch`, the PR ref in `ref`
    (`refs/pull/96/merge`) and `source:target` in `refspec`.
    """
    if not str(p.get("event") or "").startswith("pull_request"):
        return None, None
    m = _PR_REF.match(str(p.get("ref") or ""))
    number = int(m.group(1)) if m else None
    refspec = str(p.get("refspec") or "")
    source = refspec.split(":", 1)[0] if ":" in refspec else None
    return number, source or None


def to_summary(hub: Hub, p: dict[str, Any], repo_id: int, full_name: str) -> PipelineSummary:
    status = str(p.get("status") or "unknown")
    started = parse_time(p.get("started"))
    finished = parse_time(p.get("finished"))
    number = as_int(p.get("number")) or 0
    sha = p.get("commit") or None
    pr_number, source_branch = pr_info(p)
    return PipelineSummary(
        repo_id=repo_id,
        repo=full_name,
        number=number,
        status=status,
        event=p.get("event"),
        branch=p.get("branch") or None,
        ref=p.get("ref") or None,
        pr_number=pr_number,
        source_branch=source_branch,
        commit=sha,
        message=first_line(p.get("message")) or first_line(p.get("title")),
        author=p.get("author") or p.get("sender") or None,
        author_avatar=p.get("author_avatar") or None,
        created=parse_time(p.get("created")),
        started=started,
        finished=finished,
        duration_s=_duration(started, finished, status),
        forge_url=p.get("forge_url") or None,
        commit_url=commit_url(hub, full_name, sha),
        woodpecker_url=woodpecker_link(hub, repo_id, number),
        trigger=(trig := runkind.trigger(p.get("event"), p.get("variables"))),
        kind=runkind.kind(p.get("event"), trig),
    )


@functools.lru_cache(maxsize=8)
def _lane_map(watch_repos: str) -> Mapping[str, tuple[str, ...]]:
    from app.watcher import rules

    return MappingProxyType(
        {rc.repo.lower(): tuple(rc.deploy_workflows) for rc in rules.parse_watch_repos(watch_repos, [])}
    )


@functools.lru_cache(maxsize=8)
def _targets(spec: str) -> Mapping[str, str]:
    return MappingProxyType(runkind.parse_targets(spec))


def lane_repos(settings: Any) -> dict[str, list[str]]:
    """lower(Owner/name) → deploy workflows the outage watcher guards (WATCH_REPOS).

    The parse is memoised on the WATCH_REPOS string: list_repos calls lane_info once per repo
    (~380), and re-parsing ~200 watch entries for each made /api/now spend ~0.6 s here."""
    return {k: list(v) for k, v in _lane_map(settings.watch_repos or "").items()}


def lane_info(settings: Any, full_name: str) -> dict[str, Any]:
    wfs = list(_lane_map(settings.watch_repos or "").get(full_name.lower(), ()))
    return {
        "target": runkind.target(full_name, wfs, dict(_targets(settings.repo_targets or ""))),
        "deploy_workflows": wfs,
        "watched": bool(wfs),
    }


def apply_row(s: PipelineSummary, row: dict[str, Any] | None, first_deploy: int | None = None) -> PipelineSummary:
    """Merge the analytics collector's verdicts (deploy outcome, cache state) into a summary."""
    if not row:
        return s
    s.deploy_outcome = row.get("deploy_outcome")
    s.ci_state = row.get("ci_state")
    s.queue_s = row.get("queue_s")
    s.ci_s = row.get("ci_s")
    s.deploy_s = row.get("deploy_s")
    if row.get("trigger") and s.trigger == runkind.WEBHOOK and (s.event or "") == "manual":
        s.trigger = row["trigger"]
    s.kind = runkind.kind(s.event, s.trigger, s.deploy_outcome, first_deploy == s.number)
    return s


async def enrich(hub: Hub, items: list[PipelineSummary]) -> list[PipelineSummary]:
    """Best effort: without a database (or on any DB error) the summaries stay as they are."""
    from app.routers.analytics import _maybe_store

    store = _maybe_store(hub.settings)
    if store is None or not items:
        return items

    def load() -> tuple[dict, dict, dict]:
        manual = [i.commit for i in items if i.commit and is_manual_message(i.message)]
        return (
            store.rows_for([(i.repo_id, i.number) for i in items]),
            store.first_deploys(),
            store.messages_for(manual),
        )

    try:
        rows, firsts, messages = await asyncio.to_thread(load)
    except Exception:  # noqa: BLE001, enrichment must never break the live lists
        return items
    for i in items:
        apply_row(i, rows.get((i.repo_id, i.number)), firsts.get(i.repo_id))
        if i.commit and is_manual_message(i.message) and messages.get(i.commit):
            i.message = messages[i.commit]
    return items


def is_manual_message(msg: str | None) -> bool:
    return not msg or msg.strip().upper().startswith("MANUAL PIPELINE")


def to_repo(hub: Hub, r: dict[str, Any]) -> RepoSummary:
    rid = as_int(r.get("id")) or 0
    full = str(r.get("full_name") or f"{r.get('owner', '')}/{r.get('name', '')}")
    last = r.get("last_pipeline")
    return RepoSummary(
        id=rid,
        full_name=full,
        owner=r.get("owner"),
        name=r.get("name"),
        forge_url=r.get("forge_url"),
        active=bool(r.get("active", True)),
        last_pipeline=to_summary(hub, last, rid, full) if isinstance(last, dict) else None,
        **lane_info(hub.settings, full),
    )


def to_detail(hub: Hub, p: dict[str, Any], repo_id: int, full_name: str) -> PipelineDetail:
    base = to_summary(hub, p, repo_id, full_name)
    workflows: list[Workflow] = []
    for w in p.get("workflows") or []:
        w_started, w_finished = parse_time(w.get("started")), parse_time(w.get("finished"))
        w_state = str(w.get("state") or "unknown")
        steps = []
        for s in w.get("children") or []:
            s_started, s_finished = parse_time(s.get("started")), parse_time(s.get("finished"))
            s_state = str(s.get("state") or "unknown")
            steps.append(
                Step(
                    id=as_int(s.get("id")) or 0,
                    pid=as_int(s.get("pid")),
                    ppid=as_int(s.get("ppid")),
                    name=str(s.get("name") or "step"),
                    state=s_state,
                    type=s.get("type"),
                    exit_code=as_int(s.get("exit_code")),
                    error=s.get("error") or None,
                    started=s_started,
                    finished=s_finished,
                    duration_s=_duration(s_started, s_finished, s_state),
                )
            )
        steps.sort(key=lambda s: s.pid or 0)
        workflows.append(
            Workflow(
                id=as_int(w.get("id")) or 0,
                pid=as_int(w.get("pid")),
                name=str(w.get("name") or "workflow"),
                state=w_state,
                error=w.get("error") or None,
                started=w_started,
                finished=w_finished,
                duration_s=_duration(w_started, w_finished, w_state),
                agent_id=as_int(w.get("agent_id")),
                steps=steps,
            )
        )
    workflows.sort(key=lambda w: w.pid or 0)
    errors = []
    for e in p.get("errors") or []:
        msg = e.get("message") if isinstance(e, dict) else str(e)
        if msg:
            errors.append(str(msg)[:500])
    return PipelineDetail(**base.model_dump(), workflows=workflows, errors=errors)


async def list_repos(hub: Hub) -> ReposOut:
    up = hub.woodpecker
    try:
        raw = await up.get_json("/api/user/repos")
    except UpstreamError as exc:
        return ReposOut(upstream=snapshot(up, detail=exc.detail), problem=problem(exc))
    repos = [to_repo(hub, r) for r in raw or [] if isinstance(r, dict)]
    repos = [r for r in repos if r.active]
    epoch = datetime.min.replace(tzinfo=UTC)
    repos.sort(key=lambda r: (r.last_pipeline.created or epoch) if r.last_pipeline else epoch, reverse=True)
    return ReposOut(upstream=snapshot(up), repos=repos)


async def _repo(hub: Hub, repo_id: int) -> RepoSummary:
    raw = await hub.woodpecker.get_json(f"/api/repos/{repo_id}", ttl=30)
    return to_repo(hub, raw if isinstance(raw, dict) else {"id": repo_id})


async def list_pipelines(
    hub: Hub, repo_id: int, page: int = 1, branch: str | None = None, status: str | None = None
) -> PipelinesOut:
    up = hub.woodpecker
    params: dict[str, Any] = {"page": page, "perPage": PAGE_SIZE}
    if branch:
        params["branch"] = branch
    if status:
        params["status"] = status
    try:
        repo, raw = await asyncio.gather(_repo(hub, repo_id), up.get_json(f"/api/repos/{repo_id}/pipelines", params))
    except UpstreamError as exc:
        return PipelinesOut(upstream=snapshot(up, detail=exc.detail), problem=problem(exc), page=page)
    items = [to_summary(hub, p, repo_id, repo.full_name) for p in raw or [] if isinstance(p, dict)]
    items = await enrich(hub, items)
    return PipelinesOut(upstream=snapshot(up), repo=repo, pipelines=items, page=page, has_more=len(items) >= PAGE_SIZE)


async def get_pipeline(hub: Hub, repo_id: int, number: int) -> PipelineOut:
    up = hub.woodpecker
    try:
        repo, raw = await asyncio.gather(_repo(hub, repo_id), up.get_json(f"/api/repos/{repo_id}/pipelines/{number}"))
    except UpstreamError as exc:
        return PipelineOut(upstream=snapshot(up, detail=exc.detail), problem=problem(exc))
    detail = to_detail(hub, raw or {}, repo_id, repo.full_name)
    await enrich(hub, [detail])
    return PipelineOut(upstream=snapshot(up), repo=repo, pipeline=detail)


def _decode(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, list):  # some proxies serialise []byte as ints
        try:
            return bytes(data).decode("utf-8", "replace")
        except (TypeError, ValueError):
            return ""
    if isinstance(data, str):
        try:
            return base64.b64decode(data, validate=True).decode("utf-8", "replace")
        except ValueError:
            return data
    return str(data)


async def step_logs(hub: Hub, repo_id: int, number: int, step_id: int, finished: bool) -> StepLogsOut:
    up = hub.woodpecker
    try:
        raw = await up.get_json(f"/api/repos/{repo_id}/logs/{number}/{step_id}", ttl=300 if finished else 1.5)
    except UpstreamError as exc:
        if exc.status_code == 404:
            return StepLogsOut(lines=[])
        return StepLogsOut(problem=problem(exc))
    entries = raw if isinstance(raw, list) else []
    truncated = len(entries) > MAX_LOG_LINES
    lines = [
        LogLine(
            line=as_int(e.get("line")) or i,
            time=as_int(e.get("time")),
            text=_decode(e.get("data")).rstrip("\n"),
            type=as_int(e.get("type")),
        )
        for i, e in enumerate(entries[-MAX_LOG_LINES:])
        if isinstance(e, dict)
    ]
    return StepLogsOut(lines=lines, truncated=truncated)


async def queue_info(hub: Hub) -> QueueOut:
    """Admin-only endpoints; a non-admin token just yields `available=False`."""
    up = hub.woodpecker
    q, agents = await asyncio.gather(
        up.get_json("/api/queue/info"), up.get_json("/api/agents", ttl=15), return_exceptions=True
    )
    if isinstance(q, BaseException) and not isinstance(q, UpstreamError):
        raise q
    out = QueueOut(available=isinstance(q, dict))
    if isinstance(q, dict):
        stats = q.get("stats") or {}
        out.pending = as_int(stats.get("pending_count")) or len(q.get("pending") or [])
        out.waiting_on_deps = as_int(stats.get("waiting_on_deps_count")) or len(q.get("waiting_on_deps") or [])
        out.running = as_int(stats.get("running_count")) or len(q.get("running") or [])
        out.workers = as_int(stats.get("worker_count")) or 0
        out.paused = bool(q.get("paused"))
    if isinstance(agents, list):
        cutoff = datetime.now(UTC) - timedelta(seconds=90)
        online = 0
        for a in agents:
            seen = parse_time(a.get("last_contact")) if isinstance(a, dict) else None
            if seen and seen >= cutoff:
                online += 1
        out.agents_online = online
        out.agents_total = len(agents)
    return out


async def feed(hub: Hub) -> list[PipelineSummary]:
    """Latest pipelines across the token user's repos (`/api/user/feed`)."""
    raw = await hub.woodpecker.get_json("/api/user/feed")
    out = []
    for f in raw or []:
        if not isinstance(f, dict):
            continue
        rid = as_int(f.get("repo_id")) or 0
        item = dict(f)
        item["number"] = f.get("number")
        out.append(to_summary(hub, item, rid, str(f.get("full_name") or "")))
    return out

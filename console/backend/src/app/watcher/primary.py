"""Roadrunner-primary repos in the watcher tick.

These repos (``roadrunner_repos``, mode ``primary``, written by the onboarding API) are
deployed by Roadrunner on every push to main. They are never part of WATCH_REPOS: the
watcher never flips their ``ci_failsafe_deploy`` switch, never counts them toward the
global GitHub Actions trip. Unenrolled rows handled here never hand commits to GitHub
Actions; explicitly enrolled rows are excluded and handled by primary_lanes. This checker
checks that each main HEAD got its Roadrunner deploy and raises an alert event (Slack
when enabled) once per commit when it did not, failed, or hangs.

GitHub reads use the rr-ci-failsafe App: one GraphQL query per tick for every
HEAD, plus statuses (and, once a deploy is overdue, the emergency-deploy runs) for a
HEAD that has not settled yet.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import datetime, timedelta

from app.config import Settings
from app.watcher import rules
from app.watcher.rules import Head, RepoConfig
from app.watcher.sources import GitHubError, WoodpeckerError
from app.watcher.store import Store

SETTLED_BY = {"deployed": "roadrunner", "deployed_gha": "run", "skipped": "skip"}
# A HEAD whose Roadrunner pipeline still runs is not missing or stuck yet: a repo whose CI takes longer
# than the thresholds (robot-sim: ~75 min before its deploy step) would otherwise alert on every push.
WHILE_RUNNING = {"missing": "waiting", "stuck": "deploying"}
LIVE = ("pending", "running")


def still_running(wp, rc: RepoConfig, sha: str, verdict: str, detail: str) -> tuple[str, str]:
    """(verdict, detail), relaxed to waiting/deploying while a Woodpecker pipeline of ``sha`` is live.
    An unreadable Woodpecker waits too: an outage is the roadrunner_down alert's job."""
    if verdict not in WHILE_RUNNING or wp is None or not rc.woodpecker_repo_id:
        return verdict, detail
    try:
        live = [p for p in wp.pipelines(rc.woodpecker_repo_id) if p.get("commit") == sha and p.get("status") in LIVE]
    except WoodpeckerError:
        return WHILE_RUNNING[verdict], f"{sha[:7]}: Roadrunner pipeline state unreadable; checked again next tick"
    if not live:
        return verdict, detail
    return WHILE_RUNNING[verdict], f"{sha[:7]}: Roadrunner pipeline #{live[0].get('number')} still running"


def check_primary(
    settings: Settings,
    store: Store,
    gh,
    now: datetime,
    errors: list[str],
    emit: Callable[..., None],
    *,
    exclude: Collection[str] = (),
    wp=None,
) -> list[dict]:
    """One pass over the primary repos; returns the per-repo checks (also stored)."""
    rows = [r for r in store.roadrunner_repos("primary") if r["repo"] not in exclude]
    if not rows or gh is None:
        return []
    missing_after = timedelta(minutes=settings.roadrunner_missing_deploy_minutes)
    stuck_after = timedelta(minutes=settings.roadrunner_stuck_minutes)
    rcs = {
        r["repo"]: RepoConfig(
            repo=r["repo"],
            deploy_workflows=tuple(w for w in (r["deploy_workflows"] or "").split(",") if w),
            deploy_branch=r["branch"] or "main",
            woodpecker_repo_id=r["wp_repo_id"],
        )
        for r in rows
    }
    try:
        shas = gh.main_shas(list(rcs.values()))
    except GitHubError as e:
        errors.append(f"roadrunner: {e}")
        shas = {}
    settled = store.settled_heads(list(shas.items()))
    out = []
    for row in rows:
        repo, rc = row["repo"], rcs[row["repo"]]
        last = row["last_check"] or {}
        try:
            sha = shas.get(repo)
            if sha and settled.get(repo):
                if last.get("sha") != sha:  # settled by an earlier pass; just record it
                    chk = {"sha": sha, "verdict": "deployed", "detail": f"{sha[:7]} settled", "at": now.isoformat()}
                    store.roadrunner_check(repo, chk)
                    last = chk
                out.append({"repo": repo, **last})
                continue
            mh = gh.main_head(rc)
            head = Head(repo=repo, sha=mh.sha, first_seen_at=store.first_seen(repo, mh.sha, now), message=mh.message)
            state = gh.failsafe_state(rc, mh.sha)
            gha = False
            if state != "success" and rc.deploy_workflows and now - head.first_seen_at >= missing_after:
                gha = any(r.head_sha == mh.sha and r.conclusion == "success" for r in gh.deploy_runs(rc))
            verdict, detail = rules.primary_verdict(head, state, gha, now, missing_after, stuck_after)
            verdict, detail = still_running(wp, rc, mh.sha, verdict, detail)
            if verdict in SETTLED_BY:
                store.settle_head(repo, mh.sha, SETTLED_BY[verdict], now)
            kind = rules.PRIMARY_ALERTS.get(verdict)
            if kind and store.count_events(kind, repo, mh.sha) == 0:
                link = f"{settings.public_url}/repos/{rc.woodpecker_repo_id}" if rc.woodpecker_repo_id else ""
                emit(
                    kind,
                    f"{repo}: {detail}" + (f", {link}" if link else ""),
                    now,
                    title=f"Roadrunner: {repo} {verdict}",
                    level="warn",
                    repo=repo,
                    sha=mh.sha,
                    data={"verdict": verdict, "failsafe_state": state},
                )
            chk = {"sha": mh.sha, "verdict": verdict, "detail": detail, "at": now.isoformat()}
            if (last.get("sha"), last.get("verdict")) != (mh.sha, verdict):
                store.roadrunner_check(repo, chk)
            out.append({"repo": repo, **chk})
        except GitHubError as e:
            errors.append(f"{repo}: {e}")
    return out

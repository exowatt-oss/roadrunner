"""Production release/ownership evidence for enrolled standalone-primary fallbacks.

A fleet outage does not authorize red source or takeover of an unconfirmed deployment.
Read the newest exact-SHA default-branch push/manual pipeline, not PR validation.
The small reviewed primary recipes have one `ci` prerequisite; unknown shape fails closed.
"""

from app.watcher.primary_lanes import Authorization
from app.watcher.rules import Head, RepoConfig
from app.watcher.sources import GitHubError, WoodpeckerError

LIVE = frozenset({"pending", "running", "queued", "waiting", "blocked"})
RED = frozenset({"failure", "error", "killed", "canceled", "cancelled"})


def _state(workflow):
    return workflow.get("state") or workflow.get("status")


def authorize(c, rc: RepoConfig, head: Head, fs: str | None) -> Authorization:
    """Fail closed on missing CI/ownership evidence; missing confirmed pipeline is due."""
    if rc.after:
        try:
            ci = c.gh.required_ci_state(rc, head.sha)
        except GitHubError:
            return Authorization("waiting", "required exact-SHA release CI is unreadable")
        if ci.get("state") != "ready":
            return Authorization(
                "blocked" if ci.get("state") == "failed" else "waiting", ci.get("detail", "CI unknown")
            )
    if c.wp is None:
        return Authorization("waiting", "Roadrunner deployment ownership is not configured")
    try:
        rid = rc.woodpecker_repo_id or c.wp.repo_id(rc.repo)
        pipelines = [
            p
            for p in c.wp.pipelines(rid)
            if p.get("commit") == head.sha
            and p.get("branch") == rc.deploy_branch
            and p.get("event") in {"push", "manual"}
        ]
        if not pipelines:
            if fs == "pending":
                return Authorization("waiting", "pending deploy has no confirmed terminal owner")
            return Authorization("allowed", "confirmed no current-SHA release pipeline")
        latest = max(pipelines, key=lambda p: int(p.get("number") or 0))
        detail = c.wp.pipeline(rid, latest["number"])
    except WoodpeckerError:
        return Authorization("waiting", "Roadrunner CI/deploy ownership is unreadable")
    if detail.get("commit") != head.sha or detail.get("branch") != rc.deploy_branch:
        return Authorization("waiting", "Roadrunner detail does not confirm the requested SHA/branch")
    workflows = detail.get("workflows") or []
    ci_workflows = [w for w in workflows if w.get("name") == "ci"]
    if len(ci_workflows) != 1:
        return Authorization("waiting", "required Roadrunner CI workflow is unconfirmed")
    ci = ci_workflows[0]
    ci_state = _state(ci)
    steps = ci.get("children") or []
    step_states = [_state(s) for s in steps]
    if ci_state in RED or any(s in RED for s in step_states):
        return Authorization("blocked", "latest exact-SHA Roadrunner CI failed or was cancelled")
    if ci_state != "success" or not steps or any(s != "success" for s in step_states):
        return Authorization("waiting", "latest exact-SHA Roadrunner CI is live or unconfirmed")
    deploys = [w for w in workflows if w.get("name") == "deploy"]
    if not deploys:
        return Authorization("waiting", "Roadrunner deployment workflow ownership is unconfirmed")
    if any(_state(w) in LIVE or any(_state(s) in LIVE for s in w.get("children") or []) for w in deploys):
        return Authorization("waiting", "Roadrunner deployment ownership is live")
    if latest.get("status") in LIVE or any(_state(w) not in RED | {"success", "skipped"} for w in deploys):
        return Authorization("waiting", "Roadrunner deployment ownership is not confirmed terminal")
    return Authorization("allowed", "exact-SHA release CI passed and Roadrunner deployment is terminal")

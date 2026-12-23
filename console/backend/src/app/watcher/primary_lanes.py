"""Explicit automatic fallback for the two standalone Roadrunner-primary apps.

The registry stays ``primary``; WATCH_REPOS and ``ci_failsafe_deploy`` are untouched.
An opt-in watch_repo_lanes row supplies only the existing fallback/resume/hold state.
The shared lane driver owns that state machine; this adapter changes the assumptions
that do not hold for an ungated primary deploy and a manual-only emergency workflow.

Enrollment and each actuation pass re-read the actual default branch and reviewed
workflow contract. Authorization is injected by the caller: absence/unknown fails
closed, never treating failed release CI or live RR deployment as infrastructure.
No workflow is enabled/disabled, including emergency workflows disabled by a human.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from app.config import Settings
from app.watcher import lanes
from app.watcher.rules import Head, RepoConfig, Run
from app.watcher.sources import GitHubError, WoodpeckerError, ghost_runs
from app.watcher.store import Store


# Deliberately not a general onboarding route: the reviewed population of
# registry-primary apps that may gain automatic fallback is set by the operator.
#   ROADRUNNER_PRIMARY_REPOS          comma-separated owner/name list (default: none)
#   ROADRUNNER_REUSABLE_DEPLOY_REPO   repo holding the reusable emergency deploy workflow
#   ROADRUNNER_REVIEWED_DEPLOY_BLOBS  git blob ids of that workflow you have reviewed
# The reviewed blob list is a content-validation allowlist, NOT a pinned dispatch SHA.
def _env_set(name: str) -> frozenset[str]:
    return frozenset(x.strip() for x in os.environ.get(name, "").split(",") if x.strip())


PRIMARY_REPOS = _env_set("ROADRUNNER_PRIMARY_REPOS")
EMERGENCY = "deploy-app.yml"
REUSABLE_REPO = os.environ.get("ROADRUNNER_REUSABLE_DEPLOY_REPO", "acme-org/.github").strip()
REUSABLE_PATH = ".github/workflows/deploy-app.yml"
REVIEWED_TARGET_BLOBS = _env_set("ROADRUNNER_REVIEWED_DEPLOY_BLOBS")
CALLER = f"""name: Emergency deploy (GitHub Actions)
on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  deploy:
    uses: {REUSABLE_REPO}/{REUSABLE_PATH}@main
    secrets:
      DEPLOY_API_KEY: ${{{{ secrets.DEPLOY_API_KEY }}}}
"""


class EnrollmentError(ValueError):
    """The primary/manual-emergency contract is unsupported; fail closed."""


@dataclass(frozen=True)
class Authorization:
    state: Literal["allowed", "blocked", "waiting"]
    reason: str


# The callback must read exact-current-SHA release CI AND deployment ownership.
# allowed: confirmed infrastructure/missing pipeline, no live RR/target deployment.
# blocked: known failed code/quality/release gate (not an infrastructure outage).
# waiting: healthy running CI, live/unconfirmed ownership, or unreadable evidence.
Authorizer = Callable[[Any, RepoConfig, Head, str | None], Authorization]


def _canonical(text: str) -> str:
    """Compare the supported small caller exactly, ignoring only blank/comment lines.

    This is not a permissive YAML parser: added triggers, inputs, jobs, gates, with/ref
    overrides and target changes require review instead of silently broadening scope.
    """
    return "\n".join(line.rstrip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))


def _blob(text: str) -> str:
    data = text.encode()
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def validate(store: Store, source, repo: str, watched: Collection[str] = ()) -> RepoConfig:
    """Read-only enrollment validation using BotGitHub's existing req/file surface.

    Do not infer branch=main or workflow names from defaults. The emergency caller
    must be the reviewed manual-only redeploy route; first-deploy is never selected
    for automatic fallback. The full called workflow is checked too, not just its URL.
    """
    row = store.roadrunner_repo(repo)
    if not row or row.get("mode") != "primary":
        raise EnrollmentError("requires an existing registry-primary row")
    repo = row["repo"]
    if repo not in PRIMARY_REPOS:
        raise EnrollmentError("outside the reviewed standalone-primary population")
    if repo.lower() in {r.lower() for r in watched}:
        raise EnrollmentError("a watched repo is not a standalone-primary fallback candidate")
    metadata = source.req("GET", f"/repos/{repo}") or {}
    if metadata.get("is_template") or metadata.get("archived"):
        raise EnrollmentError("templates and archived repos cannot enroll")
    branch = row.get("branch")
    if not branch or metadata.get("default_branch") != branch:
        raise EnrollmentError("registry branch must match the actual default branch")
    if branch != "main":
        # The reviewed RR deploy.yaml's own guard currently only permits main.
        raise EnrollmentError("reviewed primary deploy contract requires default branch main")
    workflows = tuple(w.strip() for w in (row.get("deploy_workflows") or "").split(",") if w.strip())
    if EMERGENCY not in workflows or any("/" in w or not w.endswith((".yml", ".yaml")) for w in workflows):
        raise EnrollmentError("registry must name the actual emergency workflow")
    if not isinstance(row.get("wp_repo_id"), int) or row["wp_repo_id"] <= 0:
        raise EnrollmentError("requires the onboarded Woodpecker repository id")
    deploy = source.file(repo, ".woodpecker/deploy.yaml", branch)
    if not deploy or "ci_failsafe_deploy" in deploy:
        raise EnrollmentError("primary deploy must exist and remain ungated")
    declared = re.search(r"--deploy-workflows=([\w.,|\-]+)", deploy)
    if not declared or set(declared[1].replace("|", ",").split(",")) != set(workflows):
        raise EnrollmentError("registry workflows do not match the primary interlock")
    if "failsafe" not in deploy or '--sha="$$CI_COMMIT_SHA"' not in deploy:
        raise EnrollmentError("primary deploy must retain its commit-aware interlock")
    caller = source.file(repo, f".github/workflows/{EMERGENCY}", branch)
    if caller is None or _canonical(caller) != _canonical(CALLER):
        raise EnrollmentError("emergency workflow must match the reviewed manual-only redeploy caller")
    target = source.file(REUSABLE_REPO, REUSABLE_PATH, "main")
    if target is None or _blob(target) not in REVIEWED_TARGET_BLOBS:
        raise EnrollmentError("called emergency workflow target/verify semantics need review")
    return RepoConfig(
        repo=repo,
        deploy_workflows=workflows,
        deploy_branch=branch,
        paths_ignore=(),  # primary deploy has no Markdown ignore; manual deploy has no push filters
        woodpecker_repo_id=row["wp_repo_id"],
    )


def enroll(
    store: Store,
    source,
    repo: str,
    actor: str,
    reason: str,
    now: datetime,
    *,
    confirm: bool,
    authorize: Authorizer | None,
    watched: Collection[str] = (),
) -> RepoConfig:
    """Explicit opt-in only. Called by a future SSO/person-only lead-owned API.

    Validates before writing the lane row. The registry mode/primary deploy path
    never change. No network deploy, workflow toggle or switch write is performed.
    """
    if not confirm or not actor or len(reason.strip()) < 3:
        raise EnrollmentError("explicit confirmation, actor and reason are required")
    if not callable(authorize):
        raise EnrollmentError("production CI/ownership authorization must be supplied before enrollment")
    rc = validate(store, source, repo, watched)
    store.lane_set_mode(rc.repo, lanes.ROADRUNNER_FIRST, actor, reason.strip(), now)
    return rc


def enrolled(store: Store) -> set[str]:
    """Opted-in primary names, used to exclude duplicate alert-only primary checks."""
    primary = {r["repo"] for r in store.roadrunner_repos("primary") if r["repo"] in PRIMARY_REPOS}
    return {r["repo"] for r in store.lanes() if r["repo"] in primary and r["mode"] == lanes.ROADRUNNER_FIRST}


@dataclass
class PrimaryAdapter:
    authorize_head: Authorizer | None
    manual_only: bool = True

    def baseline(self, c, rc: RepoConfig) -> dict[str, dict]:
        """Use the shared durable ledger, but never pin-disable a manual emergency.

        An active baseline is necessary but not sufficient to dispatch: the actual
        state is re-read immediately before sending, so human disablement wins.
        A disabled baseline remains disabled even if someone later enables it.
        """
        existing = {r["workflow"]: r for r in c.store.ledger_repo(rc.repo) if r["phase"] == "pinned"}
        if EMERGENCY not in existing:
            state = c.gh.workflow_state(rc, EMERGENCY)
            c.store.ledger_pin(rc.repo, EMERGENCY, state, state, c.now)
            c.store.event(
                "primary_emergency_baseline",
                "manual emergency workflow baseline recorded; state unchanged",
                repo=rc.repo,
                data={"workflow": EMERGENCY, "baseline_state": state},
                at=c.now,
            )
            existing = {r["workflow"]: r for r in c.store.ledger_repo(rc.repo) if r["phase"] == "pinned"}
        return {EMERGENCY: existing[EMERGENCY]}

    def apply(self, c, rc, pinned, enabled: bool) -> None:
        """Manual-only workflow enablement does not add a push trigger: leave it alone."""

    def authorize(self, c, rc: RepoConfig, head: Head, fs: str | None) -> Authorization:
        if not callable(self.authorize_head):
            return Authorization("waiting", "primary CI/ownership authorization is not configured")
        try:
            result = self.authorize_head(c, rc, head, fs)
        except (GitHubError, WoodpeckerError):
            return Authorization("waiting", "primary CI/ownership evidence could not be read")
        if not isinstance(result, Authorization) or result.state not in {"allowed", "blocked", "waiting"}:
            return Authorization("waiting", "primary CI/ownership evidence is unknown")
        return result

    @staticmethod
    def matches_run(rc: RepoConfig, event: dict, run: Run) -> bool:
        return (
            (event.get("data") or {}).get("workflow") == EMERGENCY
            and run.workflow_path.split("@")[0] == f".github/workflows/{EMERGENCY}"
            and run.head_branch == rc.deploy_branch
            and run.id not in (event.get("data") or {}).get("existing_run_ids", [])
        )

    def dispatch(self, c, rc: RepoConfig, pinned: dict[str, dict], head: Head, runs: list[Run]) -> None:
        """Latest-branch dispatch, once per requested HEAD; never an older-SHA rerun.

        A 204 is acceptance, not deployment. Record/reconcile real run SHA/ID.
        A branch advance between read and POST is possible and explicitly recorded.
        """
        if (pinned.get(EMERGENCY) or {}).get("baseline_state") != "active":
            return
        if any(r.head_sha == head.sha for r in runs):
            return
        busy = [r for r in runs if r.status != "completed"]
        if busy and {r.id for r in busy} - ghost_runs(c.gh, rc, busy, c.now, c.ghost_after):
            return  # a run GitHub never gave a job (a ghost) is not an active deploy
        current = c.gh.main_head(rc)
        if current.sha != head.sha:
            c.store.event(
                "lane_gha_superseded",
                "branch advanced before primary fallback dispatch; re-evaluate HEAD",
                repo=rc.repo,
                sha=head.sha,
                data={"current_sha": current.sha},
                at=c.now,
            )
            return
        # Recheck the release gate and live deployment owner right before the claim/send.
        state = c.gh.failsafe_state(rc, head.sha)
        if state == "success" or self.authorize(c, rc, head, state).state != "allowed":
            return
        if c.gh.workflow_state(rc, EMERGENCY) != "active":
            return  # never enable a human-disabled emergency workflow
        if not c.store.claim_lane_dispatch(rc.repo, head.sha, EMERGENCY, c.now):
            return
        data = {
            "workflow": EMERGENCY,
            "how": "dispatch",
            "requested_sha": head.sha,
            "ref": rc.deploy_branch,
            "existing_run_ids": [r.id for r in runs],
        }
        c.store.event(
            "lane_gha_dispatch_requested",
            "claimed primary fallback request before external send",
            repo=rc.repo,
            sha=head.sha,
            data=data,
            at=c.now,
        )
        # Ambiguous transport errors retain the atomic claim for later reconciliation.
        # A definite false (422) is unsupported, NOT permission to rerun old source.
        if not c.gh.dispatch(rc, EMERGENCY, rc.deploy_branch):
            c.store.release_lane_dispatch(rc.repo, head.sha)
            c.store.event(
                "primary_gha_dispatch_rejected",
                "emergency dispatch rejected; no run was re-run",
                repo=rc.repo,
                sha=head.sha,
                data=data,
                at=c.now,
            )
            raise GitHubError("primary emergency dispatch rejected; workflow contract must be revalidated")
        event = {"data": data}
        observed = [
            r
            for r in c.gh.deploy_runs(rc)
            if r.event == "workflow_dispatch"
            and r.created_at >= c.now - timedelta(seconds=30)
            and self.matches_run(rc, event, r)
        ]
        if observed:
            actual = min(observed, key=lambda r: r.created_at)
            data.update(run=actual.id, run_sha=actual.head_sha, superseded=actual.head_sha != head.sha)
            c.store.event(
                "lane_gha_dispatch_observed",
                "observed actual primary fallback run",
                repo=rc.repo,
                sha=head.sha,
                data=data,
                at=c.now,
            )
        c.store.event(
            "lane_gha_dispatched",
            "primary emergency workflow dispatched on the current default branch",
            repo=rc.repo,
            sha=head.sha,
            data=data,
            at=c.now,
        )
        c.actions.append(
            f"{rc.repo}: dispatched manual emergency for latest {rc.deploy_branch} (requested {head.sha[:7]})"
        )


def run_pass(
    settings: Settings,
    store: Store,
    gh,
    now: datetime,
    health: lanes.Health,
    errors: list[str],
    actions: list[str],
    emit: Callable,
    pmap: Callable,
    *,
    source,
    authorize: Authorizer | None,
    watched: Collection[str] = (),
    wp=None,
) -> None:
    """Run the existing lane state machine for explicitly enrolled primary rows only.

    Caller supplies the same real Roadrunner health sample as watched lanes. There
    is no synthetic primary health. The shared driver must have its optional adapter
    hooks installed; integration deliberately does not put these configs in WATCH_REPOS.
    """
    if not settings.watch_actuate or gh is None:
        return
    names = enrolled(store)
    rows = {r["repo"]: r for r in store.lanes() if r["repo"] in names}
    configs: dict[str, RepoConfig] = {}
    for name in sorted(names):
        try:
            configs[name] = validate(store, source, name, watched)
        except EnrollmentError as e:
            errors.append(f"{name}: primary fallback: {e}")
        except Exception as e:  # source errors can contain request bodies; never propagate them to the UI
            if type(e).__name__ not in {"BotGitHubError", "GitHubError"}:
                raise
            errors.append(f"{name}: primary fallback metadata read failed")
    # Primary manual-baseline rows must never enter the watched _restore/_apply path.
    pinned: dict[str, list[dict]] = {}
    for row in store.ledger("pinned"):
        if row["repo"] in PRIMARY_REPOS:
            if row["repo"] not in names:
                # Unenrollment closes bookkeeping only: baseline was never changed.
                store.ledger_update(row["repo"], row["workflow"], phase="done")
            elif row["repo"] in configs:
                pinned.setdefault(row["repo"], []).append(row)
    if not configs:
        return
    lanes.run_pass(
        settings,
        store,
        gh,
        now,
        health,
        {name: rows[name] for name in configs},
        pinned,
        configs,
        errors,
        actions,
        emit,
        pmap,
        wp=wp,
        adapter=PrimaryAdapter(authorize),
    )
    for name in configs:
        check = (store.lane(name) or {}).get("last_check")
        if check:
            store.roadrunner_check(name, check)

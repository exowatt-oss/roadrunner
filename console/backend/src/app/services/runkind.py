"""What a run *is*, in words a person reads at a glance. Pure; unit-tested.

* :func:`trigger`, how the run started: a forge webhook, the outage watcher, the
  sweeper's head-SHA reconciler, a person (manual), or a schedule.
* :func:`kind`, what the run did, for the badge every list shows: a failsafe
  deploy (the interlock printed ``deployed``), the repo's first failsafe deploy,
  or, when nothing shipped, the trigger / event class (PR checks, push CI…).
* :func:`target`, where the repo's failsafe deploy goes (the apps platform API,
  ECR + SSM, ECR + ECS, CDK, Compose over SSH).
"""

from __future__ import annotations

from typing import Any

# --------------------------------------------------------------------- trigger

WEBHOOK = "webhook"
WATCHER = "watcher"  # manual pipeline created by the outage watcher (CI_FAILSAFE_TRIGGER)
RECONCILE = "reconcile"  # manual pipeline created by the webhook sweeper (CI_RECONCILED)
MANUAL = "manual"
CRON = "cron"
DEPLOYMENT = "deployment"


def trigger(event: str | None, variables: dict[str, Any] | None = None) -> str:
    ev = (event or "").lower()
    v = variables or {}
    if ev == "manual":
        if str(v.get("CI_FAILSAFE_TRIGGER") or "").strip():
            return WATCHER
        if str(v.get("CI_RECONCILED") or "").strip():
            return RECONCILE
        return MANUAL
    if ev == "cron":
        return CRON
    if ev in ("deployment", "deploy", "promote"):
        return DEPLOYMENT
    return WEBHOOK


def safe_variables(variables: Any) -> dict[str, str]:
    """Only the variables the console understands, never pass the rest through."""
    if not isinstance(variables, dict):
        return {}
    keep = ("CI_FAILSAFE_TRIGGER", "CI_RECONCILED")
    return {k: str(variables[k])[:80] for k in keep if variables.get(k) not in (None, "")}


# --------------------------------------------------------------------- kind

DEPLOY = "deploy"
FIRST_DEPLOY = "first_deploy"
PR = "pr"
PUSH = "push"
TAG = "tag"

KINDS = (FIRST_DEPLOY, DEPLOY, WATCHER, RECONCILE, MANUAL, CRON, PR, PUSH, TAG)


def kind(event: str | None, trig: str | None, deploy_outcome: str | None = None, first_deploy: bool = False) -> str:
    """The run's badge. Shipping wins; otherwise how it started; otherwise the event."""
    if deploy_outcome in ("deployed", "failed"):
        return FIRST_DEPLOY if (first_deploy and deploy_outcome == "deployed") else DEPLOY
    if trig in (WATCHER, RECONCILE, MANUAL, CRON):
        return trig
    ev = (event or "").lower()
    if ev.startswith("pull_request"):
        return PR
    if ev in ("tag", "release"):
        return TAG
    return PUSH


# --------------------------------------------------------------------- deploy target

PROVISIONING = "provisioning"
ECR_SSM = "ecr-ssm"
ECR_ECS = "ecr-ecs"
CDK = "cdk"
COMPOSE = "compose"
TARGETS = (PROVISIONING, ECR_SSM, ECR_ECS, CDK, COMPOSE)

# Where each onboarded repo's failsafe deploy goes (ci-dagger primitive). A repo whose
# GitHub deploy workflow is the internal-app `deploy-app.yml` deploys via the apps platform API.
DEFAULT_TARGETS: dict[str, str] = {
    "acme-apps/web-app": ECR_SSM,
    "acme-apps/agent-core": CDK,
    "acme-org/chat-bots": ECR_ECS,
    "acme-org/inventory-sync": COMPOSE,
}


def parse_targets(spec: str) -> dict[str, str]:
    """``REPO_TARGETS``: ``Owner/name=target,…`` (unknown targets are ignored)."""
    out: dict[str, str] = {}
    for item in (spec or "").split(","):
        repo, _, tgt = item.partition("=")
        repo, tgt = repo.strip().lower(), tgt.strip().lower()
        if repo and tgt in TARGETS:
            out[repo] = tgt
    return out


def target(
    full_name: str | None, deploy_workflows: list[str] | None = None, overrides: dict[str, str] | None = None
) -> str | None:
    key = (full_name or "").lower()
    if overrides and key in overrides:
        return overrides[key]
    if key in DEFAULT_TARGETS:
        return DEFAULT_TARGETS[key]
    if deploy_workflows and any(w.lower().startswith("deploy-app") for w in deploy_workflows):
        return PROVISIONING
    return None

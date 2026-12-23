"""Roadrunner onboarding: put an acme-org (or ROADRUNNER_EXTRA_ORGS) repo on Roadrunner (Woodpecker + Dagger)
in one idempotent call.

Roadrunner is the Woodpecker + Dagger lane. Two modes:

* ``primary``, Roadrunner builds and deploys every push to main (the repo's
  ``.woodpecker/deploy.yaml`` runs the interlocked deploy unconditionally; GitHub
  Actions keeps only a manual "emergency deploy"). The outage watcher alerts when a
  main HEAD gets no Roadrunner deploy; it never hands such a repo to GitHub Actions.
* ``ci``, checks only (e.g. the app templates themselves).

The 178 repos onboarded before this (GitHub Actions primary, Roadrunner as the
failsafe behind ``ci_failsafe_deploy``) are not touched by any of this.

Credentials and authorization. The GitHub side runs as the machine user
``rr-woodpecker-bot`` (``GITHUB_BOT_TOKEN``). The bot cannot grant itself
anything: activation (webhook creation) needs GitHub *admin* on the repo, which only
a repo admin can give it. That grant is the proof that someone allowed to administer
the repo asked for this. Once it is there, onboarding

1. checks the repo's Roadrunner pipeline files (and the manifest name),
2. activates the repo in Woodpecker as the bot (Woodpecker creates the webhook),
   or takes over an existing activation,
3. verifies the webhook,
4. gives the ``woodpecker-bot`` team ``push`` and removes the bot's own admin grant,
5. records the repo in the console database (the watcher reads it from there),
6. for ``primary``: starts a pipeline on main unless HEAD already has one, on a new
   app that pipeline is the first deploy.

Every step is idempotent; a re-run reports what was already in place.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from app.config import Settings
from app.watcher import rules
from app.watcher.primary_lanes import PRIMARY_REPOS
from app.watcher.sources import Woodpecker, WoodpeckerError
from app.watcher.store import Store

# app-template-* manifest placeholders: a repo still carrying one has not been set up yet,
# and a first deploy would create a container under the placeholder name.
PLACEHOLDER_NAMES = frozenset({"my-app", "my-fastapi-app", "my-streamlit-app", "my-static-site"})
REPO_RE = re.compile(r"^(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/(?P<name>[A-Za-z0-9._-]{1,100})$")
_WORKFLOWS_RE = re.compile(r"--deploy-workflows=([A-Za-z0-9._,|-]+)")
_NAME_RE = re.compile(r"^name:\s*['\"]?([A-Za-z0-9._-]+)", re.MULTILINE)
WANTED_SETTINGS = {"require_approval": "forks", "timeout": 45, "allow_pr": True}
MOVED = (301, 302, 307, 308)


class OnboardError(Exception):
    """An expected refusal: ``code`` is machine-readable, ``status`` the HTTP status."""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def body(self) -> dict:
        return {"error": self.code, "message": self.message, **self.extra}


class BotGitHubError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class BotGitHub:
    """GitHub REST as rr-woodpecker-bot. Short timeouts; never logs the token."""

    def __init__(self, api: str, token: str, timeout: float = 10.0):
        self.api = api.rstrip("/")
        self._http = httpx.Client(
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "roadrunner-console",
            },
        )

    def close(self) -> None:
        self._http.close()

    def req(self, method: str, path: str, ok404: bool = False, **kw: Any) -> Any:
        try:
            r = self._http.request(method, f"{self.api}{path}", **kw)
        except httpx.HTTPError as e:
            raise BotGitHubError(f"{method} {path}: {type(e).__name__}") from e
        loc = r.headers.get("location", "")
        if r.status_code in MOVED and loc.startswith(self.api + "/"):
            # A renamed or transferred repo: GitHub answers the old name with a redirect to
            # /repositories/<id>/… (with the query). Followed once, on the GitHub API host only.
            follow = {k: v for k, v in kw.items() if not (k == "params" and "?" in loc)}
            try:
                r = self._http.request(method, loc, **follow)
            except httpx.HTTPError as e:
                raise BotGitHubError(f"{method} {path} (moved): {type(e).__name__}") from e
        if r.status_code == 404 and ok404:
            return None
        if r.status_code >= 300:
            msg = ""
            try:
                msg = str((r.json() or {}).get("message", ""))[:160]
            except ValueError:
                pass
            raise BotGitHubError(f"{method} {path}: HTTP {r.status_code} {msg}".strip(), r.status_code)
        return r.json() if r.content else {}

    def file(self, repo: str, path: str, ref: str) -> str | None:
        d = self.req("GET", f"/repos/{repo}/contents/{path}", ok404=True, params={"ref": ref})
        if not d or d.get("type") != "file":
            return None
        return base64.b64decode(d.get("content") or "").decode("utf-8", "replace")


@dataclass
class Report:
    repo: str
    mode: str
    steps: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def step(self, name: str, status: str, detail: str = "") -> None:
        self.steps.append({"name": name, "status": status, "detail": detail})


def admin_grant_command(repo: str, bot: str) -> str:
    return f"gh api -X PUT repos/{repo}/collaborators/{bot} -f permission=admin"


def _needs_grant(repo: str, s: Settings, why: str) -> OnboardError:
    return OnboardError(
        409,
        "needs_admin_grant",
        f"{why} A repo admin must make {s.roadrunner_bot_login} an admin of {repo} first (Roadrunner "
        "removes that grant again as soon as it has set the repo up), then call this again.",
        command=admin_grant_command(repo, s.roadrunner_bot_login),
    )


def onboard_orgs(s: Settings) -> list[str]:
    """The orgs whose repos may be onboarded: roadrunner_org, then roadrunner_extra_orgs."""
    return [s.roadrunner_org, *(o.strip() for o in s.roadrunner_extra_orgs.split(",") if o.strip())]


def parse_repo(repo: str, s: Settings) -> str:
    m = REPO_RE.match(repo.strip())
    orgs = {o.lower(): o for o in onboard_orgs(s)}
    if not m or m["owner"].lower() not in orgs:
        raise OnboardError(400, "bad_repo", f"repo must be <org>/<name> with <org> one of {', '.join(orgs.values())}")
    return f"{orgs[m['owner'].lower()]}/{m['name']}"


def _refuse_watched(repo: str, s: Settings) -> None:
    """A primary repo must have left WATCH_REPOS first: the watcher would otherwise keep flipping its
    ci_failsafe_deploy switch and GitHub Actions deploy workflow (failsafe / Roadrunner-first)."""
    if any(rc.repo.lower() == repo.lower() for rc in rules.parse_watch_repos(s.watch_repos, [])):
        raise OnboardError(
            409,
            "watched",
            f"{repo} is still in WATCH_REPOS (failsafe or Roadrunner-first): remove it from the console's WATCH_REPOS "
            "and redeploy the console first, then onboard it as primary",
        )


def _retire_lane(store: Store, repo: str, actor: str, now: datetime, rep: Report) -> None:
    """A repo that graduates from Roadrunner-first to primary drops its lane row: primary has no automatic
    GitHub Actions fallback. The two reviewed primary-fallback apps keep theirs (watcher/primary_lanes.py)."""
    if repo in PRIMARY_REPOS or store.lane(repo) is None:
        return
    old = store.lane_delete(repo) or {}
    store.event(
        "lane_retired",
        f"{repo}: Roadrunner-first lane retired by {actor} (now Roadrunner-primary)",
        actor=actor,
        repo=repo,
        at=now,
        data={"lane": json.loads(json.dumps(old, default=str))},
    )
    rep.step("lane", "done", "Roadrunner-first lane retired: primary has no automatic GitHub Actions fallback")


def _retire_primary(s: Settings, store: Store, names: list[str], actor: str, now: datetime, rep: Report) -> None:
    """Mode ``ci``: nothing may keep expecting deploys. The primary check reads only ``primary`` rows
    (watcher/primary.py) and primary-fallback enrollment needs a ``primary`` row (primary_lanes.enrolled),
    so the mode itself stops both; what is left is retired here: any lane row under the repo's names:
    a Roadrunner-first leftover or a primary-fallback enrollment, is deleted (as ``_retire_lane``; its
    pinned ledger rows are restored/closed by the next tick), and the row's last primary verdict
    (e.g. ``missing``) is cleared. Only for a repo that was ``primary``; a lane of a repo that is in
    WATCH_REPOS again belongs to the failsafe/Roadrunner-first watcher and is left alone."""
    watched = {rc.repo.lower() for rc in rules.parse_watch_repos(s.watch_repos, [])}
    retired = ["primary deploy check (no missing-deploy alerts) and its last verdict"]
    store.roadrunner_check(names[0], {})
    for name in dict.fromkeys(names):
        if store.lane(name) is None:
            continue
        if name.lower() in watched:
            rep.warnings.append(f"{name} is in WATCH_REPOS: its deploy lane is the watcher's and stays")
            continue
        old = store.lane_delete(name) or {}
        store.event(
            "lane_retired",
            f"{old.get('repo') or name}: deploy lane retired by {actor} (now Roadrunner ci: checks only)",
            actor=actor,
            repo=old.get("repo") or name,
            at=now,
            data={"lane": json.loads(json.dumps(old, default=str))},
        )
        retired.append(f"{old.get('repo') or name} lane ({old.get('mode')})")
    rep.step("primary_retired", "done", "; ".join(retired))


# The repo's agent instructions files; onboarding warns when neither carries the `gh rr` note.
AGENT_FILES = ("CLAUDE.md", "AGENTS.md")


def check_files(gh: BotGitHub, repo: str, branch: str, mode: str, s: Settings) -> tuple[str, list[str], bool]:
    """Validate the Roadrunner pipeline files on ``branch``; returns (deploy_workflows, warnings, platform).
    ``platform``: the deploy goes through the apps platform (ci-dagger ``provisioning``), which needs
    app-manifest.yml and the org secrets; other deploys (robot-sim: EC2 over SSM) bring their own."""
    ci = gh.file(repo, ".woodpecker/ci.yaml", branch)
    deploy = gh.file(repo, ".woodpecker/deploy.yaml", branch)
    if ci is None and deploy is None:
        raise OnboardError(
            422,
            "no_pipeline_files",
            f"{repo}@{branch} has no .woodpecker/ci.yaml or deploy.yaml (see the app templates)",
        )
    warnings: list[str] = []
    workflows = ""
    platform = mode == "primary" and "provisioning" in (deploy or "")
    if mode == "primary":
        if deploy is None:
            raise OnboardError(422, "no_deploy_pipeline", f"{repo}@{branch} has no .woodpecker/deploy.yaml")
        if "ci_failsafe_deploy" in deploy:
            raise OnboardError(
                422,
                "failsafe_gated_deploy",
                "its .woodpecker/deploy.yaml only deploys when ci_failsafe_deploy=on (GitHub Actions-primary "
                "failsafe pattern); a Roadrunner-primary deploy.yaml deploys every push (see the app templates)",
            )
        m = _WORKFLOWS_RE.search(deploy)
        workflows = m.group(1).replace("|", ",") if m else ""
    if platform:
        _check_manifest(gh, repo, branch)
    elif ci is None:
        warnings.append("no .woodpecker/ci.yaml: Roadrunner will run nothing on pull requests")
    if not any("gh rr" in (gh.file(repo, f, branch) or "") for f in AGENT_FILES):
        warnings.append(
            f"neither CLAUDE.md nor AGENTS.md on {branch} mentions `gh rr`: add the `## CI/CD` agent note "
            "so agents check builds with gh rr, not gh run (docs/roadrunner.md#agent-note)"
        )
    return workflows, warnings, platform


def _check_manifest(gh: BotGitHub, repo: str, branch: str) -> None:
    """An apps-platform first deploy creates the container under the manifest name: it must be real."""
    manifest = gh.file(repo, "app-manifest.yml", branch)
    if manifest is None:
        raise OnboardError(422, "no_manifest", f"{repo}@{branch} has no app-manifest.yml")
    nm = _NAME_RE.search(manifest)
    if not nm:
        raise OnboardError(422, "manifest_name", "app-manifest.yml has no top-level name")
    if nm.group(1) in PLACEHOLDER_NAMES:
        raise OnboardError(
            422,
            "manifest_placeholder",
            f"app-manifest.yml still has the template name {nm.group(1)!r}; set the real app name on "
            f"{branch} first (the first deploy would create a container under that name)",
        )


def _hook(gh: BotGitHub, repo: str, s: Settings) -> dict | None:
    for h in gh.req("GET", f"/repos/{repo}/hooks", params={"per_page": 100}) or []:
        url = str((h.get("config") or {}).get("url") or "")
        if url.split("?", 1)[0] == f"https://{s.roadrunner_hook_host}/api/hook":
            return h
    return None


def onboard(
    settings: Settings,
    store: Store,
    gh: BotGitHub,
    wp: Woodpecker,
    *,
    repo: str,
    mode: str,
    deploy: bool,
    actor: str,
    now: datetime,
) -> dict:
    s = settings
    asked = repo = parse_repo(repo, s)
    if mode not in ("primary", "ci"):
        raise OnboardError(400, "bad_mode", "mode must be primary or ci")
    if mode == "primary":
        _refuse_watched(repo, s)
    rep = Report(repo=repo, mode=mode)
    bot = s.roadrunner_bot_login

    # ---- 1. the repo as the bot sees it, and its pipeline files
    meta = gh.req("GET", f"/repos/{repo}", ok404=True)
    if meta is None:
        raise _needs_grant(repo, s, f"{bot} cannot see {repo}.")
    repo = meta["full_name"]  # canonical case and, for a renamed/transferred repo, the new name
    if repo.split("/", 1)[0].lower() not in {o.lower() for o in onboard_orgs(s)}:
        raise OnboardError(400, "bad_repo", f"{asked} is now {repo}, outside {', '.join(onboard_orgs(s))}")
    if mode == "primary" and repo.lower() != asked.lower():
        _refuse_watched(repo, s)
    if meta.get("archived"):
        raise OnboardError(409, "archived", f"{repo} is archived")
    if meta.get("is_template") and mode == "primary":
        raise OnboardError(422, "template_repo", f"{repo} is a template repository: onboard it with mode ci")
    branch = meta.get("default_branch") or "main"
    forge_id = int(meta["id"])
    perms = meta.get("permissions") or {}
    is_admin = bool(perms.get("admin"))
    workflows, warns, platform = check_files(gh, repo, branch, mode, s)
    rep.warnings += warns
    rep.step(
        "pipeline_files", "ok", f".woodpecker on {branch}" + (f"; interlock workflows {workflows}" if workflows else "")
    )

    # ---- 2. Woodpecker activation as the bot
    me = wp.user()
    wrepo = wp.lookup(repo)
    was_active = bool(wrepo and wrepo.get("active"))
    if was_active:
        # The API does not expose the owning user; chown is idempotent (owner := the bot).
        wrepo = wp.chown(int(wrepo["id"]))
        rep.step("woodpecker", "skipped", f"already active (repo {wrepo['id']}); owner {me.get('login')}")
    else:
        if not is_admin:
            raise _needs_grant(repo, s, f"{bot} is not an admin of {repo}, so Woodpecker cannot create its webhook.")
        try:
            wrepo = wp.activate(forge_id)
        except WoodpeckerError as e:
            raise OnboardError(502, "woodpecker_activation_failed", str(e)) from e
        rep.step("woodpecker", "done", f"activated as {me.get('login')} (repo {wrepo['id']}); webhook created")
    wp_id = int(wrepo["id"])
    # On an already-active repo the timeout is only a floor: one that needs longer pipelines keeps its own value
    # (a repo whose slow pipelines take up to 2 h raised it on purpose and a re-onboard must not undo that).
    patch = {
        k: v
        for k, v in WANTED_SETTINGS.items()
        if (int(wrepo.get(k) or 0) < v if k == "timeout" and was_active else wrepo.get(k) != v)
    }
    if patch:
        wp.patch_repo(wp_id, patch)
        rep.step("woodpecker_settings", "done", ", ".join(f"{k}={v}" for k, v in patch.items()))

    # ---- 3. webhook (listing hooks needs admin; without it the activation-time check stands)
    # A renamed repo's row is still under its old name: found by GitHub's repository id.
    moved = [r for r in store.roadrunner_by_forge(forge_id) if r["repo"].lower() != repo.lower()]
    known = store.roadrunner_repo(repo) or (moved[0] if moved else None)
    hook_id = None
    if is_admin:
        h = _hook(gh, repo, s)
        if h is None:
            raise OnboardError(
                502, "webhook_missing", f"no {s.roadrunner_hook_host} webhook on {repo} after activation"
            )
        events = set(h.get("events") or [])
        missing = {"push", "pull_request"} - events
        if not h.get("active") or missing:
            raise OnboardError(
                502, "webhook_bad", f"webhook {h['id']} active={h.get('active')} missing events {sorted(missing)}"
            )
        hook_id = int(h["id"])
        last = (h.get("last_response") or {}).get("code")
        rep.step(
            "webhook", "ok", f"hook {hook_id} → {s.roadrunner_hook_host} (push, pull_request; last response {last})"
        )
    elif known and known.get("hook_id"):
        rep.step("webhook", "skipped", f"hook {known['hook_id']} verified at onboarding ({bot} no longer has admin)")
    else:
        rep.warnings.append(f"webhook not verified ({bot} has no admin); the wp-reconciler covers lost deliveries")
        rep.step("webhook", "unverified", "")

    # ---- 4. team push, then drop the bot's own admin
    owner, name = repo.split("/", 1)
    org, team = owner, s.roadrunner_team_slug
    if is_admin:
        gh.req("PUT", f"/orgs/{org}/teams/{team}/repos/{owner}/{name}", json={"permission": "push"})
        rep.step("team", "done", f"team {team}: push")
        gh.req("DELETE", f"/repos/{repo}/collaborators/{bot}", ok404=True)
        after = (gh.req("GET", f"/repos/{repo}") or {}).get("permissions") or {}
        if after.get("admin") or not after.get("push"):
            rep.warnings.append(f"{bot} permissions after cleanup: {after} (expected push, not admin)")
        rep.step("bot_admin_removed", "done", f"{bot} keeps push through team {team}")
    else:
        tr = gh.req(
            "GET",
            f"/orgs/{org}/teams/{team}/repos/{owner}/{name}",
            ok404=True,
            headers={"Accept": "application/vnd.github.v3.repository+json"},
        )
        if not tr or not (tr.get("permissions") or {}).get("push"):
            raise _needs_grant(repo, s, f"team {team} has no push on {repo}.")
        rep.step("team", "skipped", f"team {team} already has push")

    # ---- 5. org secrets an apps-platform primary repo's deploy.yaml reads
    if platform:
        names = wp.org_secret_names(org)
        want = [x.strip() for x in s.roadrunner_org_secrets.split(",") if x.strip()]
        if names is None:
            rep.warnings.append("could not read the Woodpecker org secrets")
        elif missing := [x for x in want if x not in names]:
            rep.warnings.append(f"Woodpecker org {org} lacks secrets {missing}: deploys will fail until they exist")
        else:
            rep.step("org_secrets", "ok", ", ".join(want))

    # ---- 6. inventory (a renamed repo's row moves to the new name first: one row per repo)
    for old in moved:
        outcome = store.roadrunner_rename(old["repo"], repo, actor, now)
        if outcome:
            extra = " (a row under the new name existed: the old one was dropped)" if outcome == "merged" else ""
            rep.step("inventory_renamed", "done", f"{old['repo']} → {repo}{extra}")
            if old["repo"] in PRIMARY_REPOS and mode == "primary":
                rep.warnings.append(
                    f"{old['repo']} was enrolled for the primary fallback (PRIMARY_REPOS): that list names the "
                    f"old name, so {repo} has no automatic fallback until it is updated"
                )
    row = store.roadrunner_upsert(
        {
            "repo": repo,
            "mode": mode,
            "branch": branch,
            "wp_repo_id": wp_id,
            "forge_id": forge_id,
            "hook_id": hook_id,
            "deploy_workflows": workflows,
        },
        actor,
        now,
    )
    store.event(
        "roadrunner_onboarded",
        f"{repo} on Roadrunner ({mode}) by {actor}",
        actor=actor,
        repo=repo,
        at=now,
        data={"mode": mode, "wp_repo_id": wp_id, "warnings": rep.warnings},
    )
    rep.step("inventory", "done", f"registered ({mode})" + ("" if known else ", new"))
    old_names = [o["repo"] for o in moved]
    if mode == "primary":
        for name in [repo, *old_names]:
            _retire_lane(store, name, actor, now, rep)
    elif any(r.get("mode") == "primary" for r in [known, *moved] if r):
        _retire_primary(s, store, [repo, *old_names, asked], actor, now, rep)

    # ---- 7. first pipeline (= the first deploy of a new app)
    pipeline = None
    if mode == "primary" and deploy:
        head = gh.req("GET", f"/repos/{repo}/commits/{branch}")["sha"]
        existing = next((p for p in wp.pipelines(wp_id, per_page=20) if p.get("commit") == head), None)
        if existing:
            number = int(existing["number"])
            rep.step("pipeline", "skipped", f"#{number} already exists for {head[:7]} ({existing.get('status')})")
        else:
            number = wp.create_pipeline(wp_id, branch, {"CI_ROADRUNNER_TRIGGER": "onboarding"})
            if number is None:
                rep.warnings.append("Woodpecker filtered the pipeline (no workflow matched the manual event)")
            else:
                rep.step("pipeline", "done", f"#{number} on {branch} ({head[:7]})")
        if number is not None:
            pipeline = pipeline_links(s, wp_id, number) | {"sha": head}

    return {
        "repo": repo,
        "mode": mode,
        "branch": branch,
        "woodpecker_repo_id": wp_id,
        "forge_id": forge_id,
        "hook_id": hook_id or row.get("hook_id"),
        "deploy_workflows": workflows,
        "pipeline": pipeline,
        "steps": rep.steps,
        "warnings": rep.warnings,
    }


# Bounds on one watcher tick's auto-onboarding (it runs once a minute): candidates read from GitHub
# (prechecks are ~10 GETs as the bot, whose budget is 5000/h), and onboards that go all the way.
AUTO_SCAN = 4
AUTO_LIMIT = 2
# /user/repos pages read per tick: a granted repo keeps its grant only while it waits (onboarding drops it).
GRANT_PAGES = 10
# Refusals meaning "not set up yet" rather than "something is wrong": the apps platform grants the bot admin
# on every new app repo at creation, before its owner has named the app, so every fresh app waits here first.
WAITING_CODES = frozenset({"manifest_placeholder"})
AUTO_EVENT_KINDS = ("roadrunner_auto_waiting", "roadrunner_auto_failed", "roadrunner_auto_skipped")
# Quiet: an hourly note per waiting repo; the Failsafe page's event log and timeline leave it out.
QUIET_EVENT_KINDS = ("roadrunner_auto_waiting",)


def pending_grants(gh: BotGitHub, s: Settings) -> list[str]:
    """Repos of the org where a repo admin made the bot a direct admin collaborator:
    the request to put that repo on Roadrunner (onboarding removes the grant again)."""
    out = []
    for page in range(1, GRANT_PAGES + 1):
        params = {"affiliation": "collaborator", "per_page": 100, "sort": "updated", "page": page}
        rows = gh.req("GET", "/user/repos", params=params) or []
        for r in rows:
            owner = ((r.get("owner") or {}).get("login") or "").lower()
            admin = (r.get("permissions") or {}).get("admin")
            if owner == s.roadrunner_org.lower() and admin and not r.get("archived"):
                out.append(r["full_name"])
        if len(rows) < 100:
            break
    return out


def auto_mode(gh: BotGitHub, repo: str) -> str | None:
    """primary for an app repo with a Roadrunner-primary deploy.yaml, ci for a template
    repo or a repo with only ci.yaml; None when there is nothing to put on Roadrunner (or its
    deploy.yaml is the GitHub Actions-primary failsafe kind, which is never switched here)."""
    meta = gh.req("GET", f"/repos/{repo}")
    branch = meta.get("default_branch") or "main"
    deploy = gh.file(repo, ".woodpecker/deploy.yaml", branch)
    ci = gh.file(repo, ".woodpecker/ci.yaml", branch)
    if meta.get("is_template"):
        return "ci" if (ci or deploy) else None
    if deploy is not None:
        return None if "ci_failsafe_deploy" in deploy else "primary"
    return "ci" if ci is not None else None


def _auto_order(store: Store, pending: list[str], now: datetime, scan: int) -> list[str]:
    """Repos with no recent auto-onboarding event (new grants) first, in GitHub's order; then the ones
    already waiting or refused, round-robin by tick, so they share what is left of the scan budget and a
    repo that became ready is reached within ceil(n / scan) ticks however many others keep waiting."""
    seen = store.event_repos(AUTO_EVENT_KINDS, now - timedelta(hours=2))
    fresh = [r for r in pending if r.lower() not in seen]
    rest = sorted((r for r in pending if r.lower() in seen), key=str.lower)
    if not rest:
        return fresh
    k = (int(now.timestamp()) // 60 * scan) % len(rest)
    return fresh + rest[k:] + rest[:k]


def _auto_log(store: Store, kind: str, repo: str, msg: str, now: datetime, data: dict | None = None) -> None:
    if not store.recent_event(kind, msg, timedelta(hours=1), now):
        store.event(kind, msg, repo=repo, at=now, data=data)


def auto_onboard(
    settings: Settings,
    store: Store,
    gh: BotGitHub,
    wp: Woodpecker,
    now: datetime,
    limit: int = AUTO_LIMIT,
    scan: int = AUTO_SCAN,
    errors: list[str] | None = None,
) -> list[dict]:
    """Onboard the repos whose admin granted the bot admin (watcher tick, once a minute).

    This is the agent path: ``gh api -X PUT repos/<repo>/collaborators/rr-woodpecker-bot
    -f permission=admin`` is the whole request, no console credential needed. A tick tries at most
    ``scan`` repos and onboards at most ``limit``; a repo that cannot go yet never holds a slot
    for long (``_auto_order``). Refusals are logged at most once an hour per repo and retried:
    ``roadrunner_auto_waiting`` for an app that is not set up yet (template name in its
    manifest), ``roadrunner_auto_failed`` for everything else."""
    done: list[dict] = []
    tried = 0
    for repo in _auto_order(store, pending_grants(gh, settings), now, scan):
        if tried >= scan or len(done) >= limit:
            break
        tried += 1
        try:
            mode = auto_mode(gh, repo)
            if mode is None:
                msg = (
                    f"{repo}: bot is admin, but nothing to onboard "
                    "(no .woodpecker files, or a failsafe-gated deploy.yaml)"
                )
                _auto_log(store, "roadrunner_auto_skipped", repo, msg, now)
                continue
            known = store.roadrunner_repo(repo)
            if known is not None:
                mode = known["mode"]  # a re-grant on a registered repo re-verifies; it never deploys
            out = onboard(
                settings,
                store,
                gh,
                wp,
                repo=repo,
                mode=mode,
                deploy=known is None,
                actor="auto:admin-grant" if known is None else known["created_by"],
                now=now,
            )
            done.append(out)
        except OnboardError as e:
            if e.code in WAITING_CODES:
                msg = f"{repo}: waiting for setup: {e.message}"
                _auto_log(store, "roadrunner_auto_waiting", repo, msg, now, e.body())
            else:
                _auto_log(store, "roadrunner_auto_failed", repo, f"{repo}: {e.code}: {e.message}", now, e.body())
        except (BotGitHubError, WoodpeckerError) as e:
            # One repo's GitHub/Woodpecker error must not stop the others (nor hold its slot every tick).
            _auto_log(store, "roadrunner_auto_failed", repo, f"{repo}: error: {e}", now, {"error": "upstream"})
            if errors is not None:
                errors.append(f"roadrunner auto-onboard {repo}: {e}")
    return done


def pipeline_links(s: Settings, wp_repo_id: int, number: int) -> dict:
    return {
        "number": number,
        "cicd_url": f"{s.public_url}/pipelines/{wp_repo_id}/{number}",
        "woodpecker_url": f"{s.woodpecker_public_url or s.woodpecker_url}/repos/{wp_repo_id}/pipeline/{number}",
    }


def offboard(
    settings: Settings,
    store: Store,
    wp: Woodpecker,
    *,
    repo: str,
    actor: str,
    now: datetime,
    gh: BotGitHub | None = None,
    admin: bool = False,
) -> dict:
    """Deactivate in Woodpecker (keeps its history) and drop the inventory row.

    Removing the webhook needs the bot as a repo admin again (the same one-line grant as
    onboarding). With ``gh``, that grant is removed at the end, otherwise the watcher's
    auto-onboarding would see it on the next tick and put the repo straight back."""
    repo = parse_repo(repo, settings)
    row = store.roadrunner_repo(repo)
    if row is None:
        raise OnboardError(404, "not_registered", f"{repo} is not a Roadrunner repo")
    if not admin and actor.lower() != str(row["created_by"]).lower() and actor.lower() not in settings.admin_emails:
        raise OnboardError(403, "forbidden", f"only {row['created_by']} or a Roadrunner admin can offboard {repo}")
    steps = []
    wrepo = wp.lookup(row["repo"])
    if wrepo and wrepo.get("active"):
        try:
            wp.deactivate(int(wrepo["id"]))
            steps.append({"name": "woodpecker", "status": "done", "detail": f"repo {wrepo['id']} deactivated"})
        except WoodpeckerError as e:
            raise OnboardError(
                502,
                "woodpecker_deactivation_failed",
                f"{e} (removing the webhook needs GitHub admin for {settings.roadrunner_bot_login}; "
                "grant it, or delete/archive the GitHub repo first)",
                command=admin_grant_command(row["repo"], settings.roadrunner_bot_login),
            ) from e
    else:
        steps.append({"name": "woodpecker", "status": "skipped", "detail": "not active"})
    if gh is not None:
        bot = settings.roadrunner_bot_login
        gh.req("DELETE", f"/repos/{row['repo']}/collaborators/{bot}", ok404=True)
        steps.append({"name": "bot_admin_removed", "status": "done", "detail": f"{bot} direct grant removed"})
    store.roadrunner_delete(row["repo"])
    store.event(
        "roadrunner_offboarded", f"{row['repo']} off Roadrunner by {actor}", actor=actor, repo=row["repo"], at=now
    )
    steps.append({"name": "inventory", "status": "done", "detail": "removed"})
    return {"repo": row["repo"], "steps": steps}

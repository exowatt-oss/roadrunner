"""Pure decision logic for the outage watcher, no I/O, no clock.

Everything here is shared by the live tick and the backtest, so a rule change is
validated against 90 days of real GitHub incident history before it ships.

Vocabulary
----------
* **signal**, one boolean observation per sample (``bad`` / ``ok`` / ``None`` =
  unknown because the source could not be read). Unknown never counts as bad:
  our own network blips must not hand deploys to Woodpecker.
* **sample**, one tick's signals. A sample is *bad* if any signal is bad.
* **auto state**, hysteresis over samples: trip after ``trip_samples``
  consecutive bad samples; clear after ``clear_after`` of uninterrupted healthy
  samples.
* **mode**, manual override: ``auto`` follows the auto state, ``force_on`` /
  ``force_off`` pin the failsafe regardless of signals; ``force_on_outage`` is
  ``force_on`` plus the watcher disabling the GitHub Actions deploy workflows (a
  drill that simulates the outage; re-enabled when the lane turns off). Every
  override expires after ``WATCH_OVERRIDE_MAX_HOURS``.
* **effective**, what the actuator enforces: failsafe deploy on/off.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import lru_cache

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WatchConfig:
    # Hysteresis. At the 60 s tick cadence: 3 bad samples ≈ 3 min to trip,
    # 15 min of uninterrupted healthy samples to clear.
    trip_samples: int = 3
    clear_after: timedelta = timedelta(minutes=15)
    # A gap longer than this between samples (watcher down, CT restarting)
    # restarts both counters, stale streaks never trip or clear anything. Must stay
    # above the full-read tick time while the lane is on (6-7 min for 170 repos on
    # 2026-10-08): at 5 min every on-tick reset the counters, so an auto trip could
    # never clear (and the deploy-workflow restore would never run).
    max_sample_gap: timedelta = timedelta(minutes=15)
    # Probes.
    missing_run_after: timedelta = timedelta(minutes=10)  # N
    stuck_queued_after: timedelta = timedelta(minutes=15)  # M
    # A run queued longer than this is a GitHub zombie (e.g. a PR check queued
    # since March with no jobs), not an outage: the stuck-queue probe ignores it.
    stuck_queued_max_age: timedelta = timedelta(hours=24)
    # Actuation.
    retrigger_after: timedelta = timedelta(minutes=20)
    guard_grace: timedelta = timedelta(minutes=60)
    # A Woodpecker workflow an agent accepted (state running) whose steps have
    # not started this long after it started is lost; hand HEAD over again.
    deploy_stall_after: timedelta = timedelta(minutes=5)
    # At most this many Woodpecker pipelines per commit (first hand-off + re-triggers).
    max_pipelines_per_sha: int = 4


# statuspage component states that count as "Actions is impaired".
BAD_COMPONENT_STATES = frozenset({"degraded_performance", "partial_outage", "major_outage"})
# statuspage incident states before GitHub reports a fix ("monitoring").
OPEN_INCIDENT_STATES = frozenset({"investigating", "identified"})
ACTIONS_COMPONENT = "Actions"
_ACTIONS_NAME = re.compile(r"\bActions\b")
SKIP_CI_MARKERS = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]")
# GitHub run statuses that can still start or finish a deploy.
ACTIVE_RUN_STATES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
# Events that start a deploy run on their own (push, workflow_run, or commit status);
# the guard may cancel their first attempt, never a manual dispatch.
AUTO_DEPLOY_EVENTS = frozenset({"push", "workflow_run", "status"})
# Committer identities of commits a workflow pushed with GITHUB_TOKEN (``actions-user`` is
# what ``git config user.email actions@github.com`` resolves to). Such a push never starts
# another workflow run, so no deploy run is expected for it (Sizing-Tool's
# optics-freshness bot: 3 such HEADs, none with a deploy run; no other watched repo has any).
ACTIONS_BOT_LOGINS = frozenset({"actions-user", "github-actions[bot]"})
ACTIONS_BOT_EMAILS = frozenset({"actions@github.com", "41898282+github-actions[bot]@users.noreply.github.com"})


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Incident:
    id: str
    name: str
    status: str  # investigating | identified | monitoring | resolved | postmortem
    components: tuple[str, ...] = ()
    impact: str = "none"
    created_at: datetime | None = None
    shortlink: str | None = None


@dataclass(frozen=True)
class StatusView:
    """What githubstatus.com says at one instant (live summary or replayed history)."""

    actions_component: str | None  # None = could not read
    incidents: tuple[Incident, ...] = ()  # unresolved incidents only
    ok: bool = True  # False = fetch failed


@dataclass(frozen=True)
class Run:
    id: int
    head_sha: str
    status: str  # queued | in_progress | completed | waiting | pending | requested
    conclusion: str | None
    created_at: datetime
    event: str = "push"
    run_attempt: int = 1
    workflow_path: str = ""
    html_url: str = ""
    updated_at: datetime | None = None  # ≈ completion time once status is completed
    head_branch: str = ""
    # Status wrappers are not deploy evidence without actual jobs or live-SHA proof.
    deployment: str = ""  # active | deployed | already_live | failed | unknown


@dataclass(frozen=True)
class Head:
    """main's HEAD as the watcher sees it."""

    repo: str
    sha: str
    first_seen_at: datetime  # when the watcher first saw this sha as HEAD (≈ push time)
    message: str = ""
    files: tuple[str, ...] | None = None  # None = unknown (assume a deploy is expected)
    # Committed by GitHub Actions' own identity (ACTIONS_BOT_*): pushed with GITHUB_TOKEN,
    # which never triggers workflows.
    actions_bot: bool = False


DEFAULT_PATHS_IGNORE: tuple[str, ...] = ("**.md",)


@dataclass(frozen=True)
class RepoConfig:
    """An enabled repo: its GitHub Actions deploy workflow(s) + its Woodpecker twin.

    A repo may deploy through several workflows (e.g. ``deploy-app.yml`` and a
    legacy one); a run of ANY of them counts as "GitHub Actions deployed".

    ``paths_ignore`` mirrors the deploy workflow's ``on.push.paths-ignore`` (a push
    touching only these paths gets no deploy run); ``paths`` mirrors an
    ``on.push.paths`` allow-list instead (a push gets a deploy run only when it touches
    at least one of them; GitHub forbids both on one event, so ``paths`` set means
    ``paths_ignore`` is empty). ``after`` names the workflow(s) a
    ``workflow_run``-triggered deploy waits for: the deploy run is due only once
    one of them succeeded for the commit. ``status:<context>`` entries instead
    require the latest exact-SHA commit statuses to succeed; failed statuses owe
    no deployment. Status callers need actual jobs or reviewed already-live proof.
    """

    repo: str  # Owner/name
    deploy_workflows: tuple[str, ...] = ("ecr-image.yml",)
    deploy_branch: str = "main"
    paths_ignore: tuple[str, ...] = DEFAULT_PATHS_IGNORE
    woodpecker_repo_id: int | None = None
    after: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    @property
    def status_contexts(self) -> tuple[str, ...]:
        return tuple(w.removeprefix("status:") for w in self.after if w.startswith("status:"))

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def deploy_workflow(self) -> str:
        """Display form: ``a.yml`` or ``a.yml | b.yml``."""
        return " | ".join(self.deploy_workflows)


def _workflow_files(item: str, value: str) -> tuple[str, ...]:
    out = tuple(w.strip() for w in value.split("|") if w.strip())
    for w in out:
        if "/" in w or not (w.endswith(".yml") or w.endswith(".yaml")):
            raise ValueError(f"WATCH_REPOS entry {item!r}: {w!r} is not a workflow file name (.yml/.yaml)")
    return out


def parse_watch_repos(value: str, errors: list[str] | None = None) -> list[RepoConfig]:
    """``WATCH_REPOS``: ``Owner/name=wf.yml[|wf2.yml][;option=…],Owner2/name2=wf.yml,…``.

    Options (``;``-separated, after the workflows):

    * ``ignore=glob|glob…``, the deploy workflow's ``paths-ignore``, verbatim
      (replaces the ``**.md`` default; ``ignore=`` = no path filter);
    * ``paths=glob|glob…``, the deploy workflow's ``paths`` allow-list, verbatim
      (``!glob`` negates, last match wins; no ``**.md`` default; not with ``ignore=``,
      which GitHub forbids on the same event);
    * ``after=tests.yml[|…]``, the deploy workflow runs on ``workflow_run`` after
      these workflows complete (historical OR semantics).
    * ``after=status:<context>[|status:<context>…]``, all latest exact-SHA commit
      statuses must succeed. Cannot mix workflows and statuses.

    A repo without ``=…`` keeps the historical default (``ecr-image.yml``).
    A malformed or duplicate entry raises ``ValueError``, unless ``errors`` is
    given: then it is reported there and skipped, so one typo never takes the
    other repos (or the app) down.
    """
    out: list[RepoConfig] = []
    seen: set[str] = set()
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            repo, _, rest = item.partition("=")
            repo = repo.strip()
            owner, slash, name = repo.partition("/")
            if not slash or not owner or not name or "/" in name or " " in repo:
                raise ValueError(f"WATCH_REPOS entry {item!r}: repo must be Owner/name")
            if repo.lower() in seen:
                raise ValueError(f"WATCH_REPOS lists {repo} twice")
            wfs, *opts = rest.split(";")
            workflows = _workflow_files(item, wfs) or ("ecr-image.yml",)
            paths_ignore, after, paths = DEFAULT_PATHS_IGNORE, (), ()
            given: set[str] = set()
            for opt in opts:
                key, eq, val = (x.strip() for x in opt.partition("="))
                if not eq or key not in ("ignore", "paths", "after") or key in given:
                    raise ValueError(
                        f"WATCH_REPOS entry {item!r}: bad option {opt!r} (ignore=…|…, paths=…|…, after=….yml)"
                    )
                given.add(key)
                if key in ("ignore", "paths"):
                    globs = tuple(g.strip() for g in val.split("|") if g.strip())
                    if any(" " in g for g in globs):
                        raise ValueError(f"WATCH_REPOS entry {item!r}: {key} globs cannot contain spaces")
                    if key == "ignore":
                        paths_ignore = globs
                    else:
                        if not globs or all(g.startswith("!") for g in globs):
                            raise ValueError(f"WATCH_REPOS entry {item!r}: paths= needs at least one include glob")
                        paths, paths_ignore = globs, ()
                else:
                    if val.startswith("status:"):
                        after = tuple(w.strip() for w in val.split("|"))
                        if any(not re.fullmatch(r"status:[^\s|,;:]+", w) for w in after):
                            raise ValueError(f"WATCH_REPOS entry {item!r}: after= needs status:<context> entries")
                    else:
                        after = _workflow_files(item, val)
                    if not after:
                        raise ValueError(f"WATCH_REPOS entry {item!r}: after= needs a workflow file or status context")
            if {"ignore", "paths"} <= given:
                raise ValueError(f"WATCH_REPOS entry {item!r}: ignore= and paths= cannot be combined (as in GitHub)")
        except ValueError as e:
            if errors is None:
                raise
            errors.append(str(e))
            continue
        seen.add(repo.lower())
        out.append(
            RepoConfig(repo=repo, deploy_workflows=workflows, paths_ignore=paths_ignore, after=after, paths=paths)
        )
    return out


# --------------------------------------------------------------------------
# Signals
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Signal:
    key: str
    bad: bool | None  # None = unknown
    detail: str = ""

    @property
    def state(self) -> str:
        return "unknown" if self.bad is None else ("bad" if self.bad else "ok")


def actions_incident(inc: Incident) -> bool:
    return ACTIONS_COMPONENT in inc.components or bool(_ACTIONS_NAME.search(inc.name))


def signal_component(view: StatusView) -> Signal:
    if not view.ok or view.actions_component is None:
        return Signal("gh_component", None, "githubstatus.com unreachable")
    s = view.actions_component
    return Signal("gh_component", s in BAD_COMPONENT_STATES, f"Actions component: {s}")


def signal_incident(view: StatusView) -> Signal:
    """An open incident *named* for Actions, before GitHub reports a fix.

    GitHub sometimes opens "Incident with Actions" before (or without) marking
    the component; the component signal covers incidents that only *list* Actions.
    Only the name counts here, so a long "monitoring" tail on a multi-service
    incident never holds the failsafe on after Actions itself recovered.
    """
    if not view.ok:
        return Signal("gh_incident", None, "githubstatus.com unreachable")
    hits = [i for i in view.incidents if i.status in OPEN_INCIDENT_STATES and _ACTIONS_NAME.search(i.name)]
    if hits:
        return Signal("gh_incident", True, "; ".join(f"{i.name} ({i.status})" for i in hits))
    open_n = sum(1 for i in view.incidents if i.status != "resolved")
    return Signal("gh_incident", False, f"{open_n} open incident(s), none named for Actions" if open_n else "none open")


def deploy_expected(head: Head, paths_ignore: Sequence[str], paths: Sequence[str] = ()) -> bool:
    """Would GitHub Actions' deploy workflow run for this commit at all?

    ``paths`` (an ``on.push.paths`` allow-list) wins over ``paths_ignore``: the run
    starts when at least one changed file passes it. With only ``paths_ignore`` it
    starts unless every changed file is ignored. Unknown or empty file lists count as
    "deploy expected" (fail toward watching)."""
    msg = head.message.lower()
    if any(m in msg for m in SKIP_CI_MARKERS):
        return False
    if head.actions_bot:
        return False
    if head.files is None:
        return True
    if not head.files:
        return True
    if paths:
        return any(_filter_hit(f, paths) for f in head.files)
    return not all(_filter_hit(f, paths_ignore) for f in head.files)


# Woodpecker's own skip markers (case-insensitive): such a push gets no pipeline at all.
WOODPECKER_SKIP_MARKERS = ("[skip ci]", "[ci skip]")
PRIMARY_DEPLOYED = frozenset({"deployed", "deployed_gha", "skipped"})
PRIMARY_ALERTS = {
    "missing": "roadrunner_missing_deploy",
    "failed": "roadrunner_deploy_failed",
    "stuck": "roadrunner_deploy_stuck",
}


def primary_verdict(
    head: Head,
    failsafe_state: str,
    gha_deployed: bool,
    now: datetime,
    missing_after: timedelta,
    stuck_after: timedelta,
) -> tuple[str, str]:
    """A Roadrunner-primary repo's main HEAD → (verdict, detail).

    Roadrunner owns the deploy (its interlock writes ci/failsafe-deploy); GitHub Actions
    only runs the manual emergency deploy. Verdicts: ``deployed`` / ``deployed_gha`` /
    ``skipped`` (final), ``deploying`` / ``waiting`` (not yet), ``failed`` / ``stuck`` /
    ``missing`` (alerts, never a hand-off to GitHub Actions)."""
    age = now - head.first_seen_at
    short = head.sha[:7]
    if failsafe_state == "success":
        return "deployed", f"{short} deployed by Roadrunner"
    if gha_deployed:
        return "deployed_gha", f"{short} deployed by the GitHub Actions emergency deploy"
    if failsafe_state in ("failure", "error"):
        return "failed", f"Roadrunner deploy of {short} failed"
    if failsafe_state == "pending":
        if age >= stuck_after:
            return "stuck", f"Roadrunner deploy of {short} pending for {_mins(age)}"
        return "deploying", f"Roadrunner deploying {short}"
    if any(m in head.message.lower() for m in WOODPECKER_SKIP_MARKERS):
        return "skipped", f"{short} is marked [skip ci]"
    if age < missing_after:
        return "waiting", f"{short} pushed {_mins(age)} ago; no Roadrunner deploy yet"
    return "missing", f"no Roadrunner deploy for {short} after {_mins(age)}"


def _filter_hit(path: str, patterns: Sequence[str]) -> bool:
    """Does ``path`` match a GitHub ``paths``/``paths-ignore`` list? Patterns apply in
    order and the last one that matches decides; ``!glob`` un-matches."""
    hit = False
    for p in patterns:
        if p.startswith("!"):
            if hit and _glob(path, p[1:]):
                hit = False
        elif not hit and _glob(path, p):
            hit = True
    return hit


@lru_cache(maxsize=256)
def _glob_re(pattern: str) -> re.Pattern[str]:
    """GitHub Actions filter-pattern semantics: ``*`` = any run of characters except
    ``/``, ``**`` = any run including ``/`` (``**/`` also matches zero directories, so
    ``**/*.md`` matches a top-level ``README.md``), ``?`` = one character; a pattern
    ending in ``/`` (or ``/**``) matches everything below it."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    body = "".join(out)
    if pattern.endswith("/"):
        body += ".*"
    return re.compile(body + r"\Z")


def _glob(path: str, pattern: str) -> bool:
    return bool(_glob_re(pattern).match(path))


def deploy_run_exists(rc: RepoConfig, run: Run) -> bool:
    """Keep legacy run-existence semantics; status callers require job/live evidence."""
    return not rc.status_contexts or run.deployment in {"active", "deployed", "already_live", "failed"}


def _due(rc: RepoConfig, head: Head, trigger_runs: Mapping[str, Sequence[Run]]) -> tuple[datetime, str] | str | None:
    """Since when GitHub owes a run for HEAD, and which workflow; a note while the
    deploy waits for a running trigger workflow; None = no deploy run is owed.

    Push-triggered deploy: the deploy run, since the push. ``after`` (workflow_run)
    deploy: first a run of the trigger workflow, since the push; once one of them
    succeeded for HEAD, the deploy run, since it completed. A failed or cancelled
    trigger run starts no deploy.
    """
    if not rc.after:
        return head.first_seen_at, rc.deploy_workflow
    trig = [r for r in trigger_runs.get(rc.repo, ()) if r.head_sha == head.sha]
    if rc.status_contexts:
        # trigger_runs contains the latest status per exact context on this SHA.
        latest = {r.workflow_path: r for r in trig}
        if any(r.conclusion in {"failure", "error"} for r in latest.values()):
            return None  # CI failure is not an Actions outage; no deployment owed.
        absent = [w for w in rc.after if w not in latest]
        if absent:
            return head.first_seen_at, " | ".join(absent)
        if any(r.status != "completed" or r.updated_at is None for r in latest.values()):
            return f"{rc.deploy_workflow} waits for its {' | '.join(rc.after)} status"
        return max(r.updated_at for r in latest.values()), rc.deploy_workflow
    if not trig:
        return head.first_seen_at, " | ".join(rc.after)
    if any(r.status in ACTIVE_RUN_STATES for r in trig):
        return f"{rc.deploy_workflow} waits for its {' | '.join(rc.after)} run"
    ok = [r.updated_at or r.created_at for r in trig if r.conclusion == "success"]
    return (max(ok), rc.deploy_workflow) if ok else None


def probe_missing_run(
    heads: Iterable[tuple[RepoConfig, Head]],
    deploy_runs: dict[str, Sequence[Run]],
    now: datetime,
    cfg: WatchConfig,
    failsafe_deployed: frozenset[str] = frozenset(),
    trigger_runs: Mapping[str, Sequence[Run]] | None = None,
    run_heads: frozenset[str] = frozenset(),
) -> Signal:
    """main HEAD pushed > N min ago and the deploy workflow has no run for it.

    A HEAD the failsafe lane already deployed (``ci/failsafe-deploy`` success)
    is handled: GitHub never back-fills runs for pushes it missed, so without
    this the probe would stay bad, and the failsafe on, until the next push.

    ``trigger_runs`` = runs of each ``after`` repo's trigger workflow(s) for HEAD
    (fetched only when HEAD has no deploy run yet); an ``after`` repo missing from
    it is unknown and skipped.

    ``run_heads`` = HEADs already known to have a deploy run (the tick read their
    runs on an earlier tick and skips that read now); a HEAD in ``failsafe_deployed``
    without an entry in ``deploy_runs`` is likewise known handled.
    """
    missing: list[str] = []
    waiting: list[str] = []
    checked = 0
    handled = 0
    health_unknown = False
    trigger_runs = trigger_runs or {}
    for rc, head in heads:
        runs = deploy_runs.get(rc.repo)
        if head.sha in run_heads and not rc.status_contexts:
            checked += 1
            continue
        if runs is None:
            if head.sha in failsafe_deployed:
                checked += 1
                handled += 1
            continue
        if any(r.head_sha == head.sha and deploy_run_exists(rc, r) for r in runs):
            checked += 1
            continue
        if rc.after and rc.repo not in trigger_runs and deploy_expected(head, rc.paths_ignore, rc.paths):
            continue  # trigger runs unreadable: unknown
        checked += 1
        if not deploy_expected(head, rc.paths_ignore, rc.paths):
            continue
        if head.sha in failsafe_deployed:
            handled += 1
            continue
        due = _due(rc, head, trigger_runs)
        if due is None:
            continue
        if isinstance(due, str):
            waiting.append(f"{rc.repo}@{head.sha[:7]} {due}")
            continue
        if rc.status_contexts and any(r.head_sha == head.sha and r.deployment == "unknown" for r in runs):
            health_unknown = True
            checked -= 1  # only an unreadable live-SHA skip could settle this HEAD
            continue
        since, wf = due
        age = now - since
        if age >= cfg.missing_run_after:
            missing.append(f"{rc.repo}@{head.sha[:7]} no {wf} run after {_mins(age)}")
        else:
            waiting.append(
                f"{rc.repo}@{head.sha[:7]} no {wf} run yet ({_mins(age)}; bad at {_mins(cfg.missing_run_after)})"
            )
    if not checked:
        detail = "status deploy live-SHA health unreadable" if health_unknown else "GitHub API unreachable"
        return Signal("probe_missing_run", None, detail)
    if missing:
        return Signal("probe_missing_run", True, "; ".join(missing))
    if waiting:
        return Signal("probe_missing_run", False, "; ".join(waiting))
    if handled:
        return Signal(
            "probe_missing_run", False, "main HEAD has no GitHub deploy run but the failsafe lane deployed it"
        )
    return Signal("probe_missing_run", False, "every main HEAD has its deploy run")


def probe_stuck_queued(queued: dict[str, Sequence[Run]], now: datetime, cfg: WatchConfig) -> Signal:
    """Any run in an enabled repo still ``queued`` after M min (concurrency
    ``pending``/``waiting`` runs are excluded: they wait on us, not on GitHub)."""
    if not queued:
        return Signal("probe_stuck_queued", None, "GitHub API unreachable")
    stuck: list[str] = []
    n = zombies = 0
    for repo, runs in queued.items():
        for r in runs:
            if r.status != "queued":
                continue
            age = now - r.created_at
            if age >= cfg.stuck_queued_max_age:
                zombies += 1  # GitHub never cleaned it up; says nothing about today
                continue
            n += 1
            if age >= cfg.stuck_queued_after:
                stuck.append(f"{repo} run {r.id} queued {_mins(age)}")
    if stuck:
        return Signal("probe_stuck_queued", True, "; ".join(stuck[:5]))
    detail = f"{n} queued, none past {_mins(cfg.stuck_queued_after)}" if n else "none"
    if zombies:
        detail += f" ({zombies} zombie run(s) queued > {_mins(cfg.stuck_queued_max_age)} ignored)"
    return Signal("probe_stuck_queued", False, detail)


def stalled_workflows(
    pipeline: dict, now: datetime, after: timedelta, assigned: frozenset[str] | set[str] = frozenset()
) -> list[str]:
    """Workflows of a Woodpecker pipeline that an agent accepted but whose steps
    never started, ``after`` or longer ago. ``assigned`` = workflow (task) ids
    Woodpecker's queue lists as running on an agent (``/api/queue/info``).

    The "lost dependent workflow" (2026-10-07): on Woodpecker 3.18.1 the agent's
    ``rpc.Init`` posts the commit status to GitHub synchronously and without a
    timeout, once before and once after marking the workflow running, and a
    stalled TCP connection from the lab blocks it:

    - stuck in the 2nd post: state ``running``, no step started;
    - stuck in the 1st post: state still ``pending`` but the queue says an agent
      has it (reproduced by black-holing the server's GitHub connections).
      Reference time: when its sibling workflows finished.

    A workflow merely waiting for a free agent is ``pending`` and NOT in the
    queue's running list, so it never matches.
    """
    out: list[str] = []
    wfs = pipeline.get("workflows") or []
    finished = [w.get("finished") or 0 for w in wfs if (w.get("finished") or 0) > 0]
    for w in wfs:
        if any((c.get("started") or 0) > 0 for c in w.get("children") or []):
            continue
        state = w.get("state")
        if state == "running":
            since = w.get("started") or 0
        elif state == "pending" and str(w.get("id")) in assigned:
            since = max(finished, default=0) or (pipeline.get("started") or 0)
        else:
            continue
        if since and now - datetime.fromtimestamp(since, tz=now.tzinfo) >= after:
            out.append(str(w.get("name") or w.get("id")))
    return out


def _mins(d: timedelta) -> str:
    m = int(d.total_seconds() // 60)
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


def sample_is_bad(signals: Iterable[Signal]) -> bool:
    return any(s.bad is True for s in signals)


# --------------------------------------------------------------------------
# Hysteresis + override
# --------------------------------------------------------------------------

MODES = ("auto", "force_on", "force_off", "force_on_outage")


@dataclass(frozen=True)
class AutoState:
    tripped: bool = False
    bad_streak: int = 0
    healthy_since: datetime | None = None
    last_sample_at: datetime | None = None
    changed_at: datetime | None = None


def step(state: AutoState, bad: bool, now: datetime, cfg: WatchConfig) -> tuple[AutoState, str | None]:
    """Advance the hysteresis by one sample. Returns (new state, "trip"|"clear"|None)."""
    streak, healthy_since = state.bad_streak, state.healthy_since
    if state.last_sample_at is not None and now - state.last_sample_at > cfg.max_sample_gap:
        streak, healthy_since = 0, None
    event = None
    tripped = state.tripped
    changed_at = state.changed_at
    if bad:
        streak += 1
        healthy_since = None
        if not tripped and streak >= cfg.trip_samples:
            tripped, event, changed_at = True, "trip", now
    else:
        streak = 0
        healthy_since = healthy_since or now
        if tripped and now - healthy_since >= cfg.clear_after:
            tripped, event, changed_at = False, "clear", now
    return replace(
        state,
        tripped=tripped,
        bad_streak=streak,
        healthy_since=healthy_since,
        last_sample_at=now,
        changed_at=changed_at,
    ), event


def effective(mode: str, auto: AutoState) -> bool:
    if mode in ("force_on", "force_on_outage"):
        return True
    if mode == "force_off":
        return False
    return auto.tripped


# --------------------------------------------------------------------------
# Deploy ownership (Python twin of ci-dagger's interlock, used by the actuator)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class HeadDeployState:
    gha_success: bool  # a successful deploy run exists for HEAD
    gha_active: tuple[Run, ...]  # non-terminal deploy runs (any sha), they own the next deploy
    failsafe_deployed: bool  # ci/failsafe-deploy success status on HEAD
    stuck: tuple[Run, ...] = field(default=())  # subset of gha_active: queued ≥ M min, cancellable

    @property
    def deployed(self) -> bool:
        return self.gha_success or self.failsafe_deployed

    @property
    def blocked_by_gha(self) -> bool:
        """GitHub Actions still owns a deploy that is not merely stuck in the queue."""
        stuck_ids = {r.id for r in self.stuck}
        return any(r.id not in stuck_ids for r in self.gha_active)


def head_deploy_state(
    head_sha: str,
    deploy_runs: Sequence[Run],
    failsafe_success_shas: Iterable[str],
    now: datetime,
    cfg: WatchConfig,
) -> HeadDeployState:
    active = tuple(r for r in deploy_runs if r.status in ACTIVE_RUN_STATES)
    stuck = tuple(r for r in active if r.status == "queued" and now - r.created_at >= cfg.stuck_queued_after)
    return HeadDeployState(
        gha_success=any(
            r.head_sha == head_sha and r.status == "completed" and r.conclusion == "success" for r in deploy_runs
        ),
        gha_active=active,
        failsafe_deployed=head_sha in set(failsafe_success_shas),
        stuck=stuck,
    )


def guard_cancellable(deploy_runs: Sequence[Run], failsafe_shas_newest_first: Sequence[str]) -> list[Run]:
    """GHA deploy runs to cancel because Woodpecker already deployed that commit.

    Only queued-like runs from the original attempt (``run_attempt == 1``) of a
    push or a chained ``workflow_run``: a human re-run or a manual dispatch is an explicit decision and is
    never touched. ``failsafe_shas_newest_first`` is the list of commits the
    failsafe lane deployed; a run for one of them would deploy it a second time.
    """
    shas = set(failsafe_shas_newest_first)
    return [
        r
        for r in deploy_runs
        if r.head_sha in shas
        and r.status in {"queued", "waiting", "pending", "requested"}
        and r.run_attempt == 1
        and r.event in AUTO_DEPLOY_EVENTS
    ]

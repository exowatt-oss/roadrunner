"""One watcher tick: sample → hysteresis → actuate. Run every minute by the
app-platform scheduled task (``python -m app.watcher tick``); also run right
after a manual override so the switch takes effect immediately."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta

import structlog

from app import roadrunner
from app.config import Settings
from app.watcher import agent_yield, intent, lanes, notify, primary, primary_guard, primary_lanes, rules
from app.watcher.rules import Head, RepoConfig, Run, Signal, WatchConfig
from app.watcher.sources import (
    GitHubApp,
    GitHubError,
    MainHead,
    Woodpecker,
    WoodpeckerError,
    fetch_status,
    ghost_runs,
    now_utc,
    request_guard,
)
from app.watcher.store import Store

log = structlog.get_logger("watcher")

SIGNAL_LABELS = {
    "gh_component": "githubstatus.com, Actions component",
    "gh_incident": "githubstatus.com, open Actions incident",
    "probe_missing_run": "Probe, main push without a deploy run",
    "probe_stuck_queued": "Probe, run stuck in queue",
}
REASSERT_EVERY = timedelta(minutes=10)
# Deploy-workflow ledger: workflow re-enables/disables per tick (the rest continue next
# tick). Baselines are never capped: a drill disables workflows right after the override.
LEDGER_BATCH = 100
RENAME_EVENT_EVERY = timedelta(hours=24)
# watch_heads.settled_by values. "run": a GitHub deploy run exists for the HEAD (enough for
# the missing-run probe); "run_ok": one succeeded; "failsafe": Roadrunner deployed it. The
# last two are final: hand-off has nothing to do and the HEAD/status reads are skipped.
RUN_SETTLED = frozenset({"run", "run_ok"})
FINAL_SETTLED = frozenset({"run_ok", "failsafe"})
LEASE_TTL = timedelta(minutes=3)
LEASE_HEARTBEAT_SECONDS = 30.0


class _LeaseLost(RuntimeError):
    """Terminal for this invocation: never reacquire and continue a stale snapshot."""


class _TickLease:
    def __init__(self, store: Store, owner: str):
        self.store, self.owner = store, owner
        self._stop = threading.Event()
        self._lost = threading.Event()
        # Per-invocation only; singleton exclusion is the PostgreSQL row, not this lock.
        self._renew_lock = threading.Lock()
        self._thread = threading.Thread(target=self._heartbeat, name=f"watch-lease-{owner}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def checkpoint(self) -> None:
        with self._renew_lock:
            if self._lost.is_set():
                raise _LeaseLost("lease ownership lost")
            try:
                owned = self.store.renew_lease(LEASE_TTL, owner=self.owner)
            except Exception as e:
                self._lost.set()
                raise _LeaseLost("lease renewal failed") from e
            if not owned:
                self._lost.set()
                raise _LeaseLost("lease expired or taken over")

    def _heartbeat(self) -> None:
        while not self._stop.wait(LEASE_HEARTBEAT_SECONDS):
            try:
                self.checkpoint()
            except _LeaseLost:
                return

    def close(self) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join()


class _LeaseBound:
    """Invocation-scoped facade, shared with that tick's read/actuation workers.

    Validate before *and* after each Store/client call, including calls inside lanes,
    primary checks and onboarding. A long read that outlives ownership cannot return a
    usable stale result; no following write/remote side effect may begin. An already-sent
    remote request cannot be recalled: dispatch claims/reconciliation handle ambiguity.
    Raw clients remain available to run_tick solely for unconditional cleanup.
    """

    def __init__(self, target, lease: _TickLease):
        self._target, self._lease = target, lease

    def __getattr__(self, name):
        value = getattr(self._target, name)
        if not callable(value):
            return value

        def guarded(*args, **kwargs):
            self._lease.checkpoint()
            # Context-local, not a callback installed on a shared cached client. The
            # transport checks again after pacing/auth and before each internal send.
            with request_guard(self._lease.checkpoint):
                result = value(*args, **kwargs)
            self._lease.checkpoint()
            return result

        return guarded


def _check_lease(store) -> None:
    # Helper functions are also called directly by tests and non-tick APIs.
    if isinstance(store, _LeaseBound):
        store._lease.checkpoint()


def _pmap(fn, items, workers: int) -> list[tuple]:
    """``[(item, fn(item) or the exception it raised)]`` in input order, on up to ``workers``
    threads (the per-repo GitHub reads of a tick are independent I/O)."""
    items = list(items)

    def call(it):
        try:
            return fn(it)
        except Exception as e:  # noqa: BLE001, handed back to the caller, which decides
            return e

    if workers <= 1 or len(items) <= 1:
        return [(it, call(it)) for it in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items)), thread_name_prefix="watch") as ex:
        # Executors do not inherit ContextVars. Each worker needs a distinct copy:
        # a Context cannot be entered concurrently by multiple threads.
        futures = [ex.submit(copy_context().run, call, it) for it in items]
        return [(it, future.result()) for it, future in zip(items, futures, strict=True)]


@dataclass
class _Read:
    """One repo's GitHub reads for a sample (no database access: runs on a worker thread)."""

    kind: str  # light | final | full
    sha: str
    mh: MainHead | None = None
    runs: list[Run] | None = None
    queued: list[Run] = field(default_factory=list)
    fs: str | None = None  # ci/failsafe-deploy on HEAD (full reads without a deploy run)
    trigger: list[Run] | None = None


def _read_repo(gh, rc: RepoConfig, kind: str, sha: str | None, cfg: WatchConfig, now: datetime) -> _Read:
    def queued() -> list[Run]:
        return gh.queued_runs(rc, hosted_check_after=cfg.stuck_queued_after, max_age=cfg.stuck_queued_max_age)

    if kind != "full" and sha:
        rd = _Read(kind=kind, sha=sha, queued=queued())
        if kind == "final":
            rd.runs = gh.deploy_runs(rc)
        return rd
    mh = gh.main_head(rc)
    runs = gh.deploy_runs(rc, head_sha=mh.sha) if rc.status_contexts else gh.deploy_runs(rc)
    rd = _Read(kind="full", sha=mh.sha, mh=mh, runs=runs, queued=queued())
    if not any(r.head_sha == mh.sha and rules.deploy_run_exists(rc, r) for r in rd.runs):
        rd.fs = gh.failsafe_state(rc, mh.sha)
        head = Head(
            repo=rc.repo, sha=mh.sha, first_seen_at=now, message=mh.message, files=mh.files, actions_bot=mh.actions_bot
        )
        if rd.fs != "success" and rc.after and rules.deploy_expected(head, rc.paths_ignore, rc.paths):
            rd.trigger = gh.trigger_runs(rc, mh.sha)
    return rd


def watch_config(s: Settings) -> WatchConfig:
    return WatchConfig(
        trip_samples=s.watch_trip_samples,
        clear_after=timedelta(minutes=s.watch_clear_minutes),
        missing_run_after=timedelta(minutes=s.watch_missing_run_minutes),
        stuck_queued_after=timedelta(minutes=s.watch_stuck_queued_minutes),
        stuck_queued_max_age=timedelta(hours=s.watch_stuck_queued_max_hours),
        deploy_stall_after=timedelta(minutes=s.watch_deploy_stall_minutes),
    )


def repo_configs(s: Settings, errors: list[str] | None = None) -> list[RepoConfig]:
    """Enabled repos. Bad WATCH_REPOS entries are skipped and reported in
    ``errors`` (logged when no list is passed)."""
    errs: list[str] = [] if errors is None else errors
    out = rules.parse_watch_repos(s.watch_repos, errs)
    branches: dict[str, str] = {}
    invalid: set[str] = set()
    for item in s.watch_branch_overrides.split(","):
        if not item.strip():
            continue
        repo, sep, branch = item.strip().partition("=")
        branch = branch.strip()
        if not sep or not repo or not branch or "/" in branch or " " in branch:
            errs.append(f"Invalid WATCH_BRANCH_OVERRIDES entry: {item!r}")
            if repo:
                invalid.add(repo.lower())  # fail closed: do not actuate a possibly wrong branch
            continue
        branches[repo.lower()] = branch
    out = [
        replace(rc, deploy_branch=branches.get(rc.repo.lower(), rc.deploy_branch))
        for rc in out
        if rc.repo.lower() not in invalid
    ]
    if errors is None and errs:
        log.warning("watch_repos_invalid", errors=errs)
    return out


def github_app(s: Settings) -> GitHubApp | None:
    """The rr-ci-failsafe App. FAILSAFE_INSTALLATION_ID is optional: the
    installation of every other org is looked up per repo owner."""
    key = s.failsafe_app_key_b64.get_secret_value()
    if not (s.failsafe_app_id and key):
        return None
    return GitHubApp.from_b64(
        s.github_api_url,
        s.failsafe_app_id,
        s.failsafe_installation_id,
        key,
        max_rps=s.watch_gh_max_rps,
        reserve=s.watch_gh_reserve,
    )


def woodpecker(s: Settings) -> Woodpecker | None:
    tok = s.woodpecker_token.get_secret_value()
    return Woodpecker(s.woodpecker_url, tok) if s.woodpecker_url and tok else None


@dataclass
class TickResult:
    ran: bool
    at: datetime | None = None
    bad: bool | None = None
    tripped: bool | None = None
    effective: bool | None = None
    event: str | None = None
    actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    gh_requests: int | None = None  # GitHub requests this tick sent with the App token
    gh_remaining: int | None = None  # lowest x-ratelimit-remaining seen
    seconds: float | None = None


def run_tick(
    settings: Settings,
    *,
    store: Store | None = None,
    gh: GitHubApp | None = None,
    wp: Woodpecker | None = None,
    now: datetime | None = None,
    status_fetcher=fetch_status,
    trigger: str = "timer",
    primary_authorize: primary_lanes.Authorizer | None = None,
) -> TickResult:
    dsn = settings.database_url.get_secret_value()
    if store is None:
        if not dsn:
            return TickResult(ran=False, errors=["DATABASE_URL not set"])
        store = Store(dsn)
        store.migrate()
    owner = f"tick-{uuid.uuid4().hex}"
    if not store.acquire_lease(LEASE_TTL, owner=owner):
        log.info("tick_skipped_lease_held", trigger=trigger)
        return TickResult(ran=False)
    lease = _TickLease(store, owner)
    bound_store = _LeaseBound(store, lease)
    own_gh, own_wp = gh is None, wp is None
    at = now or now_utc()
    started = time.monotonic()
    try:
        lease.start()
        gh = gh if gh is not None else github_app(settings)
        wp = wp if wp is not None else woodpecker(settings)
        if gh is not None and hasattr(gh, "deadline"):
            gh.deadline = started + settings.watch_tick_read_seconds
        with request_guard(lease.checkpoint):
            return _tick(
                settings,
                bound_store,
                _LeaseBound(gh, lease) if gh is not None else None,
                _LeaseBound(wp, lease) if wp is not None else None,
                at,
                _LeaseBound(status_fetcher, lease).__call__,
                trigger,
                started,
                **({"primary_authorize": primary_authorize} if primary_authorize is not None else {}),
            )
    except _LeaseLost as e:
        # No DB audit/Slack writes under a stale token; a later owner is already working.
        log.warning("tick_aborted_lease_lost", trigger=trigger, reason=str(e))
        return TickResult(ran=True, at=at, errors=[f"tick aborted: {e}"])
    except Exception as e:  # noqa: BLE001, a tick must never die silently; the next one retries
        log.exception("tick_failed", trigger=trigger)
        res = TickResult(ran=True, at=at)
        try:
            _error(bound_store, settings, res, f"tick failed: {type(e).__name__}: {str(e)[:200]}", at)
        except _LeaseLost:
            res.errors.append("tick aborted: lease ownership lost while reporting error")
        return res
    finally:
        lease.close()  # join before release: a heartbeat must never revive a finished tick
        try:
            store.release_lease(owner=owner)
        except Exception:
            log.exception("tick_lease_release_failed", trigger=trigger)
        for client, own in ((gh, own_gh), (wp, own_wp)):
            if own and client is not None:
                try:
                    client.close()
                except Exception:
                    log.exception("tick_client_close_failed", trigger=trigger)


def _tick(
    settings,
    store: Store,
    gh,
    wp,
    now: datetime,
    status_fetcher,
    trigger: str,
    started: float | None = None,
    primary_authorize: primary_lanes.Authorizer | None = None,
) -> TickResult:
    cfg = watch_config(settings)
    res = TickResult(ran=True, at=now)
    # Shared host yield first: independent of lanes and of intent.guard's early return.
    yielded = agent_yield.yield_agents(settings, wp)
    res.actions.extend(f"agent yield: {c}" for c in yielded.changed)
    res.errors.extend(yielded.errors)
    all_repos = repo_configs(settings, res.errors)
    # Lane intent first: a store that lost its lanes (2026-11-11: an external TRUNCATE) is
    # restored from the snapshot outside the database, or the tick actuates nothing.
    if not intent.guard(
        settings,
        store,
        all_repos,
        now,
        res.errors,
        res.actions,
        lambda kind, msg, level="warn", data=None: _event(
            store, settings, kind, msg, now, title="Outage watcher: deploy lanes lost", level=level, data=data
        ),
    ):
        return res
    # Roadrunner-first repos (app.watcher.lanes), and repos switched back whose pinned
    # deploy workflows are not restored yet, stay out of everything global below: probes,
    # trip, hand-off, guard and the outage-window ledger.
    lane_rows, pinned = lanes.lane_repos(store)
    primary_enrolled = primary_lanes.enrolled(store)
    primary_cleanup = bool(set(pinned) & primary_lanes.PRIMARY_REPOS)
    # Manual primary baseline rows never enter watched _restore/_apply or switch writes.
    lane_rows = {n: r for n, r in lane_rows.items() if n not in primary_lanes.PRIMARY_REPOS}
    pinned = {n: r for n, r in pinned.items() if n not in primary_lanes.PRIMARY_REPOS}
    lane_managed = lanes.managed(lane_rows, pinned)
    repos = [rc for rc in all_repos if rc.repo not in lane_managed]
    peek = _expire_override(settings, store, now)
    if gh is not None and settings.watch_actuate and not peek.effective and rules.effective(peek.mode, peek.auto):
        # Lane about to turn on (an override): baseline the deploy workflows before sampling
        # (seconds to minutes of I/O), whoever set it may start disabling workflows now.
        _baseline(settings, store, gh, repos, now, res)

    # ---------------------------------------------------------------- 1. sample
    view = status_fetcher(settings.statuspage_url)
    heads: list[tuple[RepoConfig, Head]] = []
    deploy_runs: dict[str, list[Run]] = {}
    queued: dict[str, list[Run]] = {}
    trigger_runs: dict[str, list[Run]] = {}
    failsafe_heads: set[str] = set()
    run_heads: set[str] = set()
    sampled_fs: dict[str, str] = {}  # repo → ci/failsafe-deploy state read while sampling
    final: set[str] = set()  # repos whose HEAD is deployed for good (no hand-off needed)
    if gh is None:
        res.errors.append("GitHub App not configured (probes unknown)")
    else:
        # GitHub API budget: one installation token serves every repo of an owner (15k
        # requests/h, shared with ci-dagger's interlock; sources._Budget paces and keeps a
        # reserve). A HEAD already settled needs only its sha, one GraphQL query for all
        # repos, plus the stuck-queue read while the lane is off ("light"). While the lane is
        # on or guarding, hand-off and guard need the deploy runs; a HEAD deployed for good
        # (failsafe success, or a successful deploy run) skips the HEAD and status reads.
        # Per-repo reads run on WATCH_GH_WORKERS threads; the database is written here only.
        light = not peek.effective and not (peek.guard_until and now < peek.guard_until)
        settled: dict[str, str] = {}
        shas: dict[str, str] = {}
        try:
            shas = gh.main_shas(repos)
            settled = store.settled_heads(list(shas.items()))
        except GitHubError as e:
            log.warning("main_shas_failed", error=str(e))
        kinds: dict[str, str] = {}
        for rc in repos:
            by = settled.get(rc.repo)
            # Old run/run_ok rows may have been settled by an unrelated skipped
            # status wrapper. Revalidate status callers from real jobs/live SHA.
            kinds[rc.repo] = (
                "full"
                if rc.status_contexts
                else "light"
                if by and light
                else "final"
                if by in FINAL_SETTLED
                else "full"
            )

        def read(rc: RepoConfig) -> _Read:
            return _read_repo(gh, rc, kinds[rc.repo], shas.get(rc.repo), cfg, now)

        reads = _pmap(read, repos, settings.watch_gh_workers)
        ok: list[tuple[RepoConfig, _Read]] = []
        for rc, rd in reads:
            if isinstance(rd, GitHubError):
                res.errors.append(f"{rc.repo}: {rd}")
            elif isinstance(rd, BaseException):
                raise rd
            else:
                ok.append((rc, rd))
        first = store.first_seen_many([(rc.repo, rd.sha) for rc, rd in ok], now)
        for rc, rd in ok:
            queued[rc.repo] = rd.queued
            mh = rd.mh
            head = Head(
                repo=rc.repo,
                sha=rd.sha,
                first_seen_at=first.get((rc.repo, rd.sha), now),
                message=mh.message if mh else "",
                files=mh.files if mh else None,
                actions_bot=mh.actions_bot if mh else False,
            )
            heads.append((rc, head))
            by = settled.get(rc.repo)
            if rd.kind != "full":
                (run_heads if by in RUN_SETTLED else failsafe_heads).add(rd.sha)
                if rd.kind == "final":
                    deploy_runs[rc.repo] = rd.runs or []
                    final.add(rc.repo)
                continue
            deploy_runs[rc.repo] = rd.runs or []
            if any(r.head_sha == rd.sha and r.conclusion == "success" for r in deploy_runs[rc.repo]):
                store.settle_head(rc.repo, rd.sha, "run_ok", now)
                final.add(rc.repo)
            elif any(r.head_sha == rd.sha and rules.deploy_run_exists(rc, r) for r in deploy_runs[rc.repo]):
                store.settle_head(rc.repo, rd.sha, "run", now)
            else:
                sampled_fs[rc.repo] = rd.fs or ""
                if rd.fs == "success":
                    # Not final yet: this tick's hand-off records it and logs failsafe_deployed.
                    failsafe_heads.add(rd.sha)
                    store.settle_head(rc.repo, rd.sha, "failsafe", now)
                elif rd.trigger is not None:
                    trigger_runs[rc.repo] = rd.trigger
    signals: list[Signal] = [
        rules.signal_component(view),
        rules.signal_incident(view),
        rules.probe_missing_run(
            heads, deploy_runs, now, cfg, frozenset(failsafe_heads), trigger_runs, frozenset(run_heads)
        ),
        rules.probe_stuck_queued(queued, now, cfg),
    ]
    bad = rules.sample_is_bad(signals)
    state = store.load()
    auto, ev = rules.step(state.auto, bad, now, cfg)
    eff = rules.effective(state.mode, auto)
    store.save_auto(auto)
    sig_json = [{"key": s.key, "label": SIGNAL_LABELS[s.key], "state": s.state, "detail": s.detail} for s in signals]
    store.sample(now, bad, auto.tripped, eff, state.mode, sig_json)
    res.bad, res.tripped, res.effective, res.event = bad, auto.tripped, eff, ev
    if ev == "trip":
        why = "; ".join(s.detail for s in signals if s.bad)
        _event(
            store,
            settings,
            "trip",
            f"Outage detected ({cfg.trip_samples} bad samples): {why}",
            now,
            data={"signals": sig_json, "mode": state.mode},
            level="warn",
            title="GitHub Actions outage detected" + ("" if state.mode == "auto" else f" (override {state.mode})"),
        )
    elif ev == "clear":
        _event(
            store,
            settings,
            "clear",
            f"Healthy for {int(cfg.clear_after.total_seconds() // 60)} min",
            now,
            data={"signals": sig_json, "mode": state.mode},
            level="ok",
            title="GitHub Actions healthy again",
        )

    _report_renames(settings, store, gh, all_repos, now)

    def emit(kind, message, at, **kw):
        _event(store, settings, kind, message, at, **kw)

    health = lanes.check_health(settings, store, wp, now, emit)

    # ---------------------------------------------------------------- 1b. Roadrunner-primary repos
    # Not WATCH_REPOS: no switch, no trip, no hand-off, only "did HEAD get its deploy?"
    if gh is not None:
        primary.check_primary(settings, store, gh, now, res.errors, emit, exclude=primary_enrolled, wp=wp)

    # ---------------------------------------------------------------- 1c. Roadrunner auto-onboarding
    # A repo admin granting rr-woodpecker-bot admin is the request (app.roadrunner).
    bot_token = settings.github_bot_token.get_secret_value()
    if bot_token and wp is not None and settings.watch_actuate:
        bot = roadrunner.BotGitHub(settings.github_api_url, bot_token, timeout=15)
        try:
            bound_bot = _LeaseBound(bot, store._lease) if isinstance(store, _LeaseBound) else bot
            for out in roadrunner.auto_onboard(settings, store, bound_bot, wp, now, errors=res.errors):
                res.actions.append(f"{out['repo']}: onboarded on Roadrunner ({out['mode']})")
        except (roadrunner.BotGitHubError, WoodpeckerError) as e:
            res.errors.append(f"roadrunner auto-onboard: {e}")
        finally:
            bot.close()

    _check_lease(store)  # renewal failure is terminal; never reacquire a stale snapshot

    # ---------------------------------------------------------------- 2. lane switch
    # Sampling does network I/O; an override can land meanwhile. Never stamp
    # what it caused before the override itself.
    if state.mode_changed_at and state.mode_changed_at > now:
        now = state.mode_changed_at
    guard_until = state.guard_until
    if eff != state.effective:
        guard_until = None if eff else now + cfg.guard_grace
        store.save_effective(eff, now, guard_until)
        if state.mode != "auto":
            cause = f"override {state.mode} by {state.mode_actor}"
        elif ev in ("trip", "clear"):
            cause = f"auto {ev}"
        else:  # auto state unchanged this tick → the flip comes from leaving an override
            cause = f"back to auto by {state.mode_actor}; watcher {'tripped' if auto.tripped else 'not tripped'}"
        lane = "Roadrunner (failsafe)" if eff else "GitHub Actions"
        _event(
            store,
            settings,
            "failsafe_on" if eff else "failsafe_off",
            f"Deploy lane → {lane} ({cause})",
            now,
            data={"mode": state.mode, "trigger": trigger},
            level="warn" if eff else "ok",
            title=f"Deploy lane: {lane}",
        )

    if not settings.watch_actuate:
        res.actions.append("observe-only (WATCH_ACTUATE=false)")
        _finish(store, settings, res, gh, started)
        return res

    # ---------------------------------------------------------------- 3. actuate
    # Roadrunner-first repos: always on (off during a failure drill, and while the fleet switch
    # says GitHub Actions); a repo switched back stays on until its GitHub Actions workflows
    # are restored (both lanes on is safe: the interlock yields to GitHub Actions).
    fleet_gha = store.fleet().get("mode") == lanes.FLEET_GHA
    for rc in all_repos:
        desired = "on" if eff else "off"
        if rc.repo in lane_managed:
            row = lane_rows.get(rc.repo)
            desired = lanes.switch_value(row, now, fleet_gha) if row and row["mode"] == lanes.ROADRUNNER_FIRST else "on"
        applied = state.applied.get(rc.repo) or {}
        stale = not applied.get("at") or now - datetime.fromisoformat(applied["at"]) > REASSERT_EVERY
        if applied.get("value") == desired and not stale:
            continue
        if wp is None:
            res.errors.append("Woodpecker not configured; cannot set ci_failsafe_deploy")
            continue
        try:
            wp.set_secret(_wp_repo_id(wp, rc, gh), desired)
            store.save_applied(rc.repo, desired, now)
            if applied.get("value") != desired:
                store.event("secret_set", f"ci_failsafe_deploy={desired}", repo=rc.repo, at=now)
                res.actions.append(f"{rc.repo}: ci_failsafe_deploy={desired}")
        except WoodpeckerError as e:
            _error(store, settings, res, f"{rc.repo}: set ci_failsafe_deploy={desired} failed: {e}", now, rc.repo)

    # ---------------------------------------------------------------- 3a. Roadrunner-first repos
    t0 = started if started is not None else time.monotonic()

    def clock() -> datetime:  # wall time for ledger stamps that must not predate the action
        return now + timedelta(seconds=time.monotonic() - t0)

    if gh is not None:
        lanes.run_pass(
            settings,
            store,
            gh,
            now,
            health,
            lane_rows,
            pinned,
            {rc.repo: rc for rc in all_repos},
            res.errors,
            res.actions,
            emit,
            _pmap,
            wp=wp,
            clock=clock,
        )

    if gh is not None and (primary_enrolled or primary_cleanup):
        if bot_token:
            source = roadrunner.BotGitHub(settings.github_api_url, bot_token, timeout=15)
            try:
                bound_source = _LeaseBound(source, store._lease) if isinstance(store, _LeaseBound) else source
                primary_lanes.run_pass(
                    settings,
                    store,
                    gh,
                    now,
                    health,
                    res.errors,
                    res.actions,
                    emit,
                    _pmap,
                    source=bound_source,
                    authorize=primary_authorize or primary_guard.authorize,
                    watched=[rc.repo for rc in all_repos],
                    wp=wp,
                )
            finally:
                source.close()
        else:
            res.errors.append("primary fallback metadata source not configured")

    # ---------------------------------------------------------------- 3b. deploy-workflow ledger
    if gh is not None:
        if eff:
            _baseline(settings, store, gh, repos, now, res)
            if state.mode == "force_on_outage":
                _disable_workflows(settings, store, gh, repos, now, res)
        else:
            _restore_workflows(settings, store, gh, repos, now, res)

    if gh is not None and (eff or (guard_until and now < guard_until)):

        def act(item: tuple[RepoConfig, Head]) -> None:
            rc, head = item
            runs = deploy_runs.get(rc.repo, [])
            if rc.repo not in deploy_runs:
                # Sampled light (lane was off), but it is on now: hand-off and guard need the
                # full HEAD (message, files) and the deploy runs.
                mh = gh.main_head(rc)
                head = Head(
                    repo=rc.repo,
                    sha=mh.sha,
                    first_seen_at=store.first_seen(rc.repo, mh.sha, now),
                    message=mh.message,
                    files=mh.files,
                    actions_bot=mh.actions_bot,
                )
                runs = gh.deploy_runs(rc)
            if eff and rc.repo not in final:
                _hand_off(settings, store, gh, wp, rc, head, runs, cfg, now, res, sampled_fs.get(rc.repo))
            _guard(settings, store, gh, rc, head, runs, now, res)

        for (rc, _), err in _pmap(act, heads, settings.watch_gh_workers):
            if isinstance(err, GitHubError | WoodpeckerError):
                _error(store, settings, res, f"{rc.repo}: actuation failed: {err}", now, rc.repo)
            elif isinstance(err, BaseException):
                raise err

    _finish(store, settings, res, gh, started)
    return res


def _finish(store: Store, settings: Settings, res: TickResult, gh=None, started: float | None = None) -> None:
    if res.at and res.at.minute == 0:
        store.prune(settings.watch_sample_retention_days)
    if gh is not None and isinstance(getattr(gh, "requests", None), int):
        res.gh_requests = gh.requests
        res.gh_remaining = gh.budget_remaining()
    if started is not None:
        res.seconds = round(time.monotonic() - started, 1)
    d = asdict(res)
    d["transition"] = d.pop("event")
    d.pop("at")
    log.info("tick", **d)


_repo_ids: dict[str, int] = {}


def _wp_repo_id(wp: Woodpecker, rc: RepoConfig, gh=None) -> int:
    """Woodpecker repo id, looked up by the canonical name if GitHub reported a rename."""
    if rc.woodpecker_repo_id:
        return rc.woodpecker_repo_id
    if rc.repo not in _repo_ids:
        _repo_ids[rc.repo] = wp.repo_id(_renames(gh).get(rc.repo, rc.repo))
    return _repo_ids[rc.repo]


def _renames(gh) -> dict[str, str]:
    return getattr(gh, "renames", None) or {}


def _report_renames(settings, store: Store, gh, repos: list[RepoConfig], now) -> None:
    """A watched repo GitHub answers under a new name keeps working (the client follows
    the redirect); tell a human to update WATCH_REPOS, at most once a day per repo."""
    renames = _renames(gh)
    for rc in repos:
        new = renames.get(rc.repo)
        if not new:
            continue
        msg = f"{rc.repo} was renamed to {new}: rename it in WATCH_REPOS (app-manifest.yml)"
        if store.recent_event("repo_renamed", msg, RENAME_EVENT_EVERY, now):
            continue
        _event(
            store,
            settings,
            "repo_renamed",
            msg,
            now,
            repo=rc.repo,
            data={"from": rc.repo, "to": new},
            level="warn",
            title=f"Watched repo renamed: {rc.repo} → {new}",
        )


def _expire_override(settings, store: Store, now: datetime):
    """An override older than WATCH_OVERRIDE_MAX_HOURS returns to auto (actor: watcher).
    Returns the (possibly updated) state."""
    st = store.load()
    max_age = timedelta(hours=settings.watch_override_max_hours)
    if st.mode == "auto" or not st.mode_changed_at or now - st.mode_changed_at < max_age:
        return st
    hours = f"{settings.watch_override_max_hours:g}h"
    store.set_mode("auto", "watcher", f"override expired after {hours}", now)
    _event(
        store,
        settings,
        "override_expired",
        f"Override {st.mode} (set by {st.mode_actor}: {st.mode_reason}) expired after {hours}; back to auto",
        now,
        data={"mode": st.mode, "actor": st.mode_actor},
        level="warn",
        title=f"Failsafe override {st.mode} expired",
    )
    return store.load()


# ---------------------------------------------------------------- deploy-workflow ledger
# GitHub budget: one workflow read per watched deploy workflow when the lane turns on
# (baseline) and one more per baseline-active workflow when it turns off (restore pass),
# plus one PUT per workflow actually disabled/re-enabled. Nothing per tick in between.


def _baseline(settings, store: Store, gh, repos: list[RepoConfig], now, res: TickResult) -> None:
    """Record every watched deploy workflow's GitHub state once per on-window. Anything
    not ``active`` was disabled by a human (or GitHub) before the window: never re-enabled."""
    store.ledger_reopen()
    have = {(r["repo"], r["workflow"]) for r in store.ledger("window")}
    todo = [(rc, wf) for rc in repos for wf in rc.deploy_workflows if (rc.repo, wf) not in have]
    recorded, inactive = 0, []
    for (rc, wf), st in _pmap(lambda x: gh.workflow_state(*x), todo, settings.watch_gh_workers):
        if isinstance(st, GitHubError):
            _error(store, settings, res, f"{rc.repo}: read {wf} state failed: {st}", now, rc.repo)
            continue
        if isinstance(st, BaseException):
            raise st
        store.ledger_baseline(rc.repo, wf, st, now)
        recorded += 1
        if st != "active":
            inactive.append(f"{rc.repo}:{wf} ({st})")
    if recorded:
        store.event(
            "gha_workflows_baseline",
            f"recorded {recorded} GitHub Actions deploy workflow states"
            + (f"; not active, never re-enabled by the watcher: {', '.join(inactive)}" if inactive else ""),
            data={"recorded": recorded, "inactive": inactive},
            at=now,
        )


def _ledger_rows(store: Store, phase: str, repos: list[RepoConfig]):
    """(row, RepoConfig or None if the workflow is no longer watched)."""
    watched = {(rc.repo, wf): rc for rc in repos for wf in rc.deploy_workflows}
    rows = store.ledger_to_restore() if phase == "restore" else store.ledger(phase)
    return [(r, watched.get((r["repo"], r["workflow"]))) for r in rows]


def _disable_workflows(settings, store: Store, gh, repos: list[RepoConfig], now, res: TickResult) -> None:
    """force_on_outage: disable the deploy workflows that were active at baseline."""
    n = 0
    for row, rc in _ledger_rows(store, "window", repos):
        if rc is None or row["baseline_state"] != "active" or row["disabled_by"]:
            continue
        if n >= LEDGER_BATCH:
            break
        repo, wf = row["repo"], row["workflow"]
        try:
            gh.set_workflow(rc, wf, enabled=False)
        except GitHubError as e:
            store.ledger_update(repo, wf, last_error=str(e)[:300])
            _error(store, settings, res, f"{repo}: disable {wf} failed: {e}", now, repo)
            continue
        store.ledger_update(
            repo, wf, disabled_by="watcher", disabled_at=now, state="disabled_manually", state_at=now, last_error=None
        )
        n += 1
    if n:
        res.actions.append(f"disabled {n} GitHub Actions deploy workflows (force_on_outage)")
        _event(
            store,
            settings,
            "gha_workflows_disabled",
            f"disabled {n} GitHub Actions deploy workflows (force_on_outage); re-enabled when the lane turns off",
            now,
            data={"count": n},
            level="warn",
            title="Outage drill: GitHub Actions deploy workflows disabled",
        )


def _restore_workflows(settings, store: Store, gh, repos: list[RepoConfig], now, res: TickResult) -> None:
    """Lane off: re-enable every deploy workflow that was active at baseline and is
    disabled now (by the watcher, or observed disabled → by an agent). Failures stay
    pending and are retried every tick."""
    rows = _ledger_rows(store, "restore", repos)
    restored = 0
    for row, rc in rows[:LEDGER_BATCH]:
        repo, wf, by = row["repo"], row["workflow"], row["disabled_by"]
        if rc is None:
            store.ledger_update(repo, wf, phase="done", last_error="no longer watched: not re-enabled")
            continue
        try:
            if not by:
                st = gh.workflow_state(rc, wf)
                if st == "active" or not st.startswith("disabled"):
                    note = None if st == "active" else f"{st}: not re-enabled"
                    store.ledger_update(repo, wf, phase="done", state=st, state_at=now, last_error=note)
                    continue
                by = "agent"
                store.ledger_update(repo, wf, state=st, state_at=now, disabled_by=by, disabled_at=now)
            gh.set_workflow(rc, wf, enabled=True)
        except GitHubError as e:
            store.ledger_update(repo, wf, last_error=str(e)[:300])
            _error(store, settings, res, f"{repo}: re-enable {wf} failed: {e}", now, repo)
            continue
        store.ledger_update(repo, wf, phase="done", state="active", state_at=now, restored_at=now, last_error=None)
        store.event(
            "gha_workflow_restored",
            f"re-enabled {wf} (disabled by {by} during the failsafe window)",
            repo=repo,
            data={"workflow": wf, "disabled_by": by},
            at=now,
        )
        restored += 1
    if restored:
        left = len(store.ledger("restore"))
        res.actions.append(f"re-enabled {restored} GitHub Actions deploy workflows")
        _event(
            store,
            settings,
            "gha_workflows_restored",
            f"restored {restored} GitHub Actions deploy workflows" + (f"; {left} still to check" if left else ""),
            now,
            data={"count": restored},
            level="ok",
            title="GitHub Actions deploy workflows re-enabled",
        )


def _hand_off(
    settings,
    store: Store,
    gh: GitHubApp,
    wp,
    rc: RepoConfig,
    head: Head,
    runs: list[Run],
    cfg,
    now,
    res,
    fs: str | None = None,
):
    """While failsafe is on: give an undeployed main HEAD to Woodpecker.

    Cancels deploy runs stuck in GitHub's queue (≥ M min), never in_progress
    ones, then creates a manual Woodpecker pipeline on main. ci-dagger's
    interlock still has the last word inside that pipeline.
    """
    if fs is None:  # not read while sampling (the HEAD had a deploy run then)
        fs = gh.failsafe_state(rc, head.sha)
    if fs and store.record_failsafe(rc.repo, head.sha, fs, now):
        if fs == "success":
            _event(
                store,
                settings,
                "failsafe_deployed",
                f"Woodpecker deployed {head.sha[:7]}",
                now,
                repo=rc.repo,
                sha=head.sha,
                level="ok",
                title=f"Failsafe deploy: {rc.repo}@{head.sha[:7]}",
            )
        elif fs in ("failure", "error"):
            _event(
                store,
                settings,
                "failsafe_failed",
                f"Woodpecker failsafe deploy of {head.sha[:7]}: {fs}",
                now,
                repo=rc.repo,
                sha=head.sha,
                level="warn",
                title=f"Failsafe deploy {fs}: {rc.repo}@{head.sha[:7]}",
            )
    hs = rules.head_deploy_state(head.sha, runs, [head.sha] if fs == "success" else [], now, cfg)
    if hs.deployed or fs == "pending" or hs.blocked_by_gha:
        return
    if rc.status_contexts and any(r.head_sha == head.sha and r.deployment == "unknown" for r in runs):
        return  # uncertain live-SHA proof never authorizes a duplicate deployment
    if not rules.deploy_expected(head, rc.paths_ignore, rc.paths):
        return

    # A ghost (GitHub never gave it a job) may refuse cancellation forever (HTTP 409): it
    # never blocks the hand-off; ci-dagger's interlock ignores it from v0.16.2 on.
    # Jobs are read only for a run whose cancel failed or that is still not completed.
    def ghost(r: Run) -> bool:
        return r.id in ghost_runs(gh, rc, [r], now, cfg.stuck_queued_after)

    for r in hs.stuck:
        try:
            gh.cancel(rc, r.id)
        except GitHubError as e:
            if not ghost(r):
                raise
            log.info("ghost_run_not_cancellable", repo=rc.repo, run=r.id, error=str(e)[:200])
            continue
        store.event(
            "gha_cancelled",
            f"cancelled GitHub Actions run {r.id} ({r.head_sha[:7]}) queued "
            f"{int((now - r.created_at).total_seconds() // 60)} min",
            repo=rc.repo,
            sha=r.head_sha,
            data={"run": r.id, "url": r.html_url},
            at=now,
        )
        res.actions.append(f"cancelled stuck GHA run {r.id}")
    if hs.stuck:
        # Wait for GitHub to settle the cancellations; the interlock would skip anyway.
        for r in hs.stuck:
            fresh = gh.run(rc, r.id)  # classified as re-read: a run GitHub started owns the deploy
            if fresh.status != "completed" and not ghost(fresh):
                return
    if wp is None:
        return
    repo_id = _wp_repo_id(wp, rc)
    pls = wp.pipelines(repo_id)
    active = [p for p in pls if p.get("commit") == head.sha and p.get("status") in ("pending", "running", "blocked")]
    stalled = _stalled(wp, repo_id, active, now, cfg)
    if active and not stalled:
        return  # a pipeline for HEAD is queued or making progress
    last = store.last_event("pipeline_created", rc.repo, head.sha)
    if stalled:
        # Every active pipeline for HEAD lost a workflow. Never cancel it: on
        # Woodpecker 3.18.1 cancelling a workflow whose agent is still inside
        # rpc.Init panics the local-backend agent (nil cmd.Process in
        # DestroyWorkflow, fixed upstream in #7132) and kills every workflow on
        # it. The old pipeline finishes on its own; ci-dagger's interlock + the
        # per-repo flock make whichever deploys second a no-op.
        if last and now - last < cfg.deploy_stall_after:
            return  # our previous re-trigger is still starting
    elif last and now - last < cfg.retrigger_after:
        return
    if store.count_events("failsafe_not_retryable", rc.repo, head.sha):
        return  # the last failsafe deploy failed for good (e.g. the app's container is gone)
    if not active and (why_not := _not_retryable(wp, repo_id, head.sha, pls)):
        _event(
            store,
            settings,
            "failsafe_not_retryable",
            f"Woodpecker failsafe deploy of {head.sha[:7]} failed for good ({why_not}); not retrying",
            now,
            repo=rc.repo,
            sha=head.sha,
            level="warn",
            title=f"Failsafe deploy not retried: {rc.repo}@{head.sha[:7]}",
        )
        return
    if store.count_events("pipeline_created", rc.repo, head.sha) >= cfg.max_pipelines_per_sha:
        _error(
            store,
            settings,
            res,
            f"{rc.repo}@{head.sha[:7]}: {cfg.max_pipelines_per_sha} failsafe pipelines already created; not retrying",
            now,
            rc.repo,
        )
        return
    number = wp.create_pipeline(repo_id, rc.deploy_branch)
    why = "failsafe deploy"
    data: dict = {"pipeline": number}
    if stalled:
        lost = "; ".join(f"#{n} {'/'.join(w)}" for n, w in stalled)
        mins = int(cfg.deploy_stall_after.total_seconds() // 60)
        why += f"; {lost} accepted by an agent but not started after {mins} min"
        data |= {"reason": "stalled", "replaces": [n for n, _ in stalled]}
    store.event(
        "pipeline_created",
        f"Woodpecker pipeline #{number} for {head.sha[:7]} ({why})",
        repo=rc.repo,
        sha=head.sha,
        data=data,
        at=now,
    )
    res.actions.append(f"woodpecker pipeline #{number}" + (" (stall re-trigger)" if stalled else ""))


# A failed failsafe deploy whose log says this is not transient: re-creating the pipeline only
# fails again (2026-11-11: four pipelines per commit for apps whose container was deleted).
NOT_RETRYABLE = (("Container not found for app", "the app's container does not exist (run first-deploy)"),)


def _not_retryable(wp, repo_id: int, sha: str, pipelines: list[dict]) -> str | None:
    """Why the newest finished failsafe pipeline for ``sha`` must not be retried, or None.
    Reads only the failed steps of that one pipeline (a few requests, once per commit)."""
    try:
        done = [
            p
            for p in pipelines
            if p.get("commit") == sha and p.get("status") in ("failure", "error", "killed") and p.get("number")
        ]
        if not done:
            return None
        newest = max(done, key=lambda p: p["number"])
        detail = wp.pipeline(repo_id, newest["number"])
        for w in detail.get("workflows") or []:
            for step in w.get("children") or []:
                if step.get("state") not in ("failure", "error") or not step.get("id"):
                    continue
                text = "\n".join(wp.step_log(repo_id, newest["number"], step["id"])[-200:])
                for needle, why in NOT_RETRYABLE:
                    if needle in text:
                        return f"#{newest['number']} {w.get('name')}/{step.get('name')}: {why}"
    except _LeaseLost:
        raise
    except Exception as e:  # noqa: BLE001 - only an optimisation: never block the hand-off on it
        log.warning("failsafe_log_unreadable", repo_id=repo_id, sha=sha, error=f"{type(e).__name__}: {e}")
    return None


def _stalled(wp, repo_id: int, active: list[dict], now, cfg) -> list[tuple[int, list[str]]]:
    """[(pipeline number, lost workflow names)] when EVERY active pipeline is
    running with a lost workflow (rules.stalled_workflows); [] otherwise."""
    out: list[tuple[int, list[str]]] = []
    assigned: frozenset[str] | None = None
    for p in active:
        if p.get("status") != "running" or not p.get("number"):
            return []
        if assigned is None:
            assigned = wp.queue_running() or frozenset()
        names = rules.stalled_workflows(wp.pipeline(repo_id, p["number"]), now, cfg.deploy_stall_after, assigned)
        if not names:
            return []
        out.append((p["number"], names))
    return out


def _guard(settings, store: Store, gh: GitHubApp, rc: RepoConfig, head: Head, runs: list[Run], now, res):
    """Cancel queued GitHub Actions deploy runs (first attempt of a push or workflow_run) for
    commits the failsafe lane already claimed/deployed, or older ones, they
    would deploy a second time or roll back. Human re-runs are never touched."""
    if rc.status_contexts:
        # Probe/settlement evidence excludes jobless or skipped wrappers. The guard
        # must still see every raw automatic queued owner before it can start.
        runs = gh.raw_deploy_runs(rc, active_only=True)
    candidates = [
        r
        for r in runs
        if r.status in {"queued", "waiting", "pending", "requested"}
        and r.run_attempt == 1
        and r.event in rules.AUTO_DEPLOY_EVENTS
    ]
    if not candidates:
        return
    claimed = store.failsafe_shas(rc.repo, now - timedelta(hours=24))
    for r in candidates:
        st = gh.failsafe_state(rc, r.head_sha)
        if st in ("pending", "success"):
            store.record_failsafe(rc.repo, r.head_sha, st, now)
            claimed = [r.head_sha, *claimed]
    newest = claimed[0] if claimed else None
    for r in candidates:
        why = None
        if r.head_sha in claimed:
            why = "already deployed by the failsafe lane"
        elif newest and gh.is_older(rc, r.head_sha, newest):
            why = f"older than failsafe-deployed {newest[:7]}"
        if not why:
            continue
        gh.cancel(rc, r.id)
        store.event(
            "guard_cancelled",
            f"cancelled GitHub Actions run {r.id} ({r.head_sha[:7]}): {why}",
            repo=rc.repo,
            sha=r.head_sha,
            data={"run": r.id, "url": r.html_url},
            at=now,
        )
        res.actions.append(f"guard cancelled GHA run {r.id}")


def _event(
    store: Store,
    settings: Settings,
    kind: str,
    message: str,
    now,
    *,
    title: str,
    level: str = "info",
    repo: str | None = None,
    sha: str | None = None,
    data: dict | None = None,
) -> None:
    _check_lease(store)
    sent = notify.send(settings, notify.Notice(title=title, body=message, level=level))
    _check_lease(store)
    store.event(kind, message, repo=repo, sha=sha, at=now, data={**(data or {}), "notify": sent})


def _error(store: Store, settings: Settings, res: TickResult, msg: str, now, repo: str | None = None) -> None:
    """Log an actuation error once per 30 min per message (it repeats every tick)."""
    res.errors.append(msg)
    if store.recent_event("error", msg, timedelta(minutes=30)):
        return
    _event(store, settings, "error", msg, now, title="Outage watcher error", level="warn", repo=repo)

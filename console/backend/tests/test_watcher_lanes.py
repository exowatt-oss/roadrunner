"""Roadrunner-first watched repos (app.watcher.lanes) end to end: real ticks against native
Postgres with per-repo fake GitHub / Woodpecker. Skipped unless ROADRUNNER_TEST_DATABASE_URL is set.

    ROADRUNNER_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres uv run pytest -q
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

import pytest

from app.watcher import lanes
from app.watcher.rules import Run
from app.watcher.sources import GitHubError, MainHead, WoodpeckerError
from app.watcher.store import Store
from app.watcher.tick import run_tick
from tests.test_watcher_tick import BASE, MIN, T0, healthy, outage, settings
from tests.test_watcher_tick import dsn as dsn  # noqa: F401, pytest fixture

pytestmark = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")

SEC = timedelta(seconds=1)

GHA = "acme-org/gha-app"  # stays GitHub Actions-first
RF = "acme-org/rr-app"  # goes Roadrunner-first
WATCH = f"{GHA}=deploy-app.yml,{RF}=deploy-app.yml"
WF = "deploy-app.yml"


def sha(c: str) -> str:
    return c * 40


class RepoGH:
    """Per-repo fake GitHub (the App client surface the watcher uses), thread-safe."""

    def __init__(self):
        self.lock = threading.Lock()
        self.heads: dict[str, MainHead] = {}
        self.runs: dict[str, list[Run]] = {}
        self.status: dict[tuple[str, str], str] = {}
        self.wf: dict[tuple[str, str], str] = {}
        self.calls: list[str] = []
        self.dispatched: list[tuple[str, str, str]] = []
        self.reruns: list[tuple[str, int]] = []
        self.no_dispatch: set[str] = set()
        self.cancelled: list[int] = []
        self.renames: dict[str, str] = {}
        self.queued: list[Run] = []
        self.jobs: dict[int, int | Exception] = {}  # run id → jobs GitHub created (default 1)

    def _log(self, x):
        with self.lock:
            self.calls.append(x)

    def push(self, repo, s, msg="feat: x", files=("src/app.py",)):
        self.heads[repo] = MainHead(sha=s, message=msg, files=files)

    def main_shas(self, rcs):
        return {rc.repo: self.heads[rc.repo].sha for rc in rcs if rc.repo in self.heads}

    def main_head(self, rc):
        self._log(f"main_head {rc.repo}")
        return self.heads[rc.repo]

    def deploy_runs(self, rc):
        self._log(f"deploy_runs {rc.repo}")
        return sorted(self.runs.get(rc.repo, []), key=lambda r: r.created_at, reverse=True)

    def queued_runs(self, rc, hosted_check_after=None, max_age=None):
        return [r for r in self.queued if r.status == "queued"]

    def failsafe_state(self, rc, s):
        self._log(f"failsafe_state {rc.repo}")
        return self.status.get((rc.repo, s), "")

    def trigger_runs(self, rc, s):
        return []

    def run(self, rc, run_id):
        return next(r for r in self.runs.get(rc.repo, []) if r.id == run_id)

    def is_older(self, rc, a, b):
        return False

    def job_count(self, rc, run_id):
        self._log(f"jobs {rc.repo}:{run_id}")
        n = self.jobs.get(run_id, 1)
        if isinstance(n, Exception):
            raise n
        return n

    def cancel(self, rc, run_id):
        self.cancelled.append(run_id)

    def workflow_state(self, rc, wf):
        self._log(f"get {rc.repo}:{wf}")
        return self.wf.get((rc.repo, wf), "active")

    def set_workflow(self, rc, wf, enabled):
        self._log(f"{'enable' if enabled else 'disable'} {rc.repo}:{wf}")
        if self.wf.get((rc.repo, wf)) == "deleted":  # GitHub refuses to enable a deleted workflow
            raise GitHubError(f"PUT /repos/{rc.repo}/actions/workflows/{wf}/enable: HTTP 403")
        self.wf[(rc.repo, wf)] = "active" if enabled else "disabled_manually"

    def dispatch(self, rc, wf, ref):
        if self.wf.get((rc.repo, wf), "active") != "active":
            raise GitHubError(f"POST /repos/{rc.repo}/actions/workflows/{wf}/dispatches: HTTP 422")
        if rc.repo in self.no_dispatch:
            return False
        self.dispatched.append((rc.repo, wf, self.heads[rc.repo].sha))
        return True

    def rerun(self, rc, run_id):
        self.reruns.append((rc.repo, run_id))

    def close(self):
        pass


class RepoWP:
    def __init__(self):
        self.secret: dict[int, list[str]] = {}
        self.down = False
        self.busy: set[int] = set()
        self.ids = {GHA: 1, RF: 2}
        self.created: list[int] = []

    def repo_id(self, full):
        return self.ids[full]

    def set_secret(self, repo_id, value):
        self.secret.setdefault(repo_id, []).append(value)

    def last(self, repo):
        return (self.secret.get(self.ids[repo]) or [None])[-1]

    def agents(self):
        if self.down:
            raise WoodpeckerError("GET /agents: ConnectTimeout")
        return [{"id": 1, "name": "dagger-ci-201-1", "capacity": 5, "last_contact": 4_000_000_000}]

    def busy_agents(self):
        if self.down:
            raise WoodpeckerError("GET /queue/info: ConnectTimeout")
        return frozenset(self.busy)

    def pipelines(self, repo_id):
        return []

    def queue_running(self):
        return frozenset()

    def create_pipeline(self, repo_id, branch):
        self.created.append(repo_id)
        return 1

    def close(self):
        pass


def gha_run(i, s, at, status="completed", conclusion="success", event="push"):
    return Run(id=i, head_sha=s, status=status, conclusion=conclusion, created_at=at, event=event)


@pytest.fixture()
def env(dsn):  # noqa: F811
    s = settings(dsn, watch_repos=WATCH)
    store = Store(dsn)
    store.migrate()
    gh, wp = RepoGH(), RepoWP()
    gh.push(GHA, sha("1"))
    gh.push(RF, sha("a"))
    gh.runs[GHA] = [gha_run(1, sha("1"), T0 - MIN)]
    gh.runs[RF] = [gha_run(2, sha("a"), T0 - MIN)]
    return s, store, gh, wp


def tick(env, at: datetime, fetch=healthy):
    s, store, gh, wp = env
    return run_tick(s, store=store, gh=gh, wp=wp, now=at, status_fetcher=fetch)


def kinds(store, repo=None):
    return [e["kind"] for e in reversed(store.events(limit=500)) if repo is None or e["repo"] == repo]


def flip(store, at, mode=lanes.ROADRUNNER_FIRST):
    store.lane_set_mode(RF, mode, "alice@example.com", "canary", at)


def test_flip_pins_the_workflow_turns_the_switch_on_and_leaves_the_global_probe(env):
    s, store, gh, wp = env
    tick(env, T0)
    assert wp.last(RF) == "off" and (RF, WF) not in gh.wf
    flip(store, T0 + MIN)
    r = tick(env, T0 + MIN)
    assert not r.errors, r.errors
    assert wp.last(RF) == "on" and wp.last(GHA) == "off"
    assert gh.wf[(RF, WF)] == "disabled_manually"
    row = next(x for x in store.ledger() if x["repo"] == RF)
    assert (row["phase"], row["baseline_state"], row["disabled_by"]) == ("pinned", "active", "roadrunner_first")
    assert {"lane_mode", "lane_pinned", "lane_workflow_disabled"} <= set(kinds(store, RF))

    # A push Roadrunner deploys: no GitHub run ever, and the global probe does not care.
    gh.push(RF, sha("b"))
    for i in range(2, 15):
        if i == 4:
            gh.status[(RF, sha("b"))] = "success"
        r = tick(env, T0 + i * MIN)
        assert not r.bad and not r.errors
    lane = store.lane(RF)
    assert lane["fallback_since"] is None and lane["last_check"]["verdict"] == "deployed"
    assert gh.dispatched == [] and gh.wf[(RF, WF)] == "disabled_manually"
    assert "roadrunner_fallback" not in kinds(store)
    # Settled HEAD: later ticks read nothing per repo for it.
    gh.calls.clear()
    tick(env, T0 + 16 * MIN)
    assert not [c for c in gh.calls if RF in c]


def test_missing_deploy_falls_back_dispatches_once_and_resumes(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("c"))
    for i in range(1, 11):
        tick(env, T0 + i * MIN)
    assert gh.dispatched == [], "not before 10 min"
    tick(env, T0 + 11 * MIN)  # 10 min after first seen at T0+1
    lane = store.lane(RF)
    assert lane["fallback_sha"] == sha("c") and "no Roadrunner deploy" in lane["fallback_reason"]
    assert gh.wf[(RF, WF)] == "active"
    assert gh.dispatched == [], "never in the tick that enabled the workflow (GitHub ghost runs)"
    tick(env, T0 + 11 * MIN + 20 * SEC)
    assert gh.dispatched == [], "nor within ENABLE_SETTLE of it"
    tick(env, T0 + 12 * MIN)
    assert gh.dispatched == [(RF, WF, sha("c"))]
    assert kinds(store, RF).count("roadrunner_fallback") == 1
    # The dispatched run shows up and runs: never dispatched twice, no resume while active.
    gh.runs[RF].append(
        gha_run(3, sha("c"), T0 + 12 * MIN, status="in_progress", conclusion=None, event="workflow_dispatch")
    )
    for i in range(13, 30):
        tick(env, T0 + i * MIN)
    assert gh.dispatched == [(RF, WF, sha("c"))]
    assert gh.wf[(RF, WF)] == "active" and store.lane(RF)["fallback_since"] is not None
    gh.runs[RF][-1] = gha_run(3, sha("c"), T0 + 12 * MIN, event="workflow_dispatch")
    tick(env, T0 + 30 * MIN)
    lane = store.lane(RF)
    assert lane["fallback_since"] is None and lane["last_check"]["lane"] == "roadrunner"
    assert gh.wf[(RF, WF)] == "disabled_manually"
    assert kinds(store, RF).count("roadrunner_resumed") == 1


def test_failed_roadrunner_deploy_falls_back_at_once(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("d"))
    gh.status[(RF, sha("d"))] = "failure"
    tick(env, T0 + MIN)
    assert store.lane(RF)["fallback_since"] == T0 + MIN and gh.dispatched == []
    tick(env, T0 + 2 * MIN)
    assert gh.dispatched == [(RF, WF, sha("d"))]


def test_pending_roadrunner_deploy_is_not_doubled(env, monkeypatch):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("e"))
    gh.status[(RF, sha("e"))] = "pending"
    for i in range(1, 21):
        tick(env, T0 + i * MIN)
    assert gh.dispatched == [] and store.lane(RF)["fallback_since"] is None
    tick(env, T0 + 21 * MIN)  # old HEAD age cannot abandon unconfirmed deployment ownership
    assert gh.dispatched == [] and store.lane(RF)["fallback_since"] is None
    assert store.lane(RF)["last_check"]["verdict"] == "deploying"
    monkeypatch.setattr(wp, "pipelines", lambda rid: [{"commit": sha("e"), "status": "failure"}])
    tick(env, T0 + 22 * MIN)  # terminal owner confirmed: ordinary stuck fallback can proceed
    tick(env, T0 + 23 * MIN)
    assert gh.dispatched == [(RF, WF, sha("e"))]


def test_roadrunner_down_falls_back_every_repo_and_comes_back(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    wp.down = True
    for i in range(1, 6):  # bad since T0+1: 4 min 59 s is not 5 min
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is None, "debounce: not before 5 min of failed checks"
    tick(env, T0 + 6 * MIN)
    assert "roadrunner_down" in kinds(store), [e["message"] for e in store.events(limit=50) if e["kind"] == "error"]
    lane = store.lane(RF)
    assert gh.wf[(RF, WF)] == "active" and lane["fallback_since"] == T0 + 6 * MIN
    assert lane["fallback_cause"] == lanes.CAUSE_OUTAGE
    assert "roadrunner_outage_fallback" in kinds(store, RF) and "roadrunner_fallback" not in kinds(store, RF)
    assert gh.dispatched == [], "HEAD a was deployed before: nothing to dispatch"
    # A push while Roadrunner is down: GitHub's own push run deploys it (no dispatch needed).
    gh.push(RF, sha("f"))
    gh.runs[RF].append(gha_run(4, sha("f"), T0 + 7 * MIN))
    tick(env, T0 + 7 * MIN)
    tick(env, T0 + 9 * MIN)
    assert gh.dispatched == []
    wp.down = False
    for i in range(10, 27):  # up after 3 good checks (T0+12); sustained health: 15 min after that
        tick(env, T0 + i * MIN)
    assert "roadrunner_up" in kinds(store)
    assert store.lane(RF)["fallback_since"] is not None, "not before 15 min of sustained health"
    tick(env, T0 + 27 * MIN)
    assert store.lane(RF)["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"
    assert store.lane(RF)["fallback_cause"] is None


def test_flapping_roadrunner_never_fails_over(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    for i in range(1, 30):
        wp.down = i % 4 != 0  # one good check every 4 min: never 5 min of failures in a row
        tick(env, T0 + i * MIN)
    assert "roadrunner_down" not in kinds(store)
    assert store.lane(RF)["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"


def test_github_actions_outage_changes_nothing_for_roadrunner_first(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    for i in range(1, 5):
        r = tick(env, T0 + i * MIN, fetch=outage)
    assert r.tripped and r.effective
    assert wp.last(GHA) == "on" and wp.last(RF) == "on"
    assert gh.wf[(RF, WF)] == "disabled_manually"
    assert store.lane(RF)["fallback_since"] is None
    assert all(x["repo"] != RF or x["phase"] == "pinned" for x in store.ledger())
    assert wp.created == [], "no hand-off: both HEADs are deployed"


def test_switching_back_restores_exactly_and_turns_the_switch_off(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    assert gh.wf[(RF, WF)] == "disabled_manually"
    flip(store, T0 + MIN, lanes.GHA_FIRST)
    r = tick(env, T0 + MIN)
    assert gh.wf[(RF, WF)] == "active" and not r.errors
    row = next(x for x in store.ledger() if x["repo"] == RF)
    assert row["phase"] == "done" and row["restored_at"] is not None
    assert wp.last(RF) == "on", "still on while its workflow was being restored"
    tick(env, T0 + 2 * MIN)
    assert wp.last(RF) == "off"
    assert "lane_restored" in kinds(store, RF)


def test_switching_back_after_the_deploy_workflow_was_deleted_closes_the_ledger(env):
    # acme-org/demo-repo 2026-10-13: the repo deleted deploy-app.yml (it moved off the
    # platform), then switched back. Enabling a deleted workflow fails on GitHub; the restore
    # must close the ledger row instead of retrying (and erroring) on every tick.
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.wf[(RF, WF)] = "deleted"
    flip(store, T0 + MIN, lanes.GHA_FIRST)
    r = tick(env, T0 + MIN)
    assert not r.errors and gh.wf[(RF, WF)] == "deleted"
    row = next(x for x in store.ledger() if x["repo"] == RF)
    assert row["phase"] == "done" and row["state"] == "deleted"
    assert "lane_restored" in kinds(store, RF)
    r = tick(env, T0 + 2 * MIN)
    assert not r.errors and f"enable {RF}:{WF}" not in gh.calls


def test_a_workflow_disabled_by_a_human_before_is_never_enabled(env):
    s, store, gh, wp = env
    gh.wf[(RF, WF)] = "disabled_manually"
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("5"))
    for i in range(1, 13):
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is not None
    assert gh.wf[(RF, WF)] == "disabled_manually" and gh.dispatched == []
    flip(store, T0 + 13 * MIN, lanes.GHA_FIRST)
    tick(env, T0 + 13 * MIN)
    assert gh.wf[(RF, WF)] == "disabled_manually"


def test_failure_drill_turns_the_switch_off_and_the_fallback_deploys(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    store.lane_update(RF, drill_until=T0 + 40 * MIN, drill_by="alice@example.com")
    tick(env, T0 + MIN)
    assert wp.last(RF) == "off"
    gh.push(RF, sha("7"))
    for i in range(2, 14):
        tick(env, T0 + i * MIN)
    lane = store.lane(RF)
    assert "failure drill" in lane["fallback_reason"] and gh.dispatched == [(RF, WF, sha("7"))]
    gh.runs[RF].append(gha_run(5, sha("7"), T0 + 13 * MIN, event="workflow_dispatch"))
    for i in range(14, 40):
        tick(env, T0 + i * MIN)
    assert store.lane(RF)["fallback_since"] is not None, "the drill holds the fallback"
    tick(env, T0 + 41 * MIN)
    assert wp.last(RF) == "on"
    assert store.lane(RF)["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"


def test_three_fallbacks_in_a_day_hold_the_repo_on_github_actions(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    t = T0
    for n, c in enumerate("bcd", start=1):
        gh.push(RF, sha(c))
        t += MIN
        tick(env, t)
        t += 11 * MIN
        tick(env, t)  # fallback n
        gh.runs[RF].append(gha_run(10 + n, sha(c), t, event="workflow_dispatch"))
        t += 16 * MIN
        tick(env, t)
    lane = store.lane(RF)
    assert kinds(store, RF).count("roadrunner_fallback") == 3
    assert kinds(store, RF).count("roadrunner_resumed") == 2
    assert lane["held"] and lane["fallback_since"] is not None and gh.wf[(RF, WF)] == "active"
    flip(store, t + MIN)  # re-arm
    tick(env, t + MIN)
    assert store.lane(RF)["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"


def test_no_workflow_dispatch_trigger_never_reruns_an_older_commit(env):
    s, store, gh, wp = env
    gh.no_dispatch.add(RF)
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("8"))
    for i in range(1, 12):
        tick(env, T0 + i * MIN)
    assert gh.reruns == []
    assert "lane_gha_dispatched" not in kinds(store, RF)
    assert store.lane(RF)["fallback_sha"] == sha("8")


def test_a_human_re_enabling_the_workflow_is_reverted_and_logged(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.wf[(RF, WF)] = "active"  # someone clicked "Enable workflow"
    tick(env, T0 + 5 * MIN)
    assert gh.wf[(RF, WF)] == "active", "re-checked every 10 min, not every tick"
    tick(env, T0 + 11 * MIN)
    assert gh.wf[(RF, WF)] == "disabled_manually"
    ev = next(
        e for e in store.events(limit=100) if e["kind"] == "lane_workflow_disabled" and "was active" in e["message"]
    )
    assert ev["repo"] == RF


def test_pin_during_an_outage_drill_keeps_the_active_baseline(env):
    s, store, gh, wp = env
    store.set_mode("force_on_outage", "alice@example.com", "drill", T0 - MIN)
    tick(env, T0)
    assert gh.wf[(RF, WF)] == "disabled_manually"  # the outage drill disabled it
    flip(store, T0 + MIN)
    tick(env, T0 + MIN)
    row = next(x for x in store.ledger() if x["repo"] == RF)
    assert (row["phase"], row["baseline_state"]) == ("pinned", "active")
    store.set_mode("auto", "alice@example.com", "done", T0 + 2 * MIN)
    for i in range(2, 5):
        tick(env, T0 + i * MIN)
    assert gh.wf[(GHA, WF)] == "active", "the outage ledger restored the GitHub Actions-first repo"
    assert gh.wf[(RF, WF)] == "disabled_manually", "…and left the Roadrunner-first one alone"
    flip(store, T0 + 5 * MIN, lanes.GHA_FIRST)
    tick(env, T0 + 5 * MIN)
    assert gh.wf[(RF, WF)] == "active"


def test_health_hysteresis_and_engine_probe():
    class S:
        engine_hosts = "VM 201=198.51.100.1"
        roadrunner_down_samples = 3
        roadrunner_up_samples = 3

    import httpx

    def handler(req):
        return httpx.Response(200, text='node_systemd_unit_state{name="dagger-engine.service",state="active"} 0\n')

    wp = RepoWP()
    ok, detail = lanes.probe(S, wp, T0, http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert ok is False and "no Dagger engine up" in detail

    def up(req):
        return httpx.Response(200, text='node_systemd_unit_state{name="dagger-engine.service",state="active"} 1\n')

    ok, detail = lanes.probe(S, wp, T0, http=httpx.Client(transport=httpx.MockTransport(up)))
    assert ok is True and "1 of 1 Dagger engines up" in detail
    wp.down = True
    assert lanes.probe(S, wp, T0)[0] is False
    stale = RepoWP()
    stale.agents = lambda: [{"id": 7, "capacity": 5, "last_contact": int((T0 - timedelta(minutes=5)).timestamp())}]
    assert lanes.probe(S, stale, T0) == (False, "no Woodpecker agent online (1 registered)")
    stale.busy = {7}  # every slot busy: it stopped polling, but it is working
    assert lanes.probe(S, stale, T0, http=httpx.Client(transport=httpx.MockTransport(up)))[0] is True
    # a dedicated agent (required label, e.g. the macOS one) never counts as lane capacity
    mac = RepoWP()
    mac.agents = lambda: [
        {"id": 7, "capacity": 3, "last_contact": int((T0 - timedelta(minutes=5)).timestamp())},
        {"id": 37, "capacity": 1, "last_contact": int(T0.timestamp()), "custom_labels": {"!tier": "macos"}},
    ]
    assert lanes.probe(S, mac, T0) == (False, "no Woodpecker agent online (1 registered)")

    # health=0 (a shared host's engine VM): never read, never keeps Roadrunner "up".
    class Shared:
        engine_hosts = "VM 201=198.51.100.1,Shared host=198.51.100.19:9101;agents=dagger-ci-shared-;health=0"

    def only_shared_up(req):
        state = 1 if req.url.host == "198.51.100.19" else 0
        unit = '{name="dagger-engine.service",state="active"}'
        return httpx.Response(200, text=f"node_systemd_unit_state{unit} {state}\n")

    ok, detail = lanes.probe(Shared, RepoWP(), T0, http=httpx.Client(transport=httpx.MockTransport(only_shared_up)))
    assert ok is False and "no Dagger engine up (VM 201: engine not active)" in detail
    ok, detail = lanes.probe(Shared, RepoWP(), T0, http=httpx.Client(transport=httpx.MockTransport(up)))
    assert ok is True and "1 of 1 Dagger engines up" in detail


def test_a_push_the_deploy_ignores_never_falls_back(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("6"), msg="docs: readme", files=("README.md", "docs/x.md"))
    for i in range(1, 16):
        tick(env, T0 + i * MIN)
    lane = store.lane(RF)
    assert lane["fallback_since"] is None and lane["last_check"]["verdict"] == "skipped"
    assert gh.dispatched == []


def test_paths_allow_list_lane_on_a_branch_override(dsn):  # noqa: F811
    """MechSim shape: deploy-app.yml has an on.push.paths allow-list and deploys dev."""
    s = settings(
        dsn,
        watch_repos=f"{GHA}=deploy-app.yml,{RF}=deploy-app.yml;paths=app/**|pyproject.toml",
        watch_branch_overrides=f"{RF}=dev",
    )
    store = Store(dsn)
    store.migrate()
    gh, wp = RepoGH(), RepoWP()
    gh.push(GHA, sha("1"))
    gh.push(RF, sha("a"))
    gh.runs[GHA] = [gha_run(1, sha("1"), T0 - MIN)]
    gh.runs[RF] = [gha_run(2, sha("a"), T0 - MIN)]
    env = (s, store, gh, wp)
    flip(store, T0)
    assert not tick(env, T0).errors
    assert wp.last(RF) == "on" and gh.wf[(RF, WF)] == "disabled_manually"
    # Outside the allow-list (README, tests, CI config): GitHub would not deploy either.
    gh.push(RF, sha("6"), msg="test: more", files=("README.md", "tests/test_a.py", ".github/workflows/ci.yml"))
    for i in range(1, 16):
        tick(env, T0 + i * MIN)
    lane = store.lane(RF)
    assert lane["fallback_since"] is None and lane["last_check"]["verdict"] == "skipped"
    assert gh.dispatched == []
    # One allow-listed file and no Roadrunner deploy: the fallback dispatches on dev.
    gh.push(RF, sha("7"), files=("tests/test_a.py", "app/main.py"))
    for i in range(16, 40):
        tick(env, T0 + i * MIN)
    lane = store.lane(RF)
    assert lane["fallback_since"] is not None and lane["fallback_sha"] == sha("7")
    assert gh.wf[(RF, WF)] == "active" and gh.dispatched == [(RF, WF, sha("7"))]
    dispatched = [e for e in store.events(limit=500) if e["kind"] == "lane_gha_dispatched"]
    assert dispatched and dispatched[0]["data"]["ref"] == "dev"


def test_ambiguous_watched_dispatch_claim_survives_invisible_run(env, monkeypatch):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("d"))
    gh.status[(RF, sha("d"))] = "failure"
    sends = []

    def remote_accepted_then_timeout(rc, wf, branch):
        sends.append((rc.repo, wf, branch))
        raise GitHubError("POST accepted but response timed out")

    monkeypatch.setattr(gh, "dispatch", remote_accepted_then_timeout)
    tick(env, T0 + MIN)  # enables the workflow; dispatches next tick
    tick(env, T0 + 2 * MIN)
    assert len(sends) == 1
    assert store.count_events("lane_gha_dispatch_requested", RF, sha("d")) == 1
    assert store.count_events("lane_gha_dispatched", RF, sha("d")) == 0
    tick(env, T0 + 3 * MIN)  # no visible run yet: atomic claim still forbids duplicate send
    assert len(sends) == 1
    gh.runs[RF].insert(
        0, gha_run(99, sha("d"), T0 + 2 * MIN, status="queued", conclusion=None, event="workflow_dispatch")
    )
    tick(env, T0 + 4 * MIN)
    assert len(sends) == 1
    observed = next(e for e in store.events() if e["kind"] == "lane_gha_dispatch_observed")
    assert observed["data"]["run"] == 99 and observed["data"]["run_sha"] == sha("d")


def _fallback_dispatched(env, s_: str) -> None:
    """HEAD s_ fails on Roadrunner at T0+1; the fallback enables the workflow then and
    dispatches at T0+2; the dispatched run (id 7) sits in GitHub's queue."""
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, s_)
    gh.status[(RF, s_)] = "failure"
    tick(env, T0 + MIN)
    tick(env, T0 + 2 * MIN)
    assert gh.dispatched == [(RF, WF, s_)]
    gh.runs[RF].append(gha_run(7, s_, T0 + 2 * MIN, status="queued", conclusion=None, event="workflow_dispatch"))


def _deployed_push(env, s_: str, at: datetime, run_id: int) -> None:
    s, store, gh, wp = env
    gh.push(RF, s_)
    gh.runs[RF].append(gha_run(run_id, s_, at))


def test_ghost_run_gets_one_redispatch_and_never_blocks_resume(env):
    s, store, gh, wp = env
    _fallback_dispatched(env, sha("g"))
    gh.jobs[7] = 0  # GitHub never gives the run a job (dispatched seconds after the enable)
    for i in range(3, 17):  # queued < 15 min: still an active run
        tick(env, T0 + i * MIN)
    assert gh.dispatched == [(RF, WF, sha("g"))]
    assert f"jobs {RF}:7" not in gh.calls, "a young queued run's jobs are never read"
    tick(env, T0 + 17 * MIN)  # 15 min queued, 0 jobs: a ghost → one more send
    assert gh.dispatched == [(RF, WF, sha("g"))] * 2
    ev = next(e for e in store.events(limit=50) if e["kind"] == "lane_gha_dispatched")
    assert ev["data"]["retry"] is True and "never got a job" in ev["message"]
    gh.runs[RF].append(gha_run(8, sha("g"), T0 + 17 * MIN, status="queued", conclusion=None, event="workflow_dispatch"))
    gh.jobs[8] = 0
    for i in range(18, 40):  # the retry is a ghost too: never a third send
        tick(env, T0 + i * MIN)
    assert len(gh.dispatched) == 2
    observed = [e["data"]["run"] for e in store.events(limit=500) if e["kind"] == "lane_gha_dispatch_observed"]
    assert sorted(observed) == [7, 8], "the retry is reconciled on its own"
    # A later push deploys through GitHub Actions; the ghosts do not keep the lane in fallback.
    _deployed_push(env, sha("h"), T0 + 40 * MIN, 9)
    tick(env, T0 + 40 * MIN)
    lane = store.lane(RF)
    assert lane["fallback_since"] is None and gh.wf[(RF, WF)] == "disabled_manually"
    assert kinds(store, RF).count("roadrunner_resumed") == 1


@pytest.mark.parametrize("jobs", [1, GitHubError("GET jobs: HTTP 502")], ids=["queued-with-a-job", "jobs-unreadable"])
def test_queued_run_that_is_not_a_proven_ghost_still_blocks(env, jobs):
    s, store, gh, wp = env
    _fallback_dispatched(env, sha("g"))
    gh.jobs[7] = jobs
    for i in range(3, 25):
        tick(env, T0 + i * MIN)
    assert gh.dispatched == [(RF, WF, sha("g"))], "no re-dispatch"
    _deployed_push(env, sha("h"), T0 + 25 * MIN, 9)
    tick(env, T0 + 25 * MIN)
    assert store.lane(RF)["fallback_since"] is not None, "the queued run still blocks the resume"


def test_young_queued_run_blocks_resume_until_it_is_a_ghost(env):
    s, store, gh, wp = env
    _fallback_dispatched(env, sha("g"))
    gh.runs[RF][-1] = gha_run(7, sha("g"), T0 + 20 * MIN, status="queued", conclusion=None, event="workflow_dispatch")
    gh.jobs[7] = 0
    _deployed_push(env, sha("h"), T0 + 25 * MIN, 9)
    tick(env, T0 + 25 * MIN)
    assert store.lane(RF)["fallback_since"] is not None, "queued 5 min: not a ghost yet"
    tick(env, T0 + 35 * MIN)
    assert store.lane(RF)["fallback_since"] is None


def test_ghost_retry_is_once_per_claim_even_when_sends_are_ambiguous(env, monkeypatch):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("g"))
    gh.status[(RF, sha("g"))] = "failure"
    sends = []

    def accepted_then_timeout(rc, wf, branch):
        sends.append(branch)
        raise GitHubError("POST accepted but response timed out")

    monkeypatch.setattr(gh, "dispatch", accepted_then_timeout)
    tick(env, T0 + MIN)
    tick(env, T0 + 2 * MIN)
    assert len(sends) == 1 and store.count_events("lane_gha_dispatched", RF, sha("g")) == 0
    gh.runs[RF].append(gha_run(7, sha("g"), T0 + 2 * MIN, status="queued", conclusion=None, event="workflow_dispatch"))
    gh.jobs[7] = 0
    for i in range(3, 18):
        tick(env, T0 + i * MIN)
    assert len(sends) == 2, "the held claim is retried once its run is a ghost"
    gh.runs[RF].append(gha_run(8, sha("g"), T0 + 17 * MIN, status="queued", conclusion=None, event="workflow_dispatch"))
    gh.jobs[8] = 0
    for i in range(18, 50):
        tick(env, T0 + i * MIN)
    assert len(sends) == 2, "never a third send, though no lane_gha_dispatched was recorded"


def test_an_older_ghost_never_consumes_the_watchers_fresh_claim(env):
    s, store, gh, wp = env
    flip(store, T0)
    tick(env, T0)
    gh.push(RF, sha("g"))
    gh.status[(RF, sha("g"))] = "failure"
    # A human dispatch for HEAD that GitHub never gave a job, from before the watcher's claim.
    gh.runs[RF].append(gha_run(6, sha("g"), T0 - 20 * MIN, status="queued", conclusion=None, event="workflow_dispatch"))
    gh.jobs[6] = 0
    tick(env, T0 + MIN)
    tick(env, T0 + 2 * MIN)
    assert gh.dispatched == [(RF, WF, sha("g"))], "the older ghost does not suppress the fallback send"
    for i in range(3, 12):  # the watcher's own run is not visible yet
        tick(env, T0 + i * MIN)
    assert len(gh.dispatched) == 1, "the older ghost is not the watcher's run: no retry"

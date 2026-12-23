"""End-to-end watcher ticks against a real (native, local) Postgres and fake
GitHub / Woodpecker / githubstatus.com. Skipped unless ROADRUNNER_TEST_DATABASE_URL
points at a Postgres server we may create a throwaway database on, e.g.

    ROADRUNNER_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres uv run pytest -q

Never Docker: use the native server.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.config import Settings
from app.watcher import notify
from app.watcher.rules import Incident, Run, StatusView
from app.watcher.sources import GitHubError, MainHead
from app.watcher.store import Store
from app.watcher.tick import run_tick

BASE = os.environ.get("ROADRUNNER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")

REPO = "acme-apps/web-app"
HEAD = "f" * 40
T0 = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
SEC = timedelta(seconds=1)


@pytest.fixture()
def dsn():
    name = f"rr_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = BASE.rsplit("/", 1)[0] + "/" + name
    yield url
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


class FakeGH:
    def __init__(self):
        self.head = MainHead(sha=HEAD, message="feat: x", files=("src/App.tsx",))
        self.runs: list[Run] = []
        self.queued: list[Run] = []
        self.status: dict[str, str] = {}
        self.cancelled: list[int] = []
        self.older: set[tuple[str, str]] = set()
        self.calls: list[str] = []
        self.renames: dict[str, str] = {}
        # Deploy-workflow ledger: (repo, workflow) → GitHub state; writes logged separately.
        self.wf_state: dict[tuple[str, str], str] = {}
        self.wf_calls: list[str] = []
        self.wf_fail: set[str] = set()  # "enable"/"disable" fail while listed

    def main_shas(self, rcs):
        self.calls.append("main_shas")
        return {rc.repo: self.head.sha for rc in rcs}

    def main_head(self, rc):
        self.calls.append("main_head")
        return self.head

    def deploy_runs(self, rc):
        self.calls.append("deploy_runs")
        return list(self.runs)

    def queued_runs(self, rc, hosted_check_after=None, max_age=None):
        return [r for r in self.queued if r.status == "queued"]

    def run(self, rc, run_id):
        return next(r for r in self.runs if r.id == run_id)

    def failsafe_state(self, rc, sha):
        self.calls.append("failsafe_state")
        return self.status.get(sha, "")

    def is_older(self, rc, sha, than):
        return (sha, than) in self.older

    def cancel(self, rc, run_id):
        self.cancelled.append(run_id)
        self.runs = [
            Run(**{**r.__dict__, "status": "completed", "conclusion": "cancelled"}) if r.id == run_id else r
            for r in self.runs
        ]

    def workflow_state(self, rc, wf):
        self.wf_calls.append(f"get {rc.repo}:{wf}")
        return self.wf_state.get((rc.repo, wf), "active")

    def set_workflow(self, rc, wf, enabled):
        op = "enable" if enabled else "disable"
        self.wf_calls.append(f"{op} {rc.repo}:{wf}")
        if op in self.wf_fail:
            raise GitHubError(f"PUT /repos/{rc.repo}/actions/workflows/{wf}/{op}: HTTP 502")
        self.wf_state[(rc.repo, wf)] = "active" if enabled else "disabled_manually"

    def close(self):
        pass


class FakeWP:
    def __init__(self):
        self.secret: list[str] = []
        self.created: list[str] = []
        self.pipes: list[dict] = []
        self.details: dict[int, dict] = {}
        self.assigned: set[str] = set()

    def repo_id(self, full):
        return 1

    def set_secret(self, repo_id, value):
        self.secret.append(value)

    def pipelines(self, repo_id):
        return list(self.pipes)

    def pipeline(self, repo_id, number):
        return self.details[number]

    def queue_running(self):
        return frozenset(self.assigned)

    def busy_agents(self):
        return frozenset()

    def agents(self):
        # Roadrunner health (app.watcher.lanes.probe): one agent, always in contact.
        import time as _t

        return [{"id": 1, "name": "dagger-ci-201-1", "capacity": 5, "last_contact": int(_t.time()) + 10**9}]

    def create_pipeline(self, repo_id, branch):
        self.created.append(branch)
        self.pipes.append({"commit": HEAD, "status": "pending", "number": 100 + len(self.created)})
        return 100 + len(self.created)

    def close(self):
        pass


def healthy(_url):
    return StatusView(actions_component="operational")


def outage(_url):
    inc = Incident(id="i1", name="Incident with Actions", status="investigating", components=("Actions",))
    return StatusView(actions_component="major_outage", incidents=(inc,))


def settings(dsn, **kw) -> Settings:
    base = dict(
        database_url=dsn,
        watch_actuate=True,
        environment="development",
        app_env="local",
        watch_repos=f"{REPO}=ecr-image.yml",
    )
    return Settings(**{**base, **kw})


def ticks(s, store, gh, wp, fetch, start, n):
    out = []
    for i in range(n):
        out.append(run_tick(s, store=store, gh=gh, wp=wp, now=start + i * MIN, status_fetcher=fetch))
    return out


def kinds(store):
    return [e["kind"] for e in reversed(store.events(limit=500))]


def run_(i, sha=HEAD, status="completed", conclusion="success", created=T0, attempt=1, event="push"):
    return Run(
        id=i, head_sha=sha, status=status, conclusion=conclusion, created_at=created, run_attempt=attempt, event=event
    )


def test_outage_trip_handoff_clear_and_guard(dsn):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    # HEAD's GitHub deploy run sits in the queue; it is "stuck" (>= 15 min) from T0+1.
    gh.runs = [run_(1, status="queued", conclusion=None, created=T0 - 14 * MIN)]
    gh.queued = list(gh.runs)

    r = ticks(s, store, gh, wp, healthy, T0 - 3 * MIN, 1)
    assert wp.secret == ["off"]  # first tick asserts the default
    # Stuck queue alone is a bad sample too (probe), so the outage trips on the 3rd bad sample.
    r = ticks(s, store, gh, wp, outage, T0, 3)
    assert [x.event for x in r] == [None, None, "trip"] and r[-1].effective
    assert wp.secret[-1] == "on"
    assert gh.cancelled == [1]  # stuck queued deploy run cancelled...
    assert wp.created == ["main"]  # ...and HEAD handed to Woodpecker
    # Next tick: pipeline pending → no duplicate trigger, no further cancels.
    ticks(s, store, gh, wp, outage, T0 + 3 * MIN, 2)
    assert wp.created == ["main"] and gh.cancelled == [1]

    # Woodpecker deploys HEAD (interlock posts ci/failsafe-deploy success).
    gh.status[HEAD] = "success"
    wp.pipes = [{"commit": HEAD, "status": "success"}]
    ticks(s, store, gh, wp, outage, T0 + 5 * MIN, 1)
    assert "failsafe_deployed" in kinds(store)

    # GitHub recovers: 15 healthy minutes to clear.
    gh.queued = []
    r = ticks(s, store, gh, wp, healthy, T0 + 6 * MIN, 16)
    assert [x.event for x in r].count("clear") == 1 and r[-1].effective is False
    assert wp.secret[-1] == "off"
    # A delayed GitHub Actions push run for the failsafe-deployed commit shows up → guard cancels it.
    gh.runs.append(run_(2, status="queued", conclusion=None, created=T0 + 22 * MIN))
    gh.runs.append(run_(3, status="queued", conclusion=None, created=T0 + 22 * MIN, attempt=2))  # human re-run
    ticks(s, store, gh, wp, healthy, T0 + 23 * MIN, 1)
    assert gh.cancelled == [1, 2]
    seq = kinds(store)
    for k in (
        "trip",
        "failsafe_on",
        "gha_cancelled",
        "pipeline_created",
        "failsafe_deployed",
        "clear",
        "failsafe_off",
        "guard_cancelled",
    ):
        assert k in seq, (k, seq)


def test_in_progress_github_run_is_never_cancelled(dsn):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1, status="in_progress", conclusion=None, created=T0 - 40 * MIN)]
    ticks(s, store, gh, wp, outage, T0, 5)
    assert gh.cancelled == [] and wp.created == []


def test_missing_run_probe_trips_like_the_drill(dsn):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1, sha="e" * 40)]  # older commit deployed; HEAD has no ecr-image run (workflow disabled)
    r = ticks(s, store, gh, wp, healthy, T0, 14)
    assert [x.event for x in r].index("trip") == 12  # bad from minute 10, trips on the 3rd bad sample
    assert wp.secret[-1] == "on" and wp.created == ["main"]
    # Woodpecker deploys HEAD; GitHub never back-fills the run → probe is satisfied, 15 min later it clears.
    gh.status[HEAD] = "success"
    r = ticks(s, store, gh, wp, healthy, T0 + 14 * MIN, 16)
    assert [x.event for x in r].count("clear") == 1 and wp.secret[-1] == "off" and wp.created == ["main"]


def _failed_deploy(number: int, log: str) -> dict:
    return {
        "number": number,
        "status": "failure",
        "workflows": [
            {"name": "ci", "state": "success", "children": [{"id": 1, "name": "syntax", "state": "success"}]},
            {
                "name": "deploy",
                "state": "failure",
                "children": [{"id": 7, "name": "failsafe-deploy", "state": "failure"}],
            },
        ],
        "_log": log,
    }


@pytest.mark.parametrize(
    ("log", "retried"),
    [
        ("! Container not found for app 'surrogate'. Run the first-deploy workflow to provision it", False),
        ("Error: deploy-api: HTTP 502", True),
    ],
)
def test_container_not_found_is_never_retried(dsn, monkeypatch, log, retried):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1, sha="e" * 40)]
    store.set_mode("force_on", "alice@example.com", "drill", T0)
    ticks(s, store, gh, wp, healthy, T0, 1)
    assert wp.created == ["main"]
    # The failsafe pipeline fails: the app's container is gone (or a transient error).
    gh.status[HEAD] = "failure"
    wp.pipes = [{"commit": HEAD, "status": "failure", "number": 101}]
    wp.details[101] = _failed_deploy(101, log)
    monkeypatch.setattr(wp, "step_log", lambda rid, n, step: wp.details[n]["_log"].splitlines(), raising=False)
    ticks(s, store, gh, wp, healthy, T0 + 21 * MIN, 3)  # past retrigger_after
    if retried:
        assert wp.created == ["main", "main"] and "failsafe_not_retryable" not in kinds(store)
    else:
        assert wp.created == ["main"]
        ev = [e for e in store.events(limit=50) if e["kind"] == "failsafe_not_retryable"]
        assert len(ev) == 1 and "container does not exist" in ev[0]["message"]
        ticks(s, store, gh, wp, healthy, T0 + 50 * MIN, 2)
        assert wp.created == ["main"]  # still never retried, the event logged once


def test_override_is_audited_and_wins(dsn):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1)]  # HEAD already deployed by GitHub Actions
    store.set_mode("force_on", "alice@example.com", "drill", T0)
    r = ticks(s, store, gh, wp, healthy, T0, 1)
    assert r[0].effective and wp.secret == ["on"] and wp.created == []  # deployed by GHA → nothing to hand off
    ev = store.events(limit=10)
    assert any(e["kind"] == "override" and e["actor"] == "alice@example.com" for e in ev)
    store.set_mode("force_off", "alice@example.com", "drill done", T0 + MIN)
    r = ticks(s, store, gh, wp, outage, T0 + MIN, 4)
    assert not any(x.effective for x in r) and wp.secret[-1] == "off"
    assert all(x.tripped is not None for x in r)  # auto state still tracked under the override


def test_back_to_auto_is_attributed_and_never_stamped_before_the_override(dsn):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1)]
    store.set_mode("force_on", "alice@example.com", "drill", T0)
    ticks(s, store, gh, wp, healthy, T0, 1)
    # The override lands while a tick that started earlier is still sampling.
    store.set_mode("auto", "alice@example.com", "drill done", T0 + 2 * MIN + 30 * SEC)
    run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 2 * MIN, status_fetcher=healthy)
    off = next(e for e in store.events(limit=10) if e["kind"] == "failsafe_off")
    assert off["at"] >= T0 + 2 * MIN + 30 * SEC
    assert "back to auto by alice@example.com; watcher not tripped" in off["message"]


def test_observe_only_never_actuates(dsn):
    s = settings(dsn, watch_actuate=False)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1, status="queued", conclusion=None, created=T0 - 30 * MIN)]
    ticks(s, store, gh, wp, outage, T0, 4)
    assert wp.secret == [] and wp.created == [] and gh.cancelled == []
    assert "trip" in kinds(store)


def test_lease_makes_ticks_single(dsn):
    s = settings(dsn)
    a, b = Store(dsn), Store(dsn)
    a.migrate()
    assert a.acquire_lease()
    r = run_tick(s, store=b, gh=FakeGH(), wp=FakeWP(), now=T0, status_fetcher=healthy)
    assert r.ran is False
    a.release_lease()
    assert run_tick(s, store=b, gh=FakeGH(), wp=FakeWP(), now=T0, status_fetcher=healthy).ran


def test_slack_dry_run_never_sends(dsn, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not send")

    monkeypatch.setattr(notify.httpx, "post", boom)
    s = settings(dsn, slack_enabled=True, slack_dry_run=True, slack_channel="#ci-alerts", slack_bot_token="xoxb-test")
    assert notify.mode(s) == "dry_run"
    store = Store(dsn)
    store.migrate()
    ticks(s, store, FakeGH(), FakeWP(), outage, T0, 3)
    trip = next(e for e in store.events(limit=50) if e["kind"] == "trip")
    assert trip["data"]["notify"]["mode"] == "dry_run" and "outage" in trip["data"]["notify"]["text"].lower()
    assert notify.mode(settings(dsn)) == "disabled"  # default: off


def _running(number: int, deploy_started: datetime, deploy_step_started: bool = False) -> dict:
    """A push pipeline whose ci succeeded and whose deploy workflow an agent accepted."""
    t = int(deploy_started.timestamp())
    return {
        "number": number,
        "status": "running",
        "workflows": [
            {"name": "ci", "state": "success", "started": t - 300, "finished": t, "children": [{"started": t - 299}]},
            {
                "name": "deploy",
                "state": "running",
                "started": t,
                "children": [{"name": "clone", "started": t + 2 if deploy_step_started else None}],
            },
        ],
    }


def test_lost_deploy_workflow_is_handed_over_again_never_cancelled(dsn):
    """pcu-platform #6: ci green, deploy accepted by an agent but never started.
    During an outage the watcher creates a new pipeline after 5 min, once per
    stall, never cancelling the old one, capped per commit."""
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    # The merge's own push pipeline (#50): its deploy workflow got lost at T0.
    wp.pipes = [{"commit": HEAD, "status": "running", "number": 50}]
    wp.details[50] = _running(50, T0)
    r = ticks(s, store, gh, wp, outage, T0, 3)
    assert r[-1].effective and wp.created == []  # tripped; #50 lost only 2 min ago
    ticks(s, store, gh, wp, outage, T0 + 3 * MIN, 2)  # 3–4 min: still waiting
    assert wp.created == []
    ticks(s, store, gh, wp, outage, T0 + 5 * MIN, 1)
    assert wp.created == ["main"]  # re-triggered, #50 left alone
    ev = [e for e in store.events(limit=50) if e["kind"] == "pipeline_created"]
    assert "#50 deploy accepted by an agent but not started after 5 min" in ev[0]["message"]
    # The new pipeline (#101, pending → queued) is progressing: no more triggers.
    ticks(s, store, gh, wp, outage, T0 + 6 * MIN, 3)
    assert wp.created == ["main"]
    # #101 gets lost the same way: after another 5 min, one more re-trigger.
    wp.pipes[-1]["status"] = "running"
    wp.details[101] = _running(101, T0 + 6 * MIN)
    ticks(s, store, gh, wp, outage, T0 + 9 * MIN, 1)
    assert wp.created == ["main"]
    ticks(s, store, gh, wp, outage, T0 + 11 * MIN, 1)
    assert wp.created == ["main", "main"]
    # A deploy whose clone started is slow, not lost: nothing happens.
    wp.pipes[-1]["status"] = "running"
    wp.details[102] = _running(102, T0 + 11 * MIN, deploy_step_started=True)
    ticks(s, store, gh, wp, outage, T0 + 30 * MIN, 1)
    assert wp.created == ["main", "main"]
    # Cap: at most 4 pipelines per commit.
    for i, n in enumerate((102, 103, 104)):
        wp.pipes[-1]["status"] = "running"
        wp.details[n] = _running(n, T0 + (40 + 10 * i) * MIN)
        ticks(s, store, gh, wp, outage, T0 + (46 + 10 * i) * MIN, 1)
    assert len(wp.created) == 4
    assert any("not retrying" in e["message"] for e in store.events(limit=100) if e["kind"] == "error")
    # Interlock posted ci/failsafe-deploy success: HEAD is deployed, nothing more to hand over.
    gh.status[HEAD] = "success"
    ticks(s, store, gh, wp, outage, T0 + 80 * MIN, 1)
    assert len(wp.created) == 4 and gh.cancelled == []


def test_stall_retrigger_only_while_failsafe_is_on(dsn):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1, status="completed", conclusion="success")]  # GitHub deployed HEAD
    wp.pipes = [{"commit": HEAD, "status": "running", "number": 50}]
    wp.details[50] = _running(50, T0 - 30 * MIN)
    ticks(s, store, gh, wp, healthy, T0, 3)
    assert wp.created == []


def test_deploy_stuck_in_init_before_running_is_handed_over_again(dsn):
    """Live repro: deploy still `pending` in the DB, but the queue has it on an agent."""
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    t = int(T0.timestamp())
    wp.pipes = [{"commit": HEAD, "status": "running", "number": 17}]
    wp.details[17] = {
        "number": 17,
        "status": "running",
        "started": t - 60,
        "workflows": [
            {
                "id": 263,
                "name": "ci",
                "state": "success",
                "started": t - 60,
                "finished": t,
                "children": [{"started": t - 59}],
            },
            {"id": 264, "name": "deploy", "state": "pending", "started": None, "children": [{"started": None}]},
        ],
    }
    ticks(s, store, gh, wp, outage, T0, 5)  # tripped at T0+2; deploy pending 0–4 min
    assert wp.created == []
    wp.assigned = {"264"}
    ticks(s, store, gh, wp, outage, T0 + 5 * MIN, 1)
    assert wp.created == ["main"]
    wp.assigned = set()
    wp.pipes[-1]["status"] = "running"
    wp.details[101] = {
        "number": 101,
        "status": "running",
        "workflows": [
            {"id": 300, "name": "ci", "state": "running", "started": t + 330, "children": [{"started": t + 331}]},
        ],
    }
    ticks(s, store, gh, wp, outage, T0 + 6 * MIN, 5)  # the new pipeline progresses: nothing more
    assert wp.created == ["main"] and gh.cancelled == []


def test_settled_head_is_sampled_light_while_the_lane_is_off(dsn):
    """GitHub API budget (2026-10-07, ~76 watched repos on one 15k/h installation): once
    HEAD's deploy run (or the failsafe deploy) was seen, an off-lane tick reads only the
    sha (GraphQL, all repos at once) and the stuck queue; a new HEAD gets the full read."""
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1)]
    ticks(s, store, gh, wp, healthy, T0, 1)
    assert gh.calls == ["main_shas", "main_head", "deploy_runs"]
    gh.calls.clear()
    r = ticks(s, store, gh, wp, healthy, T0 + MIN, 3)
    assert gh.calls == ["main_shas"] * 3, "settled HEAD: no commit, run or status reads"
    assert not r[-1].bad
    assert store.latest_sample()["signals"][2]["detail"] == "every main HEAD has its deploy run"

    # A push: the new HEAD is read in full until its deploy run shows up.
    new = "a" * 40
    gh.head = MainHead(sha=new, message="feat: y", files=("src/x.py",))
    gh.calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + 4 * MIN, 2)
    assert gh.calls.count("deploy_runs") == 2 and gh.calls.count("failsafe_state") == 2
    gh.runs.append(run_(2, sha=new, status="in_progress", conclusion=None, created=T0 + 5 * MIN))
    ticks(s, store, gh, wp, healthy, T0 + 6 * MIN, 1)
    gh.calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + 7 * MIN, 1)
    assert gh.calls == ["main_shas"]

    # Failsafe-deployed HEAD without a GitHub run (a drill): settled too, probe says handled.
    fs = "b" * 40
    gh.head = MainHead(sha=fs, message="ci: drill", files=(".woodpecker/deploy.yaml",))
    gh.status[fs] = "success"
    ticks(s, store, gh, wp, healthy, T0 + 8 * MIN, 1)
    gh.calls.clear()
    r = ticks(s, store, gh, wp, healthy, T0 + 30 * MIN, 1)
    assert gh.calls == ["main_shas"] and not r[-1].bad
    assert "failsafe lane deployed it" in store.latest_sample()["signals"][2]["detail"]


def test_light_sample_then_lane_on_reads_runs_before_acting(dsn):
    """An override can turn the lane on while a tick samples light: hand-off and guard
    still get HEAD's full commit and deploy runs (read at actuation)."""
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1, sha="e" * 40)]  # HEAD has no run yet
    gh.status[HEAD] = ""
    gh.runs.append(run_(2, status="queued", conclusion=None, created=T0 - 30 * MIN))
    ticks(s, store, gh, wp, healthy, T0, 1)  # settles HEAD (run 2 exists)
    store.set_mode("force_on", "oncall@example.com", "drill", T0 + MIN - SEC)
    gh.calls.clear()
    ticks(s, store, gh, wp, healthy, T0 + MIN, 1)
    assert gh.calls[:2] == ["main_shas", "main_head"], "sampled light: no runs read yet"
    assert "deploy_runs" in gh.calls, "actuation re-reads the runs of a light-sampled repo"
    assert gh.cancelled == [2] and wp.created == ["main"]


class GhostGH(FakeGH):
    """GitHub that never gave run 1 a job and answers 409 to its cancel (a ghost)."""

    def __init__(self, jobs, started=False):
        super().__init__()
        self.jobs = jobs
        self.started = started  # GitHub starts the run during the cancel sequence

    def run(self, rc, run_id):
        r = super().run(rc, run_id)
        return Run(**{**r.__dict__, "status": "in_progress"}) if self.started else r

    def job_count(self, rc, run_id):
        if isinstance(self.jobs, Exception):
            raise self.jobs
        return self.jobs

    def cancel(self, rc, run_id):
        raise GitHubError(f"POST /repos/{rc.repo}/actions/runs/{run_id}/cancel: HTTP 409")


@pytest.mark.parametrize(
    "jobs, started, handed_off",
    [(0, False, True), (1, False, False), (GitHubError("HTTP 502"), False, False), (0, True, False)],
    ids=["ghost", "job", "unreadable", "started-meanwhile"],
)
def test_uncancellable_ghost_never_blocks_the_hand_off(dsn, jobs, started, handed_off):
    s = settings(dsn)
    store = Store(dsn)
    store.migrate()
    gh, wp = GhostGH(jobs, started), FakeWP()
    gh.runs = [run_(1, status="queued", conclusion=None, created=T0 - 14 * MIN, event="workflow_dispatch")]
    gh.queued = list(gh.runs)
    ticks(s, store, gh, wp, healthy, T0 - 3 * MIN, 1)
    r = ticks(s, store, gh, wp, outage, T0, 3)
    assert r[-1].effective
    assert wp.created == (["main"] if handed_off else [])
    assert "gha_cancelled" not in kinds(store)


class YieldWP(FakeWP):
    """FakeWP plus a macOS agent (busy) and one opted-in agent on the shared host (shared host yield)."""

    def __init__(self):
        super().__init__()
        marked = {"rr-shared-host": "mac-mini"}  # agent_yield.OPT_IN
        self.fleet = {
            5: {"id": 5, "name": "rr-macos-1", "capacity": 1, "no_schedule": False, "filters": {"!tier": "macos"}},
            6: {"id": 6, "name": "dagger-ci-shared-1", "capacity": 5, "no_schedule": False, "filters": dict(marked)},
        }
        self.patched: list[tuple[int, dict]] = []

    def busy_agents(self):
        return frozenset({5})

    def agents(self):
        return super().agents() + [dict(a) for a in self.fleet.values()]

    def agent(self, agent_id):
        return dict(self.fleet[agent_id])

    def patch_agent(self, agent_id, body):
        self.patched.append((agent_id, body))
        self.fleet[agent_id] = dict(body)
        return body


def test_tick_runs_the_shared_host_yield(dsn):
    s = settings(dsn, rr_yield_agents="dagger-ci-shared-", rr_yield_to="rr-macos-1")
    store, wp = Store(dsn), YieldWP()
    store.migrate()
    r = run_tick(s, store=store, gh=FakeGH(), wp=wp, now=T0, status_fetcher=healthy)
    assert "agent yield: dagger-ci-shared-1: yield" in r.actions
    assert [i for i, _ in wp.patched] == [6]
    assert wp.patched[0][1]["filters"]["!rr-yield"] == "macos"
    # Next tick: already yielded → no second PATCH.
    run_tick(s, store=store, gh=FakeGH(), wp=wp, now=T0 + MIN, status_fetcher=healthy)
    assert len(wp.patched) == 1

"""Watcher tick performance: per-repo GitHub reads on a thread pool, paced by the App's
rate-limit budget (sources._Budget), and HEADs deployed for good skipping their reads.

DB tests need native Postgres (ROADRUNNER_TEST_DATABASE_URL); the budget and client tests do not.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.watcher.rules import RepoConfig
from app.watcher.sources import GitHubApp, GitHubError, _Budget, now_utc
from app.watcher.store import Store
from app.watcher.tick import _pmap, run_tick
from tests.test_watcher_tick import BASE, HEAD, MIN, T0, FakeGH, FakeWP, healthy, run_, settings
from tests.test_watcher_tick import dsn as dsn  # noqa: F401, pytest fixture

needs_db = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")


# ---------------------------------------------------------------- budget (no DB)


def hdrs(remaining: int, reset_in: float, resource: str = "core") -> httpx.Headers:
    return httpx.Headers(
        {
            "x-ratelimit-remaining": str(remaining),
            "x-ratelimit-reset": str(int(time.time() + reset_in)),
            "x-ratelimit-resource": resource,
        }
    )


def test_budget_rate_is_the_sustainable_share_above_the_reserve():
    b = _Budget(max_rps=12, reserve=3000)
    assert b.rate(time.time()) == 12, "unknown budget: run at the cap"
    b.observe(hdrs(3600, 600))
    assert b.rate(time.time()) == pytest.approx(1.0, rel=0.02)  # 600 spare over 600 s
    b.observe(hdrs(15000, 3000))
    assert b.rate(time.time()) == pytest.approx(4.0, rel=0.01)  # 12000 / 3000 s
    b.observe(hdrs(14000, 30))
    assert b.rate(time.time()) == 12, "a minute or less to the reset: at most the cap"
    b.observe(hdrs(5, 60, resource="graphql"))
    assert b.remaining == 14000, "GraphQL has its own budget"
    b.observe(hdrs(2999, 900))
    assert b.rate(time.time()) == 0
    with pytest.raises(GitHubError, match="reserve"):
        b.acquire()


def test_budget_bursts_a_minute_of_allowance_then_paces():
    b = _Budget(max_rps=10_000, reserve=0)
    b.observe(hdrs(10_000, 3600))  # ~2.8 requests/s sustainable → a ~166-request burst
    t = time.monotonic()
    for _ in range(150):
        b.acquire()
    assert time.monotonic() - t < 0.5, "the burst is not paced"
    assert b.remaining == 10_000 - 150, "counted down until the next answer"
    with pytest.raises(GitHubError, match="tick read budget"):
        for _ in range(100):
            b.acquire(deadline=time.monotonic() + 0.05)


def test_budget_counts_down_to_the_reserve_between_answers():
    b = _Budget(max_rps=10_000, reserve=100)
    b.observe(hdrs(110, 30))  # 10 spare: a burst of 10, then nothing
    with pytest.raises(GitHubError, match="reserve"):
        for _ in range(20):
            b.acquire(deadline=time.monotonic() + 30)
    assert b.remaining == 100


def test_budget_paces_concurrent_threads_to_the_cap():
    b = _Budget(max_rps=50, reserve=0)
    t = time.monotonic()
    threads = [threading.Thread(target=lambda: [b.acquire() for _ in range(5)]) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert time.monotonic() - t >= 39 / 50 - 0.05, "40 requests at ≤ 50/s"


def test_pmap_keeps_order_and_returns_exceptions():
    def f(x):
        if x == 3:
            raise GitHubError("boom")
        time.sleep(0.01)
        return x * 2

    out = _pmap(f, range(6), 4)
    assert [i for i, _ in out] == list(range(6))
    assert [r for _, r in out if not isinstance(r, Exception)] == [0, 2, 4, 8, 10]
    assert isinstance(out[3][1], GitHubError)


# ---------------------------------------------------------------- GitHub App client under threads


@pytest.fixture(scope="module")
def pem() -> str:
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def test_threads_share_one_installation_lookup_and_one_token(pem):
    calls: list[str] = []
    lock = threading.Lock()

    def handler(req: httpx.Request) -> httpx.Response:
        with lock:
            calls.append(req.url.path)
        time.sleep(0.02)
        if req.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 168650303})
        if req.url.path.endswith("/access_tokens"):
            exp = (now_utc() + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            return httpx.Response(201, json={"token": "ghs_x", "expires_at": exp})
        h = {"x-ratelimit-remaining": "14000", "x-ratelimit-reset": str(int(time.time()) + 3000)}
        return httpx.Response(200, json={"workflow_runs": []}, headers=h)

    gh = GitHubApp("https://api.github.test", "5212390", "", pem, max_rps=1000)
    gh._http = httpx.Client(transport=httpx.MockTransport(handler))
    rcs = [RepoConfig(repo=f"acme-org/r{i}", deploy_workflows=("deploy-app.yml",)) for i in range(24)]
    t = time.monotonic()
    out = _pmap(gh.deploy_runs, rcs, 12)
    assert all(r == [] for _, r in out)
    assert sum(p.endswith("/installation") for p in calls) == 1
    assert sum(p.endswith("/access_tokens") for p in calls) == 1
    assert gh.requests == 24 and gh.budget_remaining() is not None
    assert time.monotonic() - t < 24 * 0.02, "reads overlap"


# ---------------------------------------------------------------- ticks (native Postgres)


class SlowGH(FakeGH):
    """FakeGH with GitHub-like latency on every per-repo read."""

    DELAY = 0.03

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()

    def _slow(self, name):
        with self._lock:
            self.calls.append(name)
        time.sleep(self.DELAY)

    def main_head(self, rc):
        self._slow("main_head")
        return self.head

    def deploy_runs(self, rc):
        self._slow("deploy_runs")
        return list(self.runs)

    def queued_runs(self, rc, hosted_check_after=None, max_age=None):
        self._slow("queued_runs")
        return [r for r in self.queued if r.status == "queued"]

    def failsafe_state(self, rc, sha):
        self._slow("failsafe_state")
        return self.status.get(sha, "")


def many(n: int) -> str:
    return ",".join(f"acme-org/app{i}=deploy-app.yml" for i in range(n))


@needs_db
def test_lane_on_tick_reads_repos_in_parallel(dsn):  # noqa: F811
    """170 repos × ~4 reads took 6–7 min sequentially; the pool overlaps them."""
    n = 24
    times = {}
    for workers in (1, 12):
        st = Store(dsn)
        st.migrate()
        with st.tx() as cur:
            cur.execute("TRUNCATE watch_heads, watch_events, watch_samples, watch_failsafe, watch_gha_workflows")
            cur.execute("UPDATE watch_state SET mode = 'auto', effective = false, applied = '{}'::jsonb")
        s = settings(dsn, watch_repos=many(n), watch_gh_workers=workers)
        st.set_mode("force_on", "oncall@example.com", "perf", T0 - MIN)
        gh, wp = SlowGH(), FakeWP()
        gh.status[HEAD] = "success"  # Roadrunner deployed HEAD: no hand-off work
        t = time.monotonic()
        r = run_tick(s, store=st, gh=gh, wp=wp, now=T0, status_fetcher=healthy)
        times[workers] = time.monotonic() - t
        assert r.ran and r.effective and not r.errors
        assert gh.calls.count("main_head") == n and gh.calls.count("failsafe_state") == n
    assert times[12] < times[1] / 3, times


@needs_db
def test_heads_deployed_for_good_skip_head_and_status_reads_while_lane_on(dsn):  # noqa: F811
    s = settings(dsn, watch_repos="acme-org/app0=deploy-app.yml")
    store = Store(dsn)
    store.migrate()
    store.set_mode("force_on", "oncall@example.com", "drill", T0 - MIN)
    gh, wp = FakeGH(), FakeWP()
    gh.runs = [run_(1)]  # GitHub Actions deployed HEAD
    run_tick(s, store=store, gh=gh, wp=wp, now=T0, status_fetcher=healthy)
    assert gh.calls == ["main_shas", "main_head", "deploy_runs"]
    gh.calls.clear()
    run_tick(s, store=store, gh=gh, wp=wp, now=T0 + MIN, status_fetcher=healthy)
    assert gh.calls == ["main_shas", "deploy_runs"], "run_ok HEAD: no commit/status reads, no hand-off"
    assert wp.created == []
    # A queued GitHub run for an older commit is still guarded (deploy runs are read).
    old = "0" * 40
    store.record_failsafe("acme-org/app0", HEAD, "success", T0)
    gh.runs.append(run_(9, sha=old, status="queued", conclusion=None, created=T0 + MIN))
    gh.older.add((old, HEAD))
    run_tick(s, store=store, gh=gh, wp=wp, now=T0 + 2 * MIN, status_fetcher=healthy)
    assert gh.cancelled == [9]


@needs_db
def test_first_seen_many_keeps_the_first_sighting(dsn):  # noqa: F811
    store = Store(dsn)
    store.migrate()
    a = store.first_seen("r/a", "1" * 40, T0)
    got = store.first_seen_many([("r/a", "1" * 40), ("r/b", "2" * 40), ("r/b", "2" * 40)], T0 + 5 * MIN)
    assert got[("r/a", "1" * 40)] == a
    assert got[("r/b", "2" * 40)] == T0 + 5 * MIN

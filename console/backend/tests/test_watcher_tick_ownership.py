"""Invocation ownership, heartbeat lifetime and fail-closed I/O boundaries.

The marked tests use disposable databases on native Postgres (ROADRUNNER_TEST_DATABASE_URL,
localhost:5432). Fake-clock tests do not skip when that variable is absent.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest

from app.watcher import notify, tick
from app.watcher.rules import RepoConfig
from app.watcher.sources import GitHubApp, Woodpecker
from app.watcher.store import Store
from tests.test_watcher_tick import BASE, MIN, T0, FakeGH, FakeWP, healthy, settings
from tests.test_watcher_tick import dsn as dsn  # noqa: F401, shared disposable native-DB fixture

needs_db = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set (native PostgreSQL required)")


def lease_threads():
    return {t for t in threading.enumerate() if t.name.startswith("watch-lease-")}


class ClockStore:
    """Atomic lease-row semantics under a controllable server clock, not a global lock."""

    def __init__(self):
        self.owner = "cached-store-owner"
        self.now = 0.0
        self.holder = None
        self.until = None
        self.lock = threading.Lock()
        self.renewed = threading.Event()
        self.fail_renew = False
        self.acquired = []
        self.released = []
        self.writes = []

    def acquire_lease(self, ttl=tick.LEASE_TTL, *, owner=None):
        with self.lock:
            token = owner or self.owner
            self.acquired.append(token)
            if self.until is not None and self.until > self.now:
                return False
            self.holder, self.until = token, self.now + ttl.total_seconds()
            return True

    def renew_lease(self, ttl=tick.LEASE_TTL, *, owner=None):
        with self.lock:
            if self.fail_renew:
                raise OSError("database unavailable")
            if self.holder != (owner or self.owner) or self.until is None or self.until <= self.now:
                return False
            self.until = self.now + ttl.total_seconds()
            self.renewed.set()
            return True

    def release_lease(self, *, owner=None):
        with self.lock:
            token = owner or self.owner
            self.released.append(token)
            if self.holder == token:
                self.holder = self.until = None

    def advance(self, seconds):
        with self.lock:
            self.renewed.clear()
            self.now += seconds

    def event(self, *a, **kw):
        self.writes.append((a, kw))


@pytest.fixture()
def fast_heartbeat(monkeypatch):
    monkeypatch.setattr(tick, "LEASE_HEARTBEAT_SECONDS", 0.01)


@pytest.mark.usefixtures("fast_heartbeat")
def test_same_cached_store_long_tick_keeps_lease_and_only_one_actuates(monkeypatch):
    store = ClockStore()
    entered, resume = threading.Event(), threading.Event()
    wp = FakeWP()

    def phase(s, st, gh, wp, now, fetch, trigger, started):
        entered.set()
        assert resume.wait(5)
        wp.set_secret(1, "on")
        return tick.TickResult(ran=True)

    monkeypatch.setattr(tick, "_tick", phase)
    before = lease_threads()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(tick.run_tick, settings(""), store=store, gh=FakeGH(), wp=wp)
        try:
            assert entered.wait(5)
            for _ in range(8):  # 480 s: original 180 s lease and 240 s read allowance exceeded
                store.advance(60)
                assert store.renewed.wait(2), "heartbeat did not renew during blocked network phase"
            second = tick.run_tick(settings(""), store=store, gh=FakeGH(), wp=wp)
            assert not second.ran and wp.secret == []
        finally:
            resume.set()
        assert first.result(5).ran
    assert wp.secret == ["on"]
    assert len(set(store.acquired)) == 2 and store.owner not in store.acquired
    assert store.released == [store.acquired[0]]
    assert store.holder is None and lease_threads() == before


@pytest.mark.parametrize("loss", ["expired", "stolen", "renew_error"])
def test_long_read_cannot_return_stale_result_or_start_next_effect(monkeypatch, loss):
    store, wp = ClockStore(), FakeWP()
    blocker = FakeGH()

    def main_head(_rc):
        if loss == "renew_error":
            store.fail_renew = True
        else:
            store.advance(181)
            if loss == "stolen":
                assert store.acquire_lease(owner="successor")
        return blocker.head

    blocker.main_head = main_head

    def phase(s, st, gh, wp, now, fetch, trigger, started):
        gh.main_head(None)  # ownership is lost *inside* an awaited remote read
        wp.set_secret(1, "on")
        st.event("stale-write")
        return tick.TickResult(ran=True)

    monkeypatch.setattr(tick, "_tick", phase)
    monkeypatch.setattr(notify, "send", lambda *a, **kw: pytest.fail("stale holder sent notification"))
    before = lease_threads()
    res = tick.run_tick(settings(""), store=store, gh=blocker, wp=wp)
    assert res.ran and "tick aborted:" in res.errors[0]
    assert wp.secret == [] and store.writes == []
    assert lease_threads() == before
    if loss == "stolen":
        assert store.holder == "successor", "late holder released its successor's lease"


@pytest.mark.parametrize("operation", ["set_secret", "dispatch", "store_write", "notice"])
def test_side_effect_entry_checks_token_even_before_heartbeat_observes_loss(monkeypatch, operation):
    store, wp, gh = ClockStore(), FakeWP(), FakeGH()
    gh.dispatch = lambda *a: pytest.fail("lost owner dispatched")
    monkeypatch.setattr(notify, "send", lambda *a, **kw: pytest.fail("lost owner notified"))

    def phase(s, st, gh, wp, now, fetch, trigger, started):
        store.advance(181)
        assert store.acquire_lease(owner="successor")
        if operation == "set_secret":
            wp.set_secret(1, "on")
        elif operation == "dispatch":
            gh.dispatch(None, "deploy.yml", "main")
        elif operation == "store_write":
            st.event("stale-write")
        else:
            tick._event(st, s, "trip", "stale notice", now, title="stale")
        pytest.fail("lost owner continued")

    monkeypatch.setattr(tick, "_tick", phase)
    res = tick.run_tick(settings(""), store=store, gh=gh, wp=wp)
    assert "tick aborted:" in res.errors[0]
    assert store.holder == "successor" and wp.secret == [] and store.writes == []


@pytest.mark.parametrize("failure", [asyncio.CancelledError, KeyboardInterrupt, RuntimeError])
@pytest.mark.usefixtures("fast_heartbeat")
def test_heartbeat_stops_and_owned_clients_close_on_error_or_cancellation(monkeypatch, failure):
    store, gh, wp = ClockStore(), FakeGH(), FakeWP()
    closed = []
    gh.close = lambda: closed.append("gh")
    wp.close = lambda: closed.append("wp")
    monkeypatch.setattr(tick, "github_app", lambda s: gh)
    monkeypatch.setattr(tick, "woodpecker", lambda s: wp)
    monkeypatch.setattr(tick, "_error", lambda *a, **kw: None)

    def phase(*a):
        assert store.renewed.wait(2)
        raise failure("cancelled/failed")

    monkeypatch.setattr(tick, "_tick", phase)
    before = lease_threads()
    if issubclass(failure, Exception):
        assert tick.run_tick(settings(""), store=store).ran
    else:
        with pytest.raises(failure):
            tick.run_tick(settings(""), store=store)
    assert closed == ["gh", "wp"] and store.holder is None
    assert store.released == [store.acquired[0]] and lease_threads() == before
    store.advance(600)
    assert not store.renewed.is_set(), "heartbeat survived cleanup"


def test_factory_error_after_acquisition_releases_token_and_closes_previous_client(monkeypatch):
    store, gh = ClockStore(), FakeGH()
    closed = []
    gh.close = lambda: closed.append("gh")
    monkeypatch.setattr(tick, "github_app", lambda s: gh)
    monkeypatch.setattr(tick, "_error", lambda *a, **kw: None)

    def fail(_s):
        raise RuntimeError("woodpecker client factory failed")

    monkeypatch.setattr(tick, "woodpecker", fail)
    before = lease_threads()
    assert tick.run_tick(settings(""), store=store).ran
    assert store.holder is None and closed == ["gh"] and lease_threads() == before


@needs_db
def test_native_cached_store_two_ticks_only_one_full_tick_actuates(dsn):  # noqa: F811
    store, gh, wp = Store(dsn), FakeGH(), FakeWP()
    store.migrate()
    original_owner = store.owner
    entered, resume = threading.Event(), threading.Event()

    def blocked_status(url):
        entered.set()
        assert resume.wait(5)
        return healthy(url)

    before = lease_threads()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            tick.run_tick,
            settings(dsn),
            store=store,
            gh=gh,
            wp=wp,
            now=T0 + MIN,
            status_fetcher=blocked_status,
        )
        try:
            assert entered.wait(5)
            with store.tx() as cur:
                cur.execute("SELECT lease_owner FROM watch_state WHERE id = 1")
                active_owner = cur.fetchone()["lease_owner"]
            assert active_owner != original_owner
            # The API Store's old static owner cannot release this invocation.
            store.release_lease()
            assert not tick.run_tick(settings(dsn), store=store, gh=FakeGH(), wp=wp).ran
            assert wp.secret == []
        finally:
            resume.set()
        result = first.result(10)
    assert result.ran and result.errors == [] and wp.secret == ["off"]
    assert store.owner == original_owner and lease_threads() == before
    with store.tx() as cur:
        cur.execute("SELECT lease_owner, lease_until FROM watch_state WHERE id = 1")
        assert cur.fetchone() == {"lease_owner": None, "lease_until": None}


@needs_db
@pytest.mark.parametrize("takeover", [False, True])
def test_native_expiry_during_status_read_aborts_before_db_or_remote_effects(dsn, takeover):  # noqa: F811
    store, successor, gh, wp = Store(dsn), Store(dsn), FakeGH(), FakeWP()
    store.migrate()
    entered, resume = threading.Event(), threading.Event()

    def blocked_status(url):
        entered.set()
        assert resume.wait(5)
        return healthy(url)

    before = lease_threads()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            tick.run_tick,
            settings(dsn),
            store=store,
            gh=gh,
            wp=wp,
            now=T0 + MIN,
            status_fetcher=blocked_status,
        )
        try:
            assert entered.wait(5)
            with store.tx() as cur:
                cur.execute("UPDATE watch_state SET lease_until = clock_timestamp() - interval '1 second'")
            if takeover:
                assert successor.acquire_lease(owner="successor")
            # Both lost-but-unclaimed and stolen leases must abort, never reacquire.
        finally:
            resume.set()
        result = first.result(10)
    assert result.ran and "tick aborted:" in result.errors[0]
    assert wp.secret == [] and wp.created == [] and gh.cancelled == [] and gh.calls == []
    assert store.latest_sample() is None and store.events() == []
    assert lease_threads() == before
    if takeover:
        assert successor.renew_lease(owner="successor")
        successor.release_lease(owner="successor")


@needs_db
def test_native_renew_never_reacquires_expired_or_stolen_lease_and_wrong_release_is_noop(dsn):  # noqa: F811
    store = Store(dsn)
    store.migrate()
    assert store.acquire_lease(owner="A")
    assert not store.acquire_lease(owner="A"), "explicit invocation acquisition cannot join a live token"
    assert not store.acquire_lease(owner="B")
    assert store.renew_lease(owner="A")
    store.release_lease(owner="B")
    assert store.renew_lease(owner="A")
    with store.tx() as cur:
        cur.execute("UPDATE watch_state SET lease_until = clock_timestamp() - interval '1 second'")
    assert not store.renew_lease(owner="A")
    assert store.acquire_lease(owner="B")
    assert not store.renew_lease(owner="A")
    store.release_lease(owner="A")
    assert store.renew_lease(owner="B")
    store.release_lease(owner="B")
    # Preserve the legacy public no-owner Store API for existing non-tick callers.
    assert store.acquire_lease() and store.acquire_lease() and store.renew_lease()
    store.release_lease()


@needs_db
@pytest.mark.usefixtures("fast_heartbeat")
def test_native_heartbeat_renews_through_a_blocked_network_phase(dsn, monkeypatch):  # noqa: F811
    store, wp = Store(dsn), FakeWP()
    store.migrate()
    monkeypatch.setattr(tick, "LEASE_TTL", timedelta(seconds=0.25))
    entered, renewed, resume = threading.Event(), threading.Event(), threading.Event()
    original = store.renew_lease
    # A controlled observation avoids sleeping for the production 3-minute TTL.
    initial_until = []

    def observe(*a, **kw):
        ok = original(*a, **kw)
        with store.tx() as cur:
            cur.execute("SELECT lease_until FROM watch_state WHERE id = 1")
            until = cur.fetchone()["lease_until"]
        if initial_until and until > initial_until[0] + timedelta(seconds=0.3):
            renewed.set()
        return ok

    monkeypatch.setattr(store, "renew_lease", observe)

    def blocked_status(url):
        with store.tx() as cur:
            cur.execute("SELECT lease_until FROM watch_state WHERE id = 1")
            initial_until.append(cur.fetchone()["lease_until"])
        entered.set()
        assert resume.wait(5)
        return healthy(url)

    before = lease_threads()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            tick.run_tick,
            settings(dsn),
            store=store,
            gh=FakeGH(),
            wp=wp,
            now=T0 + MIN,
            status_fetcher=blocked_status,
        )
        try:
            assert entered.wait(5) and renewed.wait(5)
            assert not tick.run_tick(settings(dsn), store=store, gh=FakeGH(), wp=wp).ran
        finally:
            resume.set()
        result = first.result(10)
    assert result.ran and result.errors == [] and wp.secret == ["off"]
    assert lease_threads() == before


@needs_db
def test_native_expired_tick_a_cannot_actuate_or_release_live_tick_b(dsn):  # noqa: F811
    store, wp = Store(dsn), FakeWP()
    store.migrate()
    a_entered, a_resume = threading.Event(), threading.Event()
    b_entered, b_resume = threading.Event(), threading.Event()
    original_set = wp.set_secret

    def block_a(url):
        a_entered.set()
        assert a_resume.wait(5)
        return healthy(url)

    def block_b(repo_id, value):
        b_entered.set()
        assert b_resume.wait(5)
        original_set(repo_id, value)

    wp.set_secret = block_b
    before = lease_threads()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            tick.run_tick,
            settings(dsn),
            store=store,
            gh=FakeGH(),
            wp=wp,
            now=T0 + MIN,
            status_fetcher=block_a,
        )
        second = None
        try:
            assert a_entered.wait(5)
            with store.tx() as cur:
                cur.execute("UPDATE watch_state SET lease_until = clock_timestamp() - interval '1 second'")
            second = pool.submit(
                tick.run_tick,
                settings(dsn),
                store=store,
                gh=FakeGH(),
                wp=wp,
                now=T0 + 2 * MIN,
                status_fetcher=healthy,
            )
            assert b_entered.wait(5)
            with store.tx() as cur:
                cur.execute("SELECT lease_owner FROM watch_state WHERE id = 1")
                b_owner = cur.fetchone()["lease_owner"]
            a_resume.set()
            stale = first.result(5)
            assert "tick aborted:" in stale.errors[0]
            assert store.renew_lease(owner=b_owner), "A cleanup released B's live lease"
            assert wp.secret == []
        finally:
            a_resume.set()
            b_resume.set()
        assert second is not None
        result = second.result(10)
    assert result.ran and result.errors == [] and wp.secret == ["off"]
    assert len(store.samples(T0)) == 1 and lease_threads() == before


def test_transport_guard_blocks_wp_internal_post_after_patch_loses_ownership():
    store = ClockStore()
    assert store.acquire_lease(owner="A")
    lease = tick._TickLease(store, "A")
    wp = Woodpecker("https://woodpecker.test", "fake-test-token")
    calls = []

    def transport(request):
        calls.append(request.method)
        if request.method == "PATCH" and len(calls) == 1:
            store.advance(181)
            assert store.acquire_lease(owner="B")
            return httpx.Response(404)
        return httpx.Response(200, json={})

    wp._http.close()
    wp._http = httpx.Client(transport=httpx.MockTransport(transport), event_hooks=wp._http.event_hooks)
    try:
        with pytest.raises(tick._LeaseLost):
            tick._LeaseBound(wp, lease).set_secret(1, "on")
        assert calls == ["PATCH"], "internal POST began after ownership was lost"
        # A guard must not stay installed on the shared client after the facade exits.
        wp.set_secret(2, "off")
        assert calls == ["PATCH", "PATCH"]
    finally:
        wp.close()


def test_transport_guard_blocks_gha_mutation_after_budget_wait(monkeypatch):
    store = ClockStore()
    assert store.acquire_lease(owner="A")
    lease = tick._TickLease(store, "A")
    gh = GitHubApp("https://github.test", "fake-app-id", "fake-installation", "unused-test-key")
    calls = []

    class Budget:
        def acquire(self, deadline):
            store.advance(181)
            assert store.acquire_lease(owner="B")

    monkeypatch.setattr(gh, "_budget", lambda repo: Budget())
    monkeypatch.setattr(gh, "_auth", lambda repo: {})
    gh._http.close()
    gh._http = httpx.Client(
        transport=httpx.MockTransport(lambda request: (calls.append(request), httpx.Response(204))[1]),
        event_hooks=gh._http.event_hooks,
    )
    try:
        with pytest.raises(tick._LeaseLost):
            tick._LeaseBound(gh, lease).cancel(RepoConfig(repo="acme-org/test"), 42)
        assert calls == [], "mutation began after a paced request lost ownership"
    finally:
        gh.close()


def test_pmap_copies_request_guard_context_separately_to_each_worker():
    # Use the raw client here: the *inherited* invocation context must reach source
    # transports even when the per-method facade is not installing a fresh context.
    from app.watcher.sources import request_guard

    wp = Woodpecker("https://woodpecker.test", "fake-test-token")
    sent = []
    wp._http.close()
    wp._http = httpx.Client(
        transport=httpx.MockTransport(lambda request: (sent.append(request), httpx.Response(200, json={}))[1]),
        event_hooks=wp._http.event_hooks,
    )
    overlap = threading.Barrier(4)
    guarded_threads = set()
    lock = threading.Lock()

    def guard():
        with lock:
            guarded_threads.add(threading.get_ident())
        overlap.wait(timeout=2)
        raise tick._LeaseLost("lost while workers waited")

    try:
        with request_guard(guard):
            results = tick._pmap(lambda repo: wp.set_secret(repo, "on"), range(4), workers=4)
        assert all(isinstance(error, tick._LeaseLost) for _, error in results)
        assert len(guarded_threads) == 4 and sent == []
        # No callback leak from the enclosing context or completed workers.
        wp.set_secret(99, "off")
        assert len(sent) == 1
    finally:
        wp.close()

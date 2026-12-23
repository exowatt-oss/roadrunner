"""Lane intent (app.watcher.intent): a watcher store that loses its lanes, 2026-11-11, a repo
test suite TRUNCATEd every table of the console's database, is restored from the snapshot the ticks
write outside the database, or the tick actuates nothing. Real ticks against native Postgres
(ROADRUNNER_TEST_DATABASE_URL); never Docker.
"""

from __future__ import annotations

import json

import psycopg
import pytest

from app.watcher import intent, lanes
from app.watcher.__main__ import main as cli_main
from app.watcher.store import Store
from tests.test_watcher_lanes import GHA, RF, WATCH, WF, RepoGH, RepoWP, gha_run, kinds, sha, tick
from tests.test_watcher_tick import BASE, MIN, T0, settings
from tests.test_watcher_tick import dsn as dsn  # noqa: F401, pytest fixture

pytestmark = pytest.mark.skipif(not BASE, reason="ROADRUNNER_TEST_DATABASE_URL not set")

PRIMARY = {
    "repo": "acme-org/primary-app",
    "mode": "ci",  # inventory only: no primary deploy checks against the fakes
    "branch": "main",
    "wp_repo_id": 9,
    "forge_id": 99,
    "hook_id": 999,
    "deploy_workflows": "deploy-app.yml",
}


def wipe(dsn_: str) -> None:
    """What the ExoLoop conftest did: TRUNCATE every table (here: the watcher's)."""
    with psycopg.connect(dsn_, autocommit=True) as c:
        tables = [
            r[0]
            for r in c.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND (tablename LIKE 'watch_%' OR tablename = 'roadrunner_repos')"
            )
        ]
        c.execute(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")


@pytest.fixture()
def env(dsn, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(intent, "LOSS_MIN", 1)  # two watched repos here; production needs >= 3
    path = tmp_path / "state" / "watch-intent.json"
    s = settings(dsn, watch_repos=WATCH, watch_intent_path=str(path))
    store = Store(dsn)
    store.migrate()
    gh, wp = RepoGH(), RepoWP()
    gh.push(GHA, sha("1"))
    gh.push(RF, sha("a"))
    gh.runs[GHA] = [gha_run(1, sha("1"), T0 - MIN)]
    gh.runs[RF] = [gha_run(2, sha("a"), T0 - MIN)]
    return s, store, gh, wp, path


def _roadrunner_first(e):
    s, store, gh, wp, path = e
    env4 = (s, store, gh, wp)
    tick(env4, T0)
    store.lane_set_mode(RF, lanes.ROADRUNNER_FIRST, "alice@example.com", "canary", T0 + MIN)
    store.roadrunner_upsert(PRIMARY, "auto:admin-grant", T0 + MIN)
    r = tick(env4, T0 + MIN)
    assert not r.errors, r.errors
    assert gh.wf[(RF, WF)] == "disabled_manually" and wp.last(RF) == "on"
    tick(env4, T0 + 2 * MIN)  # the snapshot now holds the pinned lane
    snap = json.loads(path.read_text())
    assert [x["repo"] for x in snap["lanes"]] == [RF]
    assert snap["pinned"] == [{"repo": RF, "workflow": WF, "baseline_state": "active"}]
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    return env4


def test_a_truncated_store_is_restored_before_anything_is_actuated(env, dsn):  # noqa: F811
    s, store, gh, wp, path = env
    env4 = _roadrunner_first(env)
    secrets_before = list(wp.secret.get(wp.ids[RF], []))
    wipe(dsn)
    store.migrate()  # what the next process does: defaults back, every lane gone

    r = tick(env4, T0 + 3 * MIN)
    assert not [e for e in r.errors if "lane" in e], r.errors
    lane = store.lane(RF)
    assert lane["mode"] == lanes.ROADRUNNER_FIRST and "snapshot" in lane["reason"]
    row = next(x for x in store.ledger() if x["repo"] == RF)
    # The baseline is the one before the loss (active), not the lane-disabled state GitHub shows now.
    assert (row["phase"], row["baseline_state"]) == ("pinned", "active")
    assert [x["repo"] for x in store.roadrunner_repos()] == [PRIMARY["repo"]]
    assert "lane_state_lost" in kinds(store)
    # Roadrunner keeps deploying RF: its switch never went off, its workflow never re-enabled.
    assert "off" not in wp.secret[wp.ids[RF]][len(secrets_before) :]
    assert wp.last(RF) == "on" and gh.wf[(RF, WF)] == "disabled_manually"
    assert gh.dispatched == []


def test_held_lane_comes_back_held(env, dsn):  # noqa: F811
    s, store, gh, wp, path = env
    env4 = _roadrunner_first(env)
    store.lane_update(
        RF, held=True, fallback_since=T0, fallback_sha=sha("a"), fallback_reason="3 fallbacks", fallback_cause="repo"
    )
    tick(env4, T0 + 3 * MIN)
    wipe(dsn)
    store.migrate()
    tick(env4, T0 + 4 * MIN)
    lane = store.lane(RF)
    assert lane["mode"] == lanes.ROADRUNNER_FIRST and lane["held"] is True and lane["fallback_cause"] == "repo"


def test_autorestore_off_refuses_to_actuate(env, dsn, monkeypatch):  # noqa: F811
    s, store, gh, wp, path = env
    _roadrunner_first(env)
    wipe(dsn)
    store.migrate()
    s2 = s.model_copy(update={"watch_intent_autorestore": False})
    calls = {k: list(v) for k, v in wp.secret.items()}
    r = tick((s2, store, gh, wp), T0 + 3 * MIN)
    assert any("lane state lost" in e for e in r.errors)
    assert store.lane(RF) is None and store.ledger() == []  # nothing re-baselined
    assert {k: list(v) for k, v in wp.secret.items()} == calls  # no switch flipped
    assert "lane_state_lost" in kinds(store)
    snap = json.loads(path.read_text())
    assert [x["repo"] for x in snap["lanes"]] == [RF]  # the snapshot is never overwritten by the loss
    # The CLI restores it by hand (dry run first).
    import app.watcher.__main__ as m

    monkeypatch.setattr(m, "get_settings", lambda: s2)
    assert cli_main(["x", "restore-lanes", str(path)]) == 0 and store.lane(RF) is None
    assert cli_main(["x", "restore-lanes", str(path), "--apply"]) == 0
    assert store.lane(RF)["mode"] == lanes.ROADRUNNER_FIRST


def test_first_run_and_small_differences_never_restore(env, dsn, monkeypatch):  # noqa: F811
    s, store, gh, wp, path = env
    assert not path.exists()
    tick((s, store, gh, wp), T0)
    assert json.loads(path.read_text())["lanes"] == []  # first run: a snapshot, nothing to restore
    monkeypatch.setattr(intent, "LOSS_MIN", 3)
    snap = {"version": 1, "lanes": [{"repo": RF, "mode": "roadrunner_first"}]}
    assert intent.missing_lanes(snap, [], [GHA, RF]) == [RF]
    assert not intent.is_loss(snap, [RF], [GHA, RF])  # one missing lane (a rename) is not a lost store
    snap["lanes"] += [{"repo": f"acme-org/r{i}", "mode": "roadrunner_first"} for i in range(5)]
    watched = [GHA, RF] + [f"acme-org/r{i}" for i in range(5)]
    missing = intent.missing_lanes(snap, [], watched)
    assert intent.is_loss(snap, missing, watched)
    # Lanes of repos no longer watched never count (and are never recreated).
    assert intent.missing_lanes(snap, [], [GHA]) == []


def test_unreadable_snapshot_is_ignored(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{not json")
    assert intent.read(p) is None
    p.write_text(json.dumps({"version": 99, "lanes": []}))
    assert intent.read(p) is None
    assert intent.read(tmp_path / "missing.json") is None

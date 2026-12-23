"""Watcher state in the app's Postgres (platform `services: [postgres]`).

The DSN points at the lab's *transaction* pooler, so:

* every statement runs in a short explicit transaction, no session ``SET``,
  no session advisory locks, no prepared statements (``prepare_threshold=None``);
* the tick is made a singleton with a **lease row** (an atomic UPDATE with an
  expiry), not a long transaction, the tick does seconds of HTTP work and the
  platform kills sessions idle in a transaction after 60 s.

Tables (created idempotently by :func:`Store.migrate`):

* ``watch_state``  , one row: override mode + actor, hysteresis counters,
  effective state, last-applied Woodpecker secret per repo, guard window, lease.
* ``watch_samples``, one row per tick: every signal's state + detail.
* ``watch_events`` , the audit log: trips, clears, overrides (with actor),
  secret flips, pipelines created, GitHub runs cancelled, errors, notifications.
* ``watch_heads``  , first time each main HEAD was seen (≈ push time), and
  whether it is *settled* (a GitHub deploy run exists for it, or the failsafe
  lane deployed it): a settled HEAD needs no more deploy-run/status reads while
  the lane is off (GitHub API budget, see tick.py).
* ``watch_failsafe``- commits seen with a ``ci/failsafe-deploy`` status.
* ``watch_gha_workflows``, the deploy-workflow ledger: each watched GitHub Actions
  deploy workflow's state when the lane turned on (``baseline_state``), who disabled
  it during the window (``agent`` observed, or ``watcher`` in ``force_on_outage``) and
  when the watcher re-enabled it. ``phase``: ``window`` (lane on), ``restore`` (lane
  off, baseline active, not yet checked/re-enabled), ``done``, or ``pinned`` (the repo is
  Roadrunner-first: disabled while Roadrunner deploys it, see ``app.watcher.lanes``).
  Only a workflow that was ``active`` at baseline is ever re-enabled.
* ``watch_repo_lanes``, per watched repo, its default deploy lane (``roadrunner_first``
  or ``gha_first``, the default when there is no row), who set it, and its fallback state.
* ``watch_roadrunner_health``, one row: is Roadrunner (Woodpecker + agents + Dagger
  engines) up, with hysteresis counters.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

from app.watcher.rules import AutoState

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_state (
    id               integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    mode             text NOT NULL DEFAULT 'auto' CHECK (mode IN ('auto', 'force_on', 'force_off', 'force_on_outage')),
    mode_actor       text,
    mode_reason      text,
    mode_changed_at  timestamptz,
    tripped          boolean NOT NULL DEFAULT false,
    bad_streak       integer NOT NULL DEFAULT 0,
    healthy_since    timestamptz,
    last_sample_at   timestamptz,
    auto_changed_at  timestamptz,
    effective        boolean NOT NULL DEFAULT false,
    effective_changed_at timestamptz,
    applied          jsonb NOT NULL DEFAULT '{}'::jsonb,
    guard_until      timestamptz,
    lease_owner      text,
    lease_until      timestamptz,
    updated_at       timestamptz NOT NULL DEFAULT now()
);
INSERT INTO watch_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
CREATE TABLE IF NOT EXISTS watch_samples (
    id        bigserial PRIMARY KEY,
    at        timestamptz NOT NULL,
    bad       boolean NOT NULL,
    tripped   boolean NOT NULL,
    effective boolean NOT NULL,
    mode      text NOT NULL,
    signals   jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS watch_samples_at_idx ON watch_samples (at DESC);
CREATE TABLE IF NOT EXISTS watch_events (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    kind    text NOT NULL,
    actor   text NOT NULL,
    repo    text,
    sha     text,
    message text NOT NULL,
    data    jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS watch_events_at_idx ON watch_events (at DESC);
CREATE TABLE IF NOT EXISTS watch_heads (
    repo          text NOT NULL,
    sha           text NOT NULL,
    first_seen_at timestamptz NOT NULL,
    PRIMARY KEY (repo, sha)
);
DO $$ BEGIN  -- checked first: an ALTER would take an exclusive lock on every tick
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'watch_heads' AND column_name = 'settled_at') THEN
        ALTER TABLE watch_heads ADD COLUMN settled_at timestamptz, ADD COLUMN settled_by text;
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS roadrunner_repos (
    repo         text PRIMARY KEY,
    mode         text NOT NULL CHECK (mode IN ('primary', 'ci')),
    branch       text NOT NULL DEFAULT 'main',
    wp_repo_id   bigint,
    forge_id     bigint,
    hook_id      bigint,
    deploy_workflows text NOT NULL DEFAULT '',
    created_by   text NOT NULL,
    created_at   timestamptz NOT NULL,
    updated_by   text NOT NULL,
    updated_at   timestamptz NOT NULL,
    last_check   jsonb NOT NULL DEFAULT '{}'::jsonb
);
DO $$ BEGIN  -- widen the mode CHECK of a pre-force_on_outage table (checked first, as above)
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'watch_state'::regclass
                   AND conname = 'watch_state_mode_check'
                   AND pg_get_constraintdef(oid) LIKE '%force_on_outage%') THEN
        ALTER TABLE watch_state DROP CONSTRAINT IF EXISTS watch_state_mode_check;
        ALTER TABLE watch_state ADD CONSTRAINT watch_state_mode_check
            CHECK (mode IN ('auto', 'force_on', 'force_off', 'force_on_outage'));
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS watch_gha_workflows (
    repo           text NOT NULL,
    workflow       text NOT NULL,
    phase          text NOT NULL CHECK (phase IN ('window', 'restore', 'done', 'pinned')),
    baseline_state text NOT NULL,
    baseline_at    timestamptz NOT NULL,
    state          text,
    state_at       timestamptz,
    disabled_by    text,
    disabled_at    timestamptz,
    restored_at    timestamptz,
    last_error     text,
    PRIMARY KEY (repo, workflow)
);
DO $$ BEGIN  -- widen the phase CHECK of a pre-Roadrunner-first ledger (checked first, as above)
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'watch_gha_workflows'::regclass
                   AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%pinned%') THEN
        ALTER TABLE watch_gha_workflows DROP CONSTRAINT IF EXISTS watch_gha_workflows_phase_check;
        ALTER TABLE watch_gha_workflows ADD CONSTRAINT watch_gha_workflows_phase_check
            CHECK (phase IN ('window', 'restore', 'done', 'pinned'));
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS watch_repo_lanes (
    repo            text PRIMARY KEY,
    mode            text NOT NULL CHECK (mode IN ('gha_first', 'roadrunner_first')),
    reason          text,
    updated_by      text NOT NULL,
    updated_at      timestamptz NOT NULL,
    armed_at        timestamptz,
    fallback_since  timestamptz,
    fallback_sha    text,
    fallback_reason text,
    held            boolean NOT NULL DEFAULT false,
    drill_until     timestamptz,
    drill_by        text,
    last_check      jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS watch_roadrunner_health (
    id          integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    down        boolean NOT NULL DEFAULT false,
    bad_streak  integer NOT NULL DEFAULT 0,
    good_streak integer NOT NULL DEFAULT 0,
    changed_at  timestamptz,
    checked_at  timestamptz,
    detail      text
);
INSERT INTO watch_roadrunner_health (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
DO $$ BEGIN  -- failover/mode-switch columns (checked first, as above)
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'watch_roadrunner_health' AND column_name = 'bad_since') THEN
        ALTER TABLE watch_roadrunner_health ADD COLUMN bad_since timestamptz,
            ADD COLUMN platform_down boolean NOT NULL DEFAULT false,
            ADD COLUMN platform_bad_since timestamptz, ADD COLUMN platform_good_streak integer NOT NULL DEFAULT 0,
            ADD COLUMN platform_changed_at timestamptz, ADD COLUMN platform_checked_at timestamptz,
            ADD COLUMN platform_detail text;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'watch_repo_lanes' AND column_name = 'fallback_cause') THEN
        ALTER TABLE watch_repo_lanes ADD COLUMN fallback_cause text, ADD COLUMN drill_kind text,
            ADD COLUMN drill_since timestamptz;
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS watch_fleet (
    id         integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    mode       text NOT NULL DEFAULT 'roadrunner' CHECK (mode IN ('roadrunner', 'gha')),
    reason     text,
    updated_by text,
    updated_at timestamptz
);
INSERT INTO watch_fleet (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
CREATE TABLE IF NOT EXISTS watch_lane_dispatches (
    repo text NOT NULL,
    sha text NOT NULL,
    workflow text NOT NULL,
    requested_at timestamptz NOT NULL,
    PRIMARY KEY (repo, sha)
);
DO $$ BEGIN  -- the one ghost-run retry per claim (checked first, as above)
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'watch_lane_dispatches' AND column_name = 'retried_at') THEN
        ALTER TABLE watch_lane_dispatches ADD COLUMN retried_at timestamptz;
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS watch_failsafe (
    repo    text NOT NULL,
    sha     text NOT NULL,
    state   text NOT NULL,
    seen_at timestamptz NOT NULL,
    PRIMARY KEY (repo, sha)
);
"""


def normalise_dsn(url: str) -> str:
    """SQLAlchemy-style ``postgresql+psycopg://`` → libpq ``postgresql://``."""
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgres+psycopg://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


@dataclass
class State:
    mode: str
    mode_actor: str | None
    mode_reason: str | None
    mode_changed_at: datetime | None
    auto: AutoState
    effective: bool
    effective_changed_at: datetime | None
    applied: dict[str, Any]
    guard_until: datetime | None


class Store:
    def __init__(self, dsn: str):
        self.dsn = normalise_dsn(dsn)
        self.owner = f"tick-{uuid.uuid4().hex[:12]}"

    @contextmanager
    def tx(self) -> Iterator[psycopg.Cursor]:
        with psycopg.connect(self.dsn, prepare_threshold=None, connect_timeout=8, row_factory=dict_row) as conn:
            with conn.transaction(), conn.cursor() as cur:
                yield cur

    def migrate(self) -> None:
        with self.tx() as cur:
            cur.execute(SCHEMA)

    # ------------------------------------------------------------- lease

    @contextmanager
    def _lease_tx(self) -> Iterator[psycopg.Cursor]:
        # Transaction-local only: compatible with the transaction pooler, and bounds
        # heartbeat shutdown even if a concurrent transaction holds the singleton row.
        with self.tx() as cur:
            cur.execute("SELECT set_config('statement_timeout', '10000', true)")
            yield cur

    def acquire_lease(self, ttl: timedelta = timedelta(minutes=3), *, owner: str | None = None) -> bool:
        """Acquire an invocation's lease atomically. Explicit tokens never share an active
        lease. The no-token API retains Store.owner's historical same-owner renewal for
        callers outside run_tick, but only while that lease is still live."""
        token = self.owner if owner is None else owner
        with self._lease_tx() as cur:
            cur.execute(
                """UPDATE watch_state SET lease_owner = %s, lease_until = clock_timestamp() + %s
                   WHERE id = 1 AND (lease_until IS NULL OR lease_until <= clock_timestamp()
                     OR (%s AND lease_owner = %s AND lease_until > clock_timestamp()))
                   RETURNING 1""",
                (token, ttl, owner is None, token),
            )
            return cur.fetchone() is not None

    def renew_lease(self, ttl: timedelta = timedelta(minutes=3), *, owner: str | None = None) -> bool:
        """Extend only a still-live lease belonging to this token. Never reacquire an
        expired lease: the old tick's snapshot is stale even if nobody took over yet."""
        with self._lease_tx() as cur:
            cur.execute(
                """UPDATE watch_state SET lease_until = clock_timestamp() + %s
                   WHERE id = 1 AND lease_owner = %s AND lease_until > clock_timestamp()
                   RETURNING 1""",
                (ttl, self.owner if owner is None else owner),
            )
            return cur.fetchone() is not None

    def release_lease(self, *, owner: str | None = None) -> None:
        """Release only this token, including when an expired holder finishes late."""
        with self._lease_tx() as cur:
            cur.execute(
                "UPDATE watch_state SET lease_owner = NULL, lease_until = NULL WHERE id = 1 AND lease_owner = %s",
                (self.owner if owner is None else owner,),
            )

    # ------------------------------------------------------------- state

    def load(self) -> State:
        with self.tx() as cur:
            cur.execute("SELECT * FROM watch_state WHERE id = 1")
            r = cur.fetchone()
        return State(
            mode=r["mode"],
            mode_actor=r["mode_actor"],
            mode_reason=r["mode_reason"],
            mode_changed_at=r["mode_changed_at"],
            auto=AutoState(
                tripped=r["tripped"],
                bad_streak=r["bad_streak"],
                healthy_since=r["healthy_since"],
                last_sample_at=r["last_sample_at"],
                changed_at=r["auto_changed_at"],
            ),
            effective=r["effective"],
            effective_changed_at=r["effective_changed_at"],
            applied=r["applied"] or {},
            guard_until=r["guard_until"],
        )

    def save_auto(self, a: AutoState) -> None:
        with self.tx() as cur:
            cur.execute(
                """UPDATE watch_state SET tripped = %s, bad_streak = %s, healthy_since = %s, last_sample_at = %s,
                   auto_changed_at = %s, updated_at = now() WHERE id = 1""",
                (a.tripped, a.bad_streak, a.healthy_since, a.last_sample_at, a.changed_at),
            )

    def save_effective(self, effective: bool, at: datetime, guard_until: datetime | None) -> None:
        with self.tx() as cur:
            cur.execute(
                """UPDATE watch_state SET effective = %s, effective_changed_at = %s, guard_until = %s,
                   updated_at = now() WHERE id = 1""",
                (effective, at, guard_until),
            )

    def save_applied(self, repo: str, value: str, at: datetime) -> None:
        with self.tx() as cur:
            cur.execute(
                """UPDATE watch_state SET applied = applied || jsonb_build_object(%s::text,
                       jsonb_build_object('value', %s::text, 'at', %s::text)), updated_at = now() WHERE id = 1""",
                (repo, value, at.isoformat()),
            )

    def set_mode(self, mode: str, actor: str, reason: str, at: datetime) -> str:
        """Set the override; returns the previous mode. Logged as an event in the same transaction."""
        with self.tx() as cur:
            cur.execute("SELECT mode FROM watch_state WHERE id = 1 FOR UPDATE")
            prev = cur.fetchone()["mode"]
            cur.execute(
                """UPDATE watch_state SET mode = %s, mode_actor = %s, mode_reason = %s, mode_changed_at = %s,
                   updated_at = now() WHERE id = 1""",
                (mode, actor, reason, at),
            )
            cur.execute(
                """INSERT INTO watch_events (at, kind, actor, message, data) VALUES (%s, 'override', %s, %s, %s)""",
                (
                    at,
                    actor,
                    f"override {prev} → {mode}: {reason}",
                    json.dumps({"from": prev, "to": mode, "reason": reason}),
                ),
            )
            return prev

    # ------------------------------------------------------------- log

    def sample(self, at: datetime, bad: bool, tripped: bool, effective: bool, mode: str, signals: list[dict]) -> None:
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO watch_samples (at, bad, tripped, effective, mode, signals)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (at, bad, tripped, effective, mode, json.dumps(signals)),
            )

    def event(
        self,
        kind: str,
        message: str,
        *,
        actor: str = "watcher",
        repo: str | None = None,
        sha: str | None = None,
        data: dict | None = None,
        at: datetime | None = None,
    ) -> None:
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO watch_events (at, kind, actor, repo, sha, message, data)
                   VALUES (coalesce(%s, now()), %s, %s, %s, %s, %s, %s)""",
                (at, kind, actor, repo, sha, message, json.dumps(data or {})),
            )

    def prune(self, keep_days: int) -> None:
        with self.tx() as cur:
            cur.execute("DELETE FROM watch_samples WHERE at < now() - make_interval(days => %s)", (keep_days,))
            cur.execute("DELETE FROM watch_heads WHERE first_seen_at < now() - interval '30 days'")

    # ------------------------------------------------------------- heads / ledger

    def first_seen(self, repo: str, sha: str, now: datetime) -> datetime:
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO watch_heads (repo, sha, first_seen_at) VALUES (%s, %s, %s)
                   ON CONFLICT (repo, sha) DO UPDATE SET repo = EXCLUDED.repo RETURNING first_seen_at""",
                (repo, sha, now),
            )
            return cur.fetchone()["first_seen_at"]

    def settle_head(self, repo: str, sha: str, by: str, now: datetime) -> None:
        """Remember that HEAD ``sha`` has its deploy (``by`` = 'run': a GitHub deploy run
        exists; 'run_ok': one succeeded; 'failsafe': ci/failsafe-deploy success; 'skip').
        The first wins, except that 'run' is upgraded to 'run_ok'."""
        with self.tx() as cur:
            cur.execute(
                """UPDATE watch_heads SET settled_at = %s, settled_by = %s
                   WHERE repo = %s AND sha = %s
                     AND (settled_at IS NULL OR (settled_by = 'run' AND %s = 'run_ok'))""",
                (now, by, repo, sha, by),
            )

    def first_seen_many(self, pairs: list[tuple[str, str]], now: datetime) -> dict[tuple[str, str], datetime]:
        """:meth:`first_seen` for many (repo, sha) pairs in one statement."""
        pairs = list(dict.fromkeys(pairs))
        if not pairs:
            return {}
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO watch_heads (repo, sha, first_seen_at)
                   SELECT p.repo, p.sha, %s FROM unnest(%s::text[], %s::text[]) AS p(repo, sha)
                   ON CONFLICT (repo, sha) DO UPDATE SET repo = EXCLUDED.repo
                   RETURNING repo, sha, first_seen_at""",
                (now, [r for r, _ in pairs], [x for _, x in pairs]),
            )
            return {(r["repo"], r["sha"]): r["first_seen_at"] for r in cur.fetchall()}

    def settled_heads(self, pairs: list[tuple[str, str]]) -> dict[str, str]:
        """repo → settled_by, for the (repo, sha) pairs already settled."""
        if not pairs:
            return {}
        with self.tx() as cur:
            cur.execute(
                """SELECT h.repo, h.settled_by FROM watch_heads h
                   JOIN unnest(%s::text[], %s::text[]) AS p(repo, sha) ON p.repo = h.repo AND p.sha = h.sha
                   WHERE h.settled_at IS NOT NULL""",
                ([r for r, _ in pairs], [s for _, s in pairs]),
            )
            return {r["repo"]: r["settled_by"] for r in cur.fetchall()}

    def record_failsafe(self, repo: str, sha: str, state: str, now: datetime) -> bool:
        """Remember a commit's ci/failsafe-deploy state; True if it changed."""
        with self.tx() as cur:
            cur.execute("SELECT state FROM watch_failsafe WHERE repo = %s AND sha = %s", (repo, sha))
            prev = cur.fetchone()
            if prev and prev["state"] == state:
                return False
            cur.execute(
                """INSERT INTO watch_failsafe (repo, sha, state, seen_at) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (repo, sha) DO UPDATE SET state = EXCLUDED.state, seen_at = EXCLUDED.seen_at""",
                (repo, sha, state, now),
            )
            return True

    def failsafe_shas(self, repo: str, since: datetime) -> list[str]:
        """Commits the failsafe lane claimed or deployed (pending/success), newest first."""
        with self.tx() as cur:
            cur.execute(
                """SELECT sha FROM watch_failsafe WHERE repo = %s AND state IN ('pending', 'success') AND seen_at >= %s
                   ORDER BY seen_at DESC""",
                (repo, since),
            )
            return [r["sha"] for r in cur.fetchall()]

    def last_event(self, kind: str, repo: str, sha: str) -> datetime | None:
        with self.tx() as cur:
            cur.execute(
                "SELECT max(at) AS at FROM watch_events WHERE kind = %s AND repo = %s AND sha = %s",
                (kind, repo, sha),
            )
            return cur.fetchone()["at"]

    def count_events(self, kind: str, repo: str, sha: str) -> int:
        with self.tx() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM watch_events WHERE kind = %s AND repo = %s AND sha = %s",
                (kind, repo, sha),
            )
            return int(cur.fetchone()["n"])

    def recent_event(self, kind: str, message: str, within: timedelta, now: datetime | None = None) -> bool:
        """An event like this within ``within`` of ``now`` (default: the database clock)."""
        with self.tx() as cur:
            if now is None:
                cur.execute(
                    "SELECT 1 FROM watch_events WHERE kind = %s AND message = %s AND at > now() - %s LIMIT 1",
                    (kind, message, within),
                )
            else:
                cur.execute(
                    "SELECT 1 FROM watch_events WHERE kind = %s AND message = %s AND at > %s LIMIT 1",
                    (kind, message, now - within),
                )
            return cur.fetchone() is not None

    # ------------------------------------------------------------- deploy-workflow ledger

    LEDGER_FIELDS = frozenset({"phase", "state", "state_at", "disabled_by", "disabled_at", "restored_at", "last_error"})

    def ledger(self, phase: str | None = None) -> list[dict]:
        with self.tx() as cur:
            if phase:
                cur.execute("SELECT * FROM watch_gha_workflows WHERE phase = %s ORDER BY repo, workflow", (phase,))
            else:
                cur.execute("SELECT * FROM watch_gha_workflows ORDER BY repo, workflow")
            return cur.fetchall()

    def ledger_baseline(self, repo: str, workflow: str, state: str, now: datetime) -> None:
        """A fresh baseline for this on-window (replaces a finished row of an earlier one)."""
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO watch_gha_workflows (repo, workflow, phase, baseline_state, baseline_at, state, state_at)
                   VALUES (%s, %s, 'window', %s, %s, %s, %s)
                   ON CONFLICT (repo, workflow) DO UPDATE SET phase = 'window',
                       baseline_state = EXCLUDED.baseline_state, baseline_at = EXCLUDED.baseline_at,
                       state = EXCLUDED.state, state_at = EXCLUDED.state_at, disabled_by = NULL,
                       disabled_at = NULL, restored_at = NULL, last_error = NULL""",
                (repo, workflow, state, now, state, now),
            )

    def ledger_reopen(self) -> None:
        """The lane is on again before every restore finished: those rows keep their
        (active) baseline and join the new window."""
        with self.tx() as cur:
            cur.execute("UPDATE watch_gha_workflows SET phase = 'window' WHERE phase = 'restore'")

    def ledger_to_restore(self) -> list[dict]:
        """Lane off: close the window (baseline active → restore, anything else → done)
        and return the rows still to check/re-enable."""
        with self.tx() as cur:
            cur.execute(
                """UPDATE watch_gha_workflows
                   SET phase = CASE WHEN baseline_state = 'active' THEN 'restore' ELSE 'done' END
                   WHERE phase = 'window'"""
            )
            cur.execute("SELECT * FROM watch_gha_workflows WHERE phase = 'restore' ORDER BY repo, workflow")
            return cur.fetchall()

    def ledger_update(self, repo: str, workflow: str, **fields: Any) -> None:
        bad = set(fields) - self.LEDGER_FIELDS
        if bad or not fields:
            raise ValueError(f"ledger_update: bad fields {sorted(bad)}")
        cols = ", ".join(f"{k} = %({k})s" for k in fields)
        with self.tx() as cur:
            cur.execute(
                f"UPDATE watch_gha_workflows SET {cols} WHERE repo = %(_repo)s AND workflow = %(_wf)s",  # noqa: S608
                {**fields, "_repo": repo, "_wf": workflow},
            )

    def ledger_repo(self, repo: str) -> list[dict]:
        with self.tx() as cur:
            cur.execute("SELECT * FROM watch_gha_workflows WHERE repo = %s ORDER BY workflow", (repo,))
            return cur.fetchall()

    def ledger_pin(self, repo: str, workflow: str, baseline_state: str, state: str | None, now: datetime) -> None:
        """The repo became Roadrunner-first: its workflow row is owned by app.watcher.lanes
        (phase ``pinned``) until it is restored."""
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO watch_gha_workflows (repo, workflow, phase, baseline_state, baseline_at, state, state_at)
                   VALUES (%s, %s, 'pinned', %s, %s, %s, %s)
                   ON CONFLICT (repo, workflow) DO UPDATE SET phase = 'pinned',
                       baseline_state = EXCLUDED.baseline_state, baseline_at = EXCLUDED.baseline_at,
                       state = EXCLUDED.state, state_at = EXCLUDED.state_at, disabled_by = NULL,
                       disabled_at = NULL, restored_at = NULL, last_error = NULL""",
                (repo, workflow, baseline_state, now, state, now if state else None),
            )

    # ------------------------------------------------------------- Roadrunner-first lanes

    LANE_FIELDS = frozenset(
        {
            "fallback_since",
            "fallback_sha",
            "fallback_reason",
            "fallback_cause",
            "held",
            "drill_until",
            "drill_by",
            "drill_kind",
            "drill_since",
            "last_check",
        }
    )

    def lanes(self) -> list[dict]:
        with self.tx() as cur:
            cur.execute("SELECT * FROM watch_repo_lanes ORDER BY repo")
            return cur.fetchall()

    def lane(self, repo: str) -> dict | None:
        with self.tx() as cur:
            cur.execute("SELECT * FROM watch_repo_lanes WHERE lower(repo) = lower(%s)", (repo,))
            return cur.fetchone()

    def lane_set_mode(self, repo: str, mode: str, actor: str, reason: str, now: datetime) -> str:
        """Set a repo's default lane; returns the previous one. Setting ``roadrunner_first``
        (again) re-arms it: fallback state, hold and the 24 h fallback count start over.
        Logged as an event in the same transaction."""
        with self.tx() as cur:
            cur.execute("SELECT mode FROM watch_repo_lanes WHERE repo = %s FOR UPDATE", (repo,))
            prev = (cur.fetchone() or {}).get("mode") or "gha_first"
            cur.execute(
                """INSERT INTO watch_repo_lanes (repo, mode, reason, updated_by, updated_at, armed_at)
                   VALUES (%(repo)s, %(mode)s, %(reason)s, %(actor)s, %(now)s, %(armed)s)
                   ON CONFLICT (repo) DO UPDATE SET mode = EXCLUDED.mode, reason = EXCLUDED.reason,
                       updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at,
                       armed_at = EXCLUDED.armed_at, fallback_since = NULL, fallback_sha = NULL,
                       fallback_reason = NULL, fallback_cause = NULL, held = false, drill_until = NULL,
                       drill_by = NULL, drill_kind = NULL, drill_since = NULL""",
                {
                    "repo": repo,
                    "mode": mode,
                    "reason": reason,
                    "actor": actor,
                    "now": now,
                    "armed": now if mode == "roadrunner_first" else None,
                },
            )
            cur.execute(
                """INSERT INTO watch_events (at, kind, actor, repo, message, data)
                   VALUES (%s, 'lane_mode', %s, %s, %s, %s)""",
                (
                    now,
                    actor,
                    repo,
                    f"default deploy lane {prev} → {mode}: {reason}",
                    json.dumps({"from": prev, "to": mode, "reason": reason}),
                ),
            )
            return prev

    def lane_delete(self, repo: str) -> dict | None:
        """Remove a repo's lane row (it graduated to Roadrunner-primary); returns the removed row.
        Its pinned workflow ledger rows stay: the next tick restores or closes them as for any
        repo that left its lane."""
        with self.tx() as cur:
            cur.execute("DELETE FROM watch_repo_lanes WHERE lower(repo) = lower(%s) RETURNING *", (repo,))
            return cur.fetchone()

    def lane_update(self, repo: str, **fields: Any) -> None:
        bad = set(fields) - self.LANE_FIELDS
        if bad or not fields:
            raise ValueError(f"lane_update: bad fields {sorted(bad)}")
        if "last_check" in fields:
            fields["last_check"] = json.dumps(fields["last_check"], default=str)
        cols = ", ".join(f"{k} = %({k})s" for k in fields)
        with self.tx() as cur:
            cur.execute(f"UPDATE watch_repo_lanes SET {cols} WHERE repo = %(_repo)s", {**fields, "_repo": repo})  # noqa: S608

    def event_repos(self, kinds: list[str] | tuple[str, ...], since: datetime) -> set[str]:
        """Repos (lower-cased) with an event of one of ``kinds`` at or after ``since``."""
        with self.tx() as cur:
            cur.execute(
                """SELECT DISTINCT lower(repo) AS repo FROM watch_events
                   WHERE kind = ANY(%s) AND at >= %s AND repo IS NOT NULL""",
                (list(kinds), since),
            )
            return {r["repo"] for r in cur.fetchall()}

    def count_events_since(self, kind: str, repo: str, since: datetime) -> int:
        with self.tx() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM watch_events WHERE kind = %s AND repo = %s AND at >= %s",
                (kind, repo, since),
            )
            return int(cur.fetchone()["n"])

    def rr_health(self) -> dict:
        with self.tx() as cur:
            cur.execute("SELECT * FROM watch_roadrunner_health WHERE id = 1")
            return cur.fetchone() or {}

    # ------------------------------------------------------------- fleet deploy mode

    def fleet(self) -> dict:
        """The fleet-wide switch: ``roadrunner`` (lanes follow their own setting) or ``gha``
        (every Roadrunner-first lane on its GitHub Actions fallback, no auto-resume)."""
        with self.tx() as cur:
            cur.execute("SELECT * FROM watch_fleet WHERE id = 1")
            return cur.fetchone() or {"mode": "roadrunner"}

    def fleet_set(self, mode: str, actor: str, reason: str, now: datetime, data: dict | None = None) -> str:
        """Set the fleet switch; returns the previous mode. Logged (``fleet_mode``) in the same
        transaction; setting the mode it already has changes and logs nothing."""
        with self.tx() as cur:
            cur.execute("SELECT mode FROM watch_fleet WHERE id = 1 FOR UPDATE")
            prev = (cur.fetchone() or {}).get("mode") or "roadrunner"
            if prev == mode:
                return prev
            cur.execute(
                "UPDATE watch_fleet SET mode = %s, reason = %s, updated_by = %s, updated_at = %s WHERE id = 1",
                (mode, reason, actor, now),
            )
            cur.execute(
                """INSERT INTO watch_events (at, kind, actor, repo, message, data)
                   VALUES (%s, 'fleet_mode', %s, NULL, %s, %s)""",
                (
                    now,
                    actor,
                    f"fleet deploy mode {prev} → {mode}: {reason}",
                    json.dumps({"from": prev, "to": mode, "reason": reason, **(data or {})}, default=str),
                ),
            )
            return prev

    def rr_health_save(self, **fields: Any) -> None:
        ok = {
            "down",
            "bad_streak",
            "good_streak",
            "changed_at",
            "checked_at",
            "detail",
            "bad_since",
            "platform_down",
            "platform_bad_since",
            "platform_good_streak",
            "platform_changed_at",
            "platform_checked_at",
            "platform_detail",
        }
        if set(fields) - ok:
            raise ValueError(f"rr_health_save: bad fields {sorted(set(fields) - ok)}")
        cols = ", ".join(f"{k} = %({k})s" for k in fields)
        with self.tx() as cur:
            cur.execute(f"UPDATE watch_roadrunner_health SET {cols} WHERE id = 1", fields)  # noqa: S608

    # ------------------------------------------------------------- Roadrunner repos

    def roadrunner_upsert(self, row: dict, actor: str, now: datetime) -> dict:
        """Create or update a Roadrunner repo (keyed by repo); returns the stored row."""
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO roadrunner_repos (repo, mode, branch, wp_repo_id, forge_id, hook_id,
                       deploy_workflows, created_by, created_at, updated_by, updated_at)
                   VALUES (%(repo)s, %(mode)s, %(branch)s, %(wp_repo_id)s, %(forge_id)s, %(hook_id)s,
                       %(deploy_workflows)s, %(actor)s, %(now)s, %(actor)s, %(now)s)
                   ON CONFLICT (repo) DO UPDATE SET mode = EXCLUDED.mode, branch = EXCLUDED.branch,
                       wp_repo_id = EXCLUDED.wp_repo_id, forge_id = EXCLUDED.forge_id,
                       hook_id = coalesce(EXCLUDED.hook_id, roadrunner_repos.hook_id),
                       deploy_workflows = EXCLUDED.deploy_workflows,
                       updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at
                   RETURNING *""",
                {**row, "actor": actor, "now": now},
            )
            return cur.fetchone()

    def roadrunner_repos(self, mode: str | None = None) -> list[dict]:
        with self.tx() as cur:
            if mode:
                cur.execute("SELECT * FROM roadrunner_repos WHERE mode = %s ORDER BY repo", (mode,))
            else:
                cur.execute("SELECT * FROM roadrunner_repos ORDER BY repo")
            return cur.fetchall()

    def roadrunner_repo(self, repo: str) -> dict | None:
        with self.tx() as cur:
            cur.execute("SELECT * FROM roadrunner_repos WHERE lower(repo) = lower(%s)", (repo,))
            return cur.fetchone()

    def roadrunner_by_forge(self, forge_id: int) -> list[dict]:
        """Registry rows of one GitHub repository id (a renamed repo's row keeps its forge_id)."""
        with self.tx() as cur:
            cur.execute("SELECT * FROM roadrunner_repos WHERE forge_id = %s ORDER BY repo", (forge_id,))
            return cur.fetchall()

    def roadrunner_rename(self, old: str, new: str, actor: str, now: datetime) -> str | None:
        """Move a renamed/transferred repo's registry row to its canonical name, in one transaction;
        returns ``renamed``, ``merged`` (a row under the new name existed already: it wins and the
        stale old-name row is dropped) or None (no old row). created_by/created_at stay.

        Per table, for the repo string:

        * ``roadrunner_repos``, renamed: it is the live registry; a stale old-name ``primary`` row
          would keep the watcher checking (and alerting on) a name GitHub only answers by redirect.
        * ``watch_heads``, carried over (rows the new name has not seen yet): live dedupe state of
          the primary check (first sighting, settled), so the current HEAD is not re-timed/re-read.
        * ``watch_events``, left alone: the audit log records what happened under the name it had.
        * ``watch_repo_lanes`` / ``watch_gha_workflows``, left alone here: onboarding retires a
          lane under the old name (primary/ci), and pinned ledger rows are restored/closed by the
          tick under the name they were pinned with (GitHub follows the rename).
        * ``watch_failsafe``, ``watch_lane_dispatches``, ``watch_state.applied``, WATCH_REPOS /
          lane history keyed by the configured name; left alone (pruned or overwritten by use).
        * analytics tables, another subsystem, never touched here.
        """
        with self.tx() as cur:
            cur.execute("SELECT repo FROM roadrunner_repos WHERE repo = %s FOR UPDATE", (old,))
            if cur.fetchone() is None:
                return None
            cur.execute("SELECT repo FROM roadrunner_repos WHERE lower(repo) = lower(%s) AND repo <> %s", (new, old))
            if cur.fetchone() is not None:
                cur.execute("DELETE FROM roadrunner_repos WHERE repo = %s", (old,))
                outcome = "merged"
            else:
                cur.execute("UPDATE roadrunner_repos SET repo = %s WHERE repo = %s", (new, old))
                outcome = "renamed"
            cur.execute(
                """UPDATE watch_heads h SET repo = %(new)s WHERE h.repo = %(old)s AND NOT EXISTS
                       (SELECT 1 FROM watch_heads n WHERE n.repo = %(new)s AND n.sha = h.sha)""",
                {"new": new, "old": old},
            )
            cur.execute(
                """INSERT INTO watch_events (at, kind, actor, repo, message, data)
                   VALUES (%s, 'roadrunner_renamed', %s, %s, %s, %s)""",
                (now, actor, new, f"Roadrunner registry: {old} → {new} ({outcome})", json.dumps({"from": old})),
            )
            return outcome

    def roadrunner_delete(self, repo: str) -> bool:
        with self.tx() as cur:
            cur.execute("DELETE FROM roadrunner_repos WHERE lower(repo) = lower(%s) RETURNING 1", (repo,))
            return cur.fetchone() is not None

    def roadrunner_check(self, repo: str, check: dict) -> None:
        with self.tx() as cur:
            cur.execute(
                "UPDATE roadrunner_repos SET last_check = %s WHERE repo = %s",
                (json.dumps(check, default=str), repo),
            )

    # ------------------------------------------------------------- reads for the API

    def samples(self, since: datetime, limit: int = 3000) -> list[dict]:
        with self.tx() as cur:
            cur.execute(
                """SELECT at, bad, tripped, effective, mode, signals FROM watch_samples WHERE at >= %s
                   ORDER BY at DESC LIMIT %s""",
                (since, limit),
            )
            return list(reversed(cur.fetchall()))

    def latest_sample(self) -> dict | None:
        with self.tx() as cur:
            cur.execute("SELECT at, bad, tripped, effective, mode, signals FROM watch_samples ORDER BY at DESC LIMIT 1")
            return cur.fetchone()

    def claim_lane_dispatch(self, repo: str, sha: str, workflow: str, at: datetime) -> bool:
        """Atomic once-per-request claim. Ambiguous remote outcomes retain ownership."""
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO watch_lane_dispatches (repo, sha, workflow, requested_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING repo",
                (repo, sha, workflow, at),
            )
            return cur.fetchone() is not None

    def reclaim_lane_dispatch(
        self, repo: str, sha: str, workflow: str, at: datetime, *, requested_by: datetime
    ) -> bool:
        """Take an existing claim again when its send became a GitHub ghost run, once per
        claim, atomically (``retried_at``), and only a claim of that workflow requested by
        ``requested_by`` (the ghost's creation; a ghost older than the claim is not its run)."""
        with self.tx() as cur:
            cur.execute(
                "UPDATE watch_lane_dispatches SET requested_at=%s, retried_at=%s "
                "WHERE repo=%s AND sha=%s AND workflow=%s AND requested_at <= %s AND retried_at IS NULL "
                "RETURNING repo",
                (at, at, repo, sha, workflow, requested_by),
            )
            return cur.fetchone() is not None

    def release_lane_dispatch(self, repo: str, sha: str) -> None:
        """Only for a definitive rejection before any external deploy was created."""
        with self.tx() as cur:
            cur.execute("DELETE FROM watch_lane_dispatches WHERE repo=%s AND sha=%s", (repo, sha))

    def events(
        self,
        since: datetime | None = None,
        limit: int = 200,
        kinds: list[str] | None = None,
        exclude: list[str] | None = None,
    ) -> list[dict]:
        q = "SELECT id, at, kind, actor, repo, sha, message, data FROM watch_events WHERE true"
        args: list[Any] = []
        if since is not None:
            q += " AND at >= %s"
            args.append(since)
        if kinds:
            q += " AND kind = ANY(%s)"
            args.append(kinds)
        if exclude:
            q += " AND NOT (kind = ANY(%s))"
            args.append(exclude)
        q += " ORDER BY at DESC, id DESC LIMIT %s"
        args.append(limit)
        with self.tx() as cur:
            cur.execute(q, args)
            return cur.fetchall()

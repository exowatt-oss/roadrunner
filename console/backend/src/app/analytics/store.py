"""Analytics history in the app's Postgres (same DSN and pooler rules as the
watcher: short explicit transactions, no session SET, no prepared statements,
a lease row instead of a long transaction).

Tables (``an_*``, created idempotently by :meth:`AnalyticsStore.migrate`):

* ``an_state``      , one row: collector lease + last wide syncs.
* ``an_repos``      , Woodpecker repos seen, with the 30-day backfill mark.
* ``an_pipelines``  , one row per Woodpecker pipeline: timings, CI cache state,
  deploy outcome, and the workflow/step tree (epoch seconds, compact).
* ``an_traces``     , one row per Dagger trace: span/op/cached counts.
* ``an_trace_snaps``, the normalised trace itself (gzip JSON), so a run's trace
  outlives Tempo's own retention (14 days).
* ``an_gha_runs``   , GitHub Actions CI/deploy workflow runs of the same repos.
* ``an_samples``    , one row per minute: engine host, Woodpecker queue.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

from app.watcher.store import normalise_dsn

SCHEMA = """
CREATE TABLE IF NOT EXISTS an_state (
    id              integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    lease_owner     text,
    lease_until     timestamptz,
    gha_synced_at   timestamptz,
    traces_wide_at  timestamptz,
    updated_at      timestamptz NOT NULL DEFAULT now()
);
INSERT INTO an_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
CREATE TABLE IF NOT EXISTS an_repos (
    repo_id       integer PRIMARY KEY,
    full_name     text NOT NULL,
    backfilled_at timestamptz,
    seen_at       timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS an_pipelines (
    repo_id        integer NOT NULL,
    number         integer NOT NULL,
    repo           text NOT NULL,
    event          text,
    status         text NOT NULL,
    branch         text,
    commit         text,
    created        timestamptz,
    started        timestamptz,
    finished       timestamptz,
    queue_s        double precision,
    duration_s     double precision,
    ci_s           double precision,
    ci_state       text,
    deploy_s       double precision,
    deploy_outcome text,
    workflows      jsonb NOT NULL DEFAULT '[]'::jsonb,
    complete       boolean NOT NULL DEFAULT false,
    attempts       integer NOT NULL DEFAULT 0,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo_id, number)
);
CREATE INDEX IF NOT EXISTS an_pipelines_created_idx ON an_pipelines (created DESC);
-- Run identity for the console's cross-repo lists (added after the first release;
-- meta_v marks rows whose identity columns are filled).
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS message text;
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS author text;
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS avatar text;
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS ref text;
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS refspec text;
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS trigger text;
ALTER TABLE an_pipelines ADD COLUMN IF NOT EXISTS meta_v integer;
-- GitHub Actions pass cursor: the last repo synced by a pass that ran out of budget.
ALTER TABLE an_state ADD COLUMN IF NOT EXISTS gha_cursor text;
CREATE TABLE IF NOT EXISTS an_traces (
    trace_id    text PRIMARY KEY,
    repo        text,
    pipeline    text,
    workflow    text,
    root        text,
    started     timestamptz,
    duration_ms double precision,
    spans       integer,
    ops         integer,
    cached      integer,
    ok          boolean NOT NULL DEFAULT false,
    attempts    integer NOT NULL DEFAULT 0,
    fetched_at  timestamptz
);
CREATE INDEX IF NOT EXISTS an_traces_started_idx ON an_traces (started DESC);
CREATE TABLE IF NOT EXISTS an_trace_snaps (
    trace_id    text PRIMARY KEY,
    repo        text,
    pipeline    text,
    root        text,
    service     text,
    started     timestamptz,
    duration_ms double precision,
    span_count  integer,
    data        bytea NOT NULL,
    stored_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS an_trace_snaps_pipeline_idx ON an_trace_snaps (pipeline, repo);
CREATE INDEX IF NOT EXISTS an_trace_snaps_started_idx ON an_trace_snaps (started DESC);
CREATE TABLE IF NOT EXISTS an_gha_runs (
    repo           text NOT NULL,
    run_id         bigint NOT NULL,
    attempt        integer NOT NULL DEFAULT 1,
    workflow       text NOT NULL,
    kind           text NOT NULL,
    event          text,
    status         text,
    conclusion     text,
    created_at     timestamptz,
    run_started_at timestamptz,
    updated_at     timestamptz,
    head_sha       text,
    branch         text,
    PRIMARY KEY (repo, run_id)
);
CREATE INDEX IF NOT EXISTS an_gha_runs_created_idx ON an_gha_runs (created_at DESC);
CREATE TABLE IF NOT EXISTS an_samples (
    at   timestamptz PRIMARY KEY,
    data jsonb NOT NULL
);
"""

PIPELINE_COLS = (
    "repo_id",
    "number",
    "repo",
    "event",
    "status",
    "branch",
    "commit",
    "created",
    "started",
    "finished",
    "queue_s",
    "duration_s",
    "ci_s",
    "ci_state",
    "deploy_s",
    "deploy_outcome",
    "workflows",
    "complete",
    "message",
    "author",
    "avatar",
    "ref",
    "refspec",
    "trigger",
    "meta_v",
)
SNAP_DAYS = 14
META_COLS = ("message", "author", "avatar", "ref", "refspec", "trigger", "meta_v")
META_V = 1
GHA_COLS = (
    "repo",
    "run_id",
    "attempt",
    "workflow",
    "kind",
    "event",
    "status",
    "conclusion",
    "created_at",
    "run_started_at",
    "updated_at",
    "head_sha",
    "branch",
)


def _upsert_sql(table: str, cols: tuple[str, ...], key: tuple[str, ...]) -> str:
    names = ", ".join(cols)
    vals = ", ".join(["%s"] * len(cols))
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in key)
    return f"INSERT INTO {table} ({names}) VALUES ({vals}) ON CONFLICT ({', '.join(key)}) DO UPDATE SET {sets}"


class AnalyticsStore:
    def __init__(self, dsn: str):
        self.dsn = normalise_dsn(dsn)
        self.owner = f"collect-{uuid.uuid4().hex[:12]}"

    @contextmanager
    def tx(self) -> Iterator[psycopg.Cursor]:
        with psycopg.connect(self.dsn, prepare_threshold=None, connect_timeout=8, row_factory=dict_row) as conn:
            with conn.transaction(), conn.cursor() as cur:
                yield cur

    def migrate(self) -> None:
        with self.tx() as cur:
            cur.execute(SCHEMA)

    # ------------------------------------------------------------- lease + state

    def acquire_lease(self, ttl: timedelta = timedelta(seconds=58)) -> bool:
        with self.tx() as cur:
            cur.execute(
                """UPDATE an_state SET lease_owner = %s, lease_until = now() + %s
                   WHERE id = 1 AND (lease_until IS NULL OR lease_until < now() OR lease_owner = %s)
                   RETURNING 1""",
                (self.owner, ttl, self.owner),
            )
            return cur.fetchone() is not None

    def release_lease(self) -> None:
        with self.tx() as cur:
            cur.execute("UPDATE an_state SET lease_until = NULL WHERE id = 1 AND lease_owner = %s", (self.owner,))

    def state(self) -> dict:
        with self.tx() as cur:
            cur.execute("SELECT gha_synced_at, traces_wide_at, gha_cursor FROM an_state WHERE id = 1")
            return cur.fetchone() or {}

    def mark(self, field: str, at: datetime) -> None:
        if field not in ("gha_synced_at", "traces_wide_at"):
            raise ValueError(field)
        with self.tx() as cur:
            cur.execute(f"UPDATE an_state SET {field} = %s, updated_at = now() WHERE id = 1", (at,))

    def set_gha_cursor(self, repo: str | None) -> None:
        with self.tx() as cur:
            cur.execute("UPDATE an_state SET gha_cursor = %s, updated_at = now() WHERE id = 1", (repo,))

    # ------------------------------------------------------------- repos

    def repos(self) -> dict[int, dict]:
        with self.tx() as cur:
            cur.execute("SELECT repo_id, full_name, backfilled_at FROM an_repos")
            return {r["repo_id"]: r for r in cur.fetchall()}

    def see_repo(self, repo_id: int, full_name: str, at: datetime) -> None:
        with self.tx() as cur:
            cur.execute(
                """INSERT INTO an_repos (repo_id, full_name, seen_at) VALUES (%s, %s, %s)
                   ON CONFLICT (repo_id) DO UPDATE SET full_name = EXCLUDED.full_name, seen_at = EXCLUDED.seen_at""",
                (repo_id, full_name, at),
            )

    def mark_backfilled(self, repo_id: int, at: datetime) -> None:
        with self.tx() as cur:
            cur.execute("UPDATE an_repos SET backfilled_at = %s WHERE repo_id = %s", (at, repo_id))

    # ------------------------------------------------------------- pipelines

    def pipeline_index(self, repo_id: int) -> dict[int, dict]:
        """number → {status, complete, attempts} for one repo."""
        with self.tx() as cur:
            cur.execute(
                "SELECT number, status, complete, attempts, meta_v FROM an_pipelines WHERE repo_id = %s",
                (repo_id,),
            )
            return {r["number"]: r for r in cur.fetchall()}

    def upsert_pipeline(self, row: dict[str, Any]) -> None:
        vals = [json.dumps(row[c]) if c == "workflows" else row.get(c) for c in PIPELINE_COLS]
        sql = _upsert_sql("an_pipelines", PIPELINE_COLS, ("repo_id", "number"))
        sql = sql.replace("complete = EXCLUDED.complete", "complete = EXCLUDED.complete, updated_at = now()")
        with self.tx() as cur:
            cur.execute(sql, vals)

    def update_meta(self, repo_id: int, number: int, meta: dict[str, Any]) -> None:
        """Fill the identity columns of an already-complete row (no log re-read)."""
        sets = ", ".join(f"{c} = %s" for c in META_COLS)
        with self.tx() as cur:
            cur.execute(
                f"UPDATE an_pipelines SET {sets} WHERE repo_id = %s AND number = %s",
                [meta.get(c) for c in META_COLS] + [repo_id, number],
            )

    def runs(
        self,
        since: datetime,
        *,
        repo_id: int | None = None,
        limit: int = 50,
        before: tuple[datetime, int, int] | None = None,
    ) -> list[dict]:
        """Newest-first pipeline rows for the run lists (keyset paging on created)."""
        where = ["created >= %s"]
        args: list[Any] = [since]
        if repo_id is not None:
            where.append("repo_id = %s")
            args.append(repo_id)
        if before is not None:
            where.append("(created, repo_id, number) < (%s, %s, %s)")
            args.extend(before)
        args.append(limit)
        with self.tx() as cur:
            cur.execute(
                f"SELECT * FROM an_pipelines WHERE {' AND '.join(where)} "
                "ORDER BY created DESC, repo_id DESC, number DESC LIMIT %s",
                args,
            )
            return cur.fetchall()

    def rows_for(self, pairs: list[tuple[int, int]]) -> dict[tuple[int, int], dict]:
        """(repo_id, number) → row, for enriching live Woodpecker lists."""
        if not pairs:
            return {}
        with self.tx() as cur:
            cur.execute(
                "SELECT p.* FROM an_pipelines p JOIN unnest(%s::int[], %s::int[]) AS k(r, n) "
                "ON p.repo_id = k.r AND p.number = k.n",
                ([r for r, _ in pairs], [n for _, n in pairs]),
            )
            return {(r["repo_id"], r["number"]): r for r in cur.fetchall()}

    def messages_for(self, shas: list[str]) -> dict[str, str]:
        """commit → its message from a webhook pipeline (manual pipelines only say "MANUAL PIPELINE")."""
        if not shas:
            return {}
        with self.tx() as cur:
            cur.execute(
                """SELECT DISTINCT ON (commit) commit, message FROM an_pipelines
                   WHERE commit = ANY(%s) AND message IS NOT NULL AND message NOT ILIKE 'manual pipeline%%'
                   ORDER BY commit, created""",
                (list(set(shas)),),
            )
            return {r["commit"]: r["message"] for r in cur.fetchall()}

    def first_deploys(self) -> dict[int, int]:
        """repo_id → number of the repo's first failsafe deploy, when history reaches back to #1–3."""
        with self.tx() as cur:
            cur.execute(
                """SELECT repo_id, min(number) AS lo,
                          min(number) FILTER (WHERE deploy_outcome = 'deployed') AS first
                   FROM an_pipelines GROUP BY repo_id"""
            )
            return {r["repo_id"]: r["first"] for r in cur.fetchall() if r["first"] is not None and r["lo"] <= 3}

    def bump_attempt(self, repo_id: int, number: int) -> None:
        with self.tx() as cur:
            cur.execute(
                "UPDATE an_pipelines SET attempts = attempts + 1 WHERE repo_id = %s AND number = %s",
                (repo_id, number),
            )

    def pipelines(self, since: datetime) -> list[dict]:
        with self.tx() as cur:
            cur.execute(
                f"SELECT {', '.join(PIPELINE_COLS)} FROM an_pipelines WHERE created >= %s ORDER BY created",
                (since,),
            )
            return cur.fetchall()

    # ------------------------------------------------------------- traces

    def trace_ids(self, since: datetime) -> dict[str, dict]:
        with self.tx() as cur:
            cur.execute("SELECT trace_id, ok, attempts FROM an_traces WHERE started >= %s", (since,))
            return {r["trace_id"]: r for r in cur.fetchall()}

    # ------------------------------------------------------------- trace snapshots

    def put_snap(self, row: dict[str, Any]) -> None:
        cols = ("trace_id", "repo", "pipeline", "root", "service", "started", "duration_ms", "span_count", "data")
        sql = _upsert_sql("an_trace_snaps", cols, ("trace_id",))
        with self.tx() as cur:
            cur.execute(sql, [row.get(c) for c in cols])

    def snap_ids(self, since: datetime) -> set[str]:
        with self.tx() as cur:
            cur.execute("SELECT trace_id FROM an_trace_snaps WHERE started >= %s", (since,))
            return {r["trace_id"] for r in cur.fetchall()}

    def get_snap(self, trace_id: str) -> bytes | None:
        with self.tx() as cur:
            cur.execute("SELECT data FROM an_trace_snaps WHERE trace_id = %s", (trace_id,))
            r = cur.fetchone()
            return bytes(r["data"]) if r else None

    def snaps_for(self, pipeline: str, repo: str | None = None) -> list[dict]:
        """Snapshot summaries of one Woodpecker pipeline (repo matched on owner/name or name)."""
        with self.tx() as cur:
            cur.execute(
                """SELECT trace_id, repo, pipeline, root, service, started, duration_ms, span_count
                   FROM an_trace_snaps WHERE pipeline = %s ORDER BY started DESC LIMIT 50""",
                (pipeline,),
            )
            rows = cur.fetchall()
        if repo:
            want = {repo.lower(), repo.lower().rsplit("/", 1)[-1]}
            rows = [r for r in rows if (r.get("repo") or "").lower() in want]
        return rows

    def upsert_trace(self, row: dict[str, Any]) -> None:
        cols = (
            "trace_id",
            "repo",
            "pipeline",
            "workflow",
            "root",
            "started",
            "duration_ms",
            "spans",
            "ops",
            "cached",
            "ok",
            "fetched_at",
        )
        sql = _upsert_sql("an_traces", cols, ("trace_id",))
        sql = sql.replace(
            "fetched_at = EXCLUDED.fetched_at", "fetched_at = EXCLUDED.fetched_at, attempts = an_traces.attempts + 1"
        )
        with self.tx() as cur:
            cur.execute(sql, [row.get(c) for c in cols])

    def traces(self, since: datetime) -> list[dict]:
        with self.tx() as cur:
            cur.execute(
                """SELECT trace_id, repo, pipeline, workflow, root, started, duration_ms, spans, ops, cached
                   FROM an_traces WHERE ok AND started >= %s ORDER BY started""",
                (since,),
            )
            return cur.fetchall()

    # ------------------------------------------------------------- GitHub Actions

    def upsert_gha_runs(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        sql = _upsert_sql("an_gha_runs", GHA_COLS, ("repo", "run_id"))
        with self.tx() as cur:
            cur.executemany(sql, [[r.get(c) for c in GHA_COLS] for r in rows])

    def gha_runs(self, since: datetime) -> list[dict]:
        with self.tx() as cur:
            cur.execute(
                f"SELECT {', '.join(GHA_COLS)} FROM an_gha_runs WHERE created_at >= %s ORDER BY created_at",
                (since,),
            )
            return cur.fetchall()

    def gha_workflow_keys(self) -> set[tuple[str, str]]:
        """(repo, workflow file), lower-cased, that already have runs stored."""
        with self.tx() as cur:
            cur.execute("SELECT DISTINCT lower(repo) AS r, lower(workflow) AS w FROM an_gha_runs")
            return {(r["r"], r["w"]) for r in cur.fetchall()}

    def gha_repos(self) -> set[str]:
        with self.tx() as cur:
            cur.execute("SELECT DISTINCT repo FROM an_gha_runs")
            return {r["repo"] for r in cur.fetchall()}

    # ------------------------------------------------------------- samples

    def add_sample(self, at: datetime, data: dict[str, Any]) -> None:
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO an_samples (at, data) VALUES (%s, %s) ON CONFLICT (at) DO UPDATE SET data = EXCLUDED.data",
                (at, json.dumps(data)),
            )

    def samples(self, since: datetime) -> list[dict]:
        with self.tx() as cur:
            cur.execute("SELECT at, data FROM an_samples WHERE at >= %s ORDER BY at", (since,))
            return cur.fetchall()

    def latest_sample(self) -> dict | None:
        with self.tx() as cur:
            cur.execute("SELECT at, data FROM an_samples ORDER BY at DESC LIMIT 1")
            return cur.fetchone()

    # ------------------------------------------------------------- retention

    def prune(self, keep_days: int) -> None:
        with self.tx() as cur:
            cur.execute("DELETE FROM an_samples WHERE at < now() - make_interval(days => %s)", (keep_days,))
            cur.execute("DELETE FROM an_pipelines WHERE created < now() - make_interval(days => %s)", (keep_days,))
            cur.execute("DELETE FROM an_traces WHERE started < now() - make_interval(days => %s)", (keep_days,))
            cur.execute("DELETE FROM an_trace_snaps WHERE started < now() - make_interval(days => %s)", (SNAP_DAYS,))
            cur.execute("DELETE FROM an_gha_runs WHERE created_at < now() - make_interval(days => %s)", (keep_days,))

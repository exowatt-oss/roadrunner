"""Analytics: pure classifiers + aggregations, the API without a database, and
(with ROADRUNNER_TEST_DATABASE_URL, native Postgres only) one collector pass against
fake Woodpecker / Tempo / node-exporter upstreams."""

from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest

from app.analytics import classify, report
from app.analytics.collect import node_sample, pipeline_row, run_collect, trace_counts
from app.analytics.store import AnalyticsStore
from app.config import Settings

NOW = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)


# ----------------------------------------------------------------- classify


def test_deploy_outcome_reads_interlock_verdicts():
    assert classify.deploy_outcome(["x", "interlock: deployed"]) == classify.DEPLOYED
    assert classify.deploy_outcome(["interlock: skipped (GitHub Actions deployed it)"]) == classify.SKIPPED
    assert (
        classify.deploy_outcome(["ci_failsafe_deploy=off: GitHub Actions owns deploys; nothing to do."]) == classify.OFF
    )
    assert classify.deploy_outcome(["boom"], "failure") == classify.FAILED
    assert classify.deploy_outcome([]) == classify.UNKNOWN


def test_step_cache_state_from_dagger_progress():
    cold = [
        "\x1b[95m10  : \x1b[0mci CACHED [0.0s]",
        "11  : [5.4s] | dep cache: miss registry.example.com/cache/reports/deps:uv; building and publishing",
        "11  : Ci.pythonUv DONE [19.0s]",
    ]
    warm = [
        "11  : [5.4s] | dep cache: hit registry.example.com/cache/reports/deps:npm",
        "11  : Ci.npm DONE [27.1s]",
    ]
    cached = ["8   : address DONE [0.0s]", "12  : ci CACHED [0.0s]", "13  : Ci.ci CACHED [0.0s]"]
    nested = ["11  : ReportsCi.backend DONE [1m53s]", "12  : ┆ Container.withExec CACHED [0.0s]"]
    assert classify.step_cache_state(cold) == classify.COLD
    assert classify.step_cache_state(warm) == classify.WARM
    assert classify.step_cache_state(cached) == classify.CACHED
    assert classify.step_cache_state(nested) == classify.RAN
    assert classify.step_cache_state(["npm test", "ok"]) is None
    assert classify.ci_cache_state([classify.CACHED, classify.COLD, None]) == classify.COLD
    assert classify.ci_cache_state([classify.CACHED, classify.CACHED]) == classify.CACHED
    assert classify.ci_cache_state([None]) is None


def test_gha_kind_and_overrides():
    assert classify.gha_kind(".github/workflows/tests.yml") == "ci"
    assert classify.gha_kind(".github/workflows/deploy-app.yml") == "deploy"
    assert classify.gha_kind(".github/workflows/ecr-image.yml") == "deploy"
    assert classify.gha_kind(".github/workflows/deploy-docs.yml") is None
    assert classify.gha_kind(".github/workflows/security-scan.yml") is None
    ov = classify.parse_gha_overrides("acme-org/x=ci:checks.yml|lint.yml;deploy:ship.yml, bad, y=nope:z.yml")
    assert ov == {"acme-org/x": {"checks.yml": "ci", "lint.yml": "ci", "ship.yml": "deploy"}}
    assert classify.gha_kind("checks.yml", ov["acme-org/x"]) == "ci"


# ----------------------------------------------------------------- mapping


def _wp_pipeline(number: int, created: datetime, *, status="success", ci_s=60, deploy_s=None, queue_s=5, event="push"):
    start = created + timedelta(seconds=queue_s)
    ci_end = start + timedelta(seconds=ci_s)
    wfs = [
        {
            "id": number * 10,
            "pid": 1,
            "name": "ci",
            "state": status,
            "started": int(start.timestamp()),
            "finished": int(ci_end.timestamp()),
            "children": [
                {
                    "id": number * 100 + 1,
                    "pid": 2,
                    "name": "clone",
                    "type": "clone",
                    "state": "success",
                    "started": int(start.timestamp()),
                    "finished": int(start.timestamp()) + 2,
                },
                {
                    "id": number * 100 + 2,
                    "pid": 3,
                    "name": "backend",
                    "type": "commands",
                    "state": status,
                    "started": int(start.timestamp()) + 2,
                    "finished": int(ci_end.timestamp()),
                },
            ],
        }
    ]
    end = ci_end
    if deploy_s is not None:
        d_end = ci_end + timedelta(seconds=deploy_s)
        wfs.append(
            {
                "id": number * 10 + 1,
                "pid": 4,
                "name": "deploy",
                "state": "success",
                "started": int(ci_end.timestamp()),
                "finished": int(d_end.timestamp()),
                "children": [
                    {
                        "id": number * 100 + 3,
                        "pid": 5,
                        "name": "failsafe-deploy",
                        "type": "commands",
                        "state": "success",
                        "started": int(ci_end.timestamp()),
                        "finished": int(d_end.timestamp()),
                    }
                ],
            }
        )
        end = d_end
    return {
        "number": number,
        "status": status,
        "event": event,
        "branch": "main",
        "commit": "a" * 40,
        "created": int(created.timestamp()),
        "started": int(start.timestamp()),
        "finished": int(end.timestamp()),
        "workflows": wfs,
    }


def test_pipeline_row_timings():
    row = pipeline_row(4, "acme-org/p3", _wp_pipeline(6, NOW, ci_s=99, deploy_s=59, queue_s=120))
    assert row["queue_s"] == 120
    assert row["ci_s"] == 99
    assert row["deploy_s"] == 59
    assert row["duration_s"] == 158
    assert [w["n"] for w in row["workflows"]] == ["ci", "deploy"]
    assert row["workflows"][0]["steps"][1]["n"] == "backend"


def test_node_sample_and_trace_counts():
    text = "\n".join(
        [
            'node_cpu_seconds_total{cpu="0",mode="idle"} 90',
            'node_cpu_seconds_total{cpu="0",mode="user"} 10',
            'node_cpu_seconds_total{cpu="1",mode="idle"} 80',
            'node_cpu_seconds_total{cpu="1",mode="iowait"} 20',
            "node_memory_MemTotal_bytes 100",
            "node_memory_MemAvailable_bytes 25",
            'node_filesystem_size_bytes{mountpoint="/"} 1000',
            'node_filesystem_avail_bytes{mountpoint="/"} 400',
            'node_filesystem_size_bytes{mountpoint="/boot/efi"} 5',
            "node_load1 1.5",
            'node_systemd_unit_state{name="dagger-engine.service",state="active",type="simple"} 1',
            'node_systemd_unit_state{name="woodpecker-agent@1.service",state="active",type="simple"} 1',
            'node_systemd_unit_state{name="woodpecker-agent@2.service",state="failed",type="simple"} 0',
            'ci_mirror_last_success_timestamp_seconds{repo="a"} 100',
            'ci_mirror_last_success_timestamp_seconds{repo="b"} 50',
        ]
    )
    n = node_sample(text)
    assert n["cpu_total"] == 200 and n["cpu_idle"] == 170 and n["cpu_iowait"] == 20 and n["ncpu"] == 2
    assert n["disk_total"] == 1000 and n["disk_avail"] == 400
    assert n["engine_active"] == 1 and n["agents_active"] == 1 and n["mirror_oldest"] == 50
    trace = {
        "batches": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {"attributes": [{"key": "dagger.io/dag.digest", "value": {"stringValue": "x"}}]},
                            {
                                "attributes": [
                                    {"key": "dagger.io/dag.digest", "value": {"stringValue": "y"}},
                                    {"key": "dagger.io/dag.cached", "value": {"boolValue": True}},
                                ]
                            },
                            {"attributes": []},
                        ]
                    }
                ]
            }
        ]
    }
    assert trace_counts(trace) == {"spans": 3, "ops": 2, "cached": 1}


# ----------------------------------------------------------------- report


def _rows():
    rows = []
    for i in range(10):
        created = NOW - timedelta(days=i % 9, hours=1)
        p = pipeline_row(1, "acme-apps/web-app", _wp_pipeline(i + 1, created, ci_s=30 + i * 10, queue_s=i))
        p["ci_state"] = classify.COLD if i == 0 else classify.WARM
        rows.append(p)
    failed = pipeline_row(1, "acme-apps/web-app", _wp_pipeline(11, NOW - timedelta(hours=2), status="failure"))
    deployed = pipeline_row(2, "acme-org/p3", _wp_pipeline(3, NOW - timedelta(hours=3), deploy_s=55))
    deployed["deploy_outcome"] = classify.DEPLOYED
    noop = pipeline_row(2, "acme-org/p3", _wp_pipeline(4, NOW - timedelta(hours=1), deploy_s=4))
    noop["deploy_outcome"] = classify.OFF
    return rows + [failed, deployed, noop]


REPOS = {1: "acme-apps/web-app", 2: "acme-org/p3", 3: "acme-org/idle"}


def test_fleet_rates_durations_and_failsafe_counts():
    out, totals = report.fleet(_rows(), REPOS, NOW, 7)
    by = {r.name: r for r in out}
    ui = by["web-app"]
    # created within 7 days: offsets 0..6 days → 8 of the 10 + the failure
    assert ui.runs == 9 and ui.finished == 9
    assert ui.success_rate == pytest.approx(8 / 9)
    assert ui.success_rate_30d == pytest.approx(10 / 11)
    assert ui.ci_cold.n == 1 and ui.ci_warm.n == 7
    assert ui.failsafe_deploys == 0
    p3 = by["p3"]
    assert p3.failsafe_deploys == 1 and p3.deploy.n == 1 and p3.deploy.p50 == 55  # the no-op is not a deploy
    assert by["idle"].runs == 0 and by["idle"].last is None
    assert out[-1].name == "idle"
    assert len(ui.daily) == 8 and sum(d.runs for d in ui.daily) == 9
    assert totals.failsafe_deploys == 1 and totals.cold == 1


def test_concurrency_sweep_counts_overlap_and_cap():
    since = NOW - timedelta(hours=1)
    rows = []
    for i in range(3):  # three 10-minute workflows starting together
        p = pipeline_row(1, "r/a", _wp_pipeline(i + 1, since + timedelta(minutes=5), ci_s=600, queue_s=0))
        rows.append(p)
    c = report.concurrency(rows, since, NOW, cap=2, bucket_s=900)
    assert c.peak == 3
    assert c.series[0].running_max == 3
    assert c.at_cap_share == pytest.approx(600 / 3600, rel=0.01)
    assert c.busy_share == pytest.approx(600 / 3600, rel=0.01)


def test_cache_stats_join_traces_to_runs():
    rows = _rows()
    traces = [
        {"repo": "web-app", "pipeline": "1", "workflow": "ci", "ops": 40, "cached": 30},
        {"repo": "web-app", "pipeline": "1", "workflow": "ci", "ops": 10, "cached": 0},
        {"repo": "web-app", "pipeline": "1", "workflow": "deploy", "ops": 99, "cached": 0},
        {"repo": "unknown", "pipeline": "manual", "workflow": None, "ops": 5, "cached": 5},
    ]
    c = report.cache_stats(traces, rows, REPOS, NOW - timedelta(days=7))
    assert c.ops == 50 and c.cached == 30 and c.ratio == pytest.approx(0.6)
    assert c.points[0].number == 1


def test_lanes_side_by_side():
    gha = [
        {
            "repo": "acme-org/p3",
            "run_id": 1,
            "kind": "ci",
            "workflow": "tests.yml",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "created_at": NOW - timedelta(hours=5),
            "run_started_at": NOW - timedelta(hours=5),
            "updated_at": NOW - timedelta(hours=5) + timedelta(seconds=120),
        },
        {
            "repo": "acme-org/p3",
            "run_id": 2,
            "kind": "deploy",
            "workflow": "deploy-app.yml",
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "created_at": NOW - timedelta(hours=5),
            "run_started_at": NOW - timedelta(hours=5),
            "updated_at": NOW - timedelta(hours=4),
        },
    ]
    out = {r.name: r for r in report.lanes(_rows(), gha, REPOS, NOW - timedelta(days=7))}
    assert out["p3"].gha_ci.p50 == 120 and out["p3"].gha_ci.workflows == ["tests.yml"]
    assert out["p3"].gha_deploy.n == 0  # PR-event deploy-workflow runs are validations
    assert out["p3"].wp_deploy.n == 1 and out["p3"].wp_deploy.p50 == 55


def test_engine_series_cpu_from_counter_deltas():
    samples = [
        {"at": NOW, "data": {"node": {"cpu_total": 100, "cpu_idle": 80, "mem_total": 10, "mem_avail": 4}}},
        {
            "at": NOW + timedelta(minutes=1),
            "data": {
                "node": {
                    "cpu_total": 200,
                    "cpu_idle": 130,
                    "cpu_iowait": 0,
                    "mem_total": 10,
                    "mem_avail": 5,
                    "disk_total": 100,
                    "disk_avail": 40,
                },
                "wp": {"running": 3, "workers": 7},
            },
        },
    ]
    pts, bucket, latest, peaks = report.engine_series(samples)
    assert pts[0].cpu_pct is None and pts[1].cpu_pct == pytest.approx(50)
    assert latest.cpu_pct == pytest.approx(50) and latest.disk_used == 60 and latest.workers == 10
    assert peaks["mem_pct"] == pytest.approx(60) and bucket == 60


# ----------------------------------------------------------------- API (no database)


def test_analytics_api_without_database(auth_client):
    for path in ("/api/analytics/fleet", "/api/analytics/timing", "/api/analytics/lanes"):
        r = auth_client.get(path, params={"days": 7})
        assert r.status_code == 200, path
        assert r.json()["configured"] is False
    r = auth_client.get("/api/analytics/engine", params={"hours": 24})
    assert r.status_code == 200 and r.json()["configured"] is False
    assert auth_client.get("/api/analytics/fleet", params={"days": 90}).status_code == 422


def test_analytics_api_requires_auth(client):
    assert client.get("/api/analytics/fleet").status_code == 401


# ----------------------------------------------------------------- one collector pass (native Postgres)

BASE = os.environ.get("ROADRUNNER_TEST_DATABASE_URL")


@pytest.fixture()
def dsn():
    if not BASE:
        pytest.skip("ROADRUNNER_TEST_DATABASE_URL not set")
    name = f"rr_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    yield BASE.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def _fake_upstreams(now: datetime):
    p1 = _wp_pipeline(1, now - timedelta(hours=3), ci_s=40, deploy_s=60)
    p2 = _wp_pipeline(2, now - timedelta(hours=2), ci_s=20)
    p2["event"] = "pull_request"
    p2["workflows"] = p2["workflows"][:1]
    logs = {
        102: ["11  : [1s] | dep cache: miss x; building", "11  : Ci.npm DONE [30s]"],
        103: ["interlock: deployed"],
        202: ["12  : ci CACHED [0.0s]", "13  : Ci.npm CACHED [0.0s]"],
    }
    trace_start = int((now - timedelta(hours=2)).timestamp() * 1e9)

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.url.host == "wp":
            assert req.headers["Authorization"] == "Bearer t"
            if path == "/api/user/repos":
                return httpx.Response(200, json=[{"id": 7, "full_name": "acme-org/demo", "active": True}])
            if path == "/api/repos/7/pipelines":
                return httpx.Response(200, json=[p2, p1])
            if path == "/api/repos/7/pipelines/1":
                return httpx.Response(200, json=p1)
            if path == "/api/repos/7/pipelines/2":
                return httpx.Response(200, json=p2)
            if path.startswith("/api/repos/7/logs/"):
                step = int(path.rsplit("/", 1)[-1])
                return httpx.Response(
                    200, json=[{"line": i, "data": _b64(t)} for i, t in enumerate(logs.get(step, []))]
                )
            if path == "/api/queue/info":
                return httpx.Response(200, json={"stats": {"worker_count": 10, "running_count": 2, "pending_count": 1}})
        if req.url.host == "node":
            return httpx.Response(200, text='node_cpu_seconds_total{cpu="0",mode="idle"} 5\nnode_load1 0.5\n')
        if req.url.host == "tempo":
            if path == "/api/search":
                return httpx.Response(
                    200,
                    json={
                        "traces": [
                            {
                                "traceID": "abc",
                                "rootServiceName": "dagger-woodpecker",
                                "startTimeUnixNano": str(trace_start),
                                "durationMs": 30000,
                                "spanSets": [
                                    {
                                        "spans": [
                                            {
                                                "attributes": [
                                                    {"key": "repo", "value": {"stringValue": "demo"}},
                                                    {"key": "woodpecker.pipeline", "value": {"stringValue": "1"}},
                                                    {"key": "woodpecker.workflow", "value": {"stringValue": "ci"}},
                                                ]
                                            }
                                        ]
                                    }
                                ],
                            }
                        ]
                    },
                )
            if path == "/api/traces/abc":
                return httpx.Response(
                    200,
                    json={
                        "batches": [
                            {
                                "scopeSpans": [
                                    {
                                        "spans": [
                                            {
                                                "attributes": [
                                                    {"key": "dagger.io/dag.digest", "value": {"stringValue": "d"}},
                                                    {"key": "dagger.io/dag.cached", "value": {"boolValue": True}},
                                                ]
                                            },
                                            {
                                                "attributes": [
                                                    {"key": "dagger.io/dag.digest", "value": {"stringValue": "e"}}
                                                ]
                                            },
                                        ]
                                    }
                                ]
                            }
                        ]
                    },
                )
        return httpx.Response(404, json={"path": path})

    return handler


def test_collector_pass_then_reports(dsn):
    now = datetime.now(UTC).replace(microsecond=0)
    s = Settings(
        database_url=dsn,
        woodpecker_url="http://wp",
        woodpecker_token="t",
        tempo_url="http://tempo",
        engine_node_exporter_url="http://node",
    )
    store = AnalyticsStore(dsn)
    client = httpx.Client(transport=httpx.MockTransport(_fake_upstreams(now)))
    res = run_collect(s, store=store, http=client, gh=None, now=now, budget_s=30)
    assert res.ran and not res.errors, res.errors
    assert res.counts["pipelines"] == 2 and res.counts["traces"] == 1
    rows = {p["number"]: p for p in store.pipelines(now - timedelta(days=1))}
    assert rows[1]["ci_state"] == classify.COLD and rows[1]["deploy_outcome"] == classify.DEPLOYED
    assert rows[2]["ci_state"] == classify.CACHED and rows[2]["deploy_outcome"] is None
    assert all(r["complete"] for r in rows.values())
    # A second pass reads nothing new from Woodpecker (complete rows are skipped).
    res2 = run_collect(s, store=store, http=client, gh=None, now=now + timedelta(minutes=1), budget_s=30)
    assert res2.counts.get("pipelines", 0) == 0 and res2.counts.get("traces", 0) == 0
    out, _ = report.fleet(store.pipelines(now - timedelta(days=30)), {7: "acme-org/demo"}, now, 7)
    assert out[0].failsafe_deploys == 1 and out[0].deploy.p50 == 60
    c = report.cache_stats(
        store.traces(now - timedelta(days=1)),
        store.pipelines(now - timedelta(days=1)),
        {7: "acme-org/demo"},
        now - timedelta(days=1),
    )
    assert c.ratio == pytest.approx(0.5)
    assert json.loads(json.dumps(store.latest_sample()["data"], default=str))["wp"]["workers"] == 10


def test_trace_snapshots_roundtrip(dsn):
    """The collector keeps normalised traces so runs outlive Tempo's memory."""
    import gzip

    from app.schemas import Span, Trace

    store = AnalyticsStore(dsn)
    store.migrate()
    now = datetime.now(UTC).replace(microsecond=0)
    tr = Trace(
        trace_id="f" * 32,
        start=now,
        duration_ms=1234.0,
        services=["dagger-woodpecker"],
        spans=[
            Span(span_id="a" * 16, name="Container.withExec", offset_ms=0, duration_ms=1000, call='["npm", "test"]')
        ],
    )
    store.put_snap(
        {
            "trace_id": tr.trace_id,
            "repo": "reports",
            "pipeline": "25",
            "root": "npm --src=.",
            "service": "dagger-woodpecker",
            "started": now,
            "duration_ms": 1234.0,
            "span_count": 1,
            "data": gzip.compress(tr.model_dump_json().encode()),
        }
    )
    back = Trace.model_validate_json(gzip.decompress(store.get_snap(tr.trace_id)))
    assert back.spans[0].call == '["npm", "test"]'
    assert [r["trace_id"] for r in store.snaps_for("25", "acme-org/reports")] == [tr.trace_id]
    assert store.snaps_for("25", "acme-org/other") == []
    assert tr.trace_id in store.snap_ids(now - timedelta(minutes=1))

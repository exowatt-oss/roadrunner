"""Run classification + console aggregations (pure) and the console endpoints (demo upstreams)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.analytics import console as C
from app.services import runkind as K

NOW = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)


def row(number: int, status: str = "success", event: str = "push", minutes_ago: float = 60, **kw) -> dict:
    created = NOW - timedelta(minutes=minutes_ago)
    r = {
        "repo_id": 1,
        "repo": "acme-apps/web-app",
        "number": number,
        "status": status,
        "event": event,
        "created": created,
        "started": created + timedelta(seconds=3),
        "finished": created + timedelta(seconds=60),
        "duration_s": 57.0,
        "ci_s": 40.0,
        "deploy_s": None,
        "deploy_outcome": None,
        "ci_state": "warm",
        "workflows": [],
        "message": f"change {number}",
        "commit": f"{number:040x}",
    }
    r.update(kw)
    return r


# ----------------------------------------------------------------- runkind


def test_trigger_reads_the_watcher_and_reconciler_variables() -> None:
    assert K.trigger("manual", {"CI_FAILSAFE_TRIGGER": "outage-watcher"}) == K.WATCHER
    assert K.trigger("manual", {"CI_RECONCILED": "1"}) == K.RECONCILE
    assert K.trigger("manual", {}) == K.MANUAL
    assert K.trigger("cron") == K.CRON
    assert K.trigger("push") == K.WEBHOOK
    assert K.trigger("pull_request") == K.WEBHOOK
    assert K.safe_variables({"CI_FAILSAFE_TRIGGER": "outage-watcher", "SECRET": "x"}) == {
        "CI_FAILSAFE_TRIGGER": "outage-watcher"
    }


def test_kind_shipping_wins_then_trigger_then_event() -> None:
    assert K.kind("push", K.WEBHOOK, "deployed") == K.DEPLOY
    assert K.kind("push", K.WEBHOOK, "deployed", first_deploy=True) == K.FIRST_DEPLOY
    assert K.kind("manual", K.WATCHER, "failed", first_deploy=True) == K.DEPLOY
    assert K.kind("manual", K.WATCHER, "skipped") == K.WATCHER
    assert K.kind("manual", K.MANUAL, "off") == K.MANUAL
    assert K.kind("pull_request", K.WEBHOOK) == K.PR
    assert K.kind("push", K.WEBHOOK, "off") == K.PUSH
    assert K.kind("tag", K.WEBHOOK) == K.TAG


def test_targets() -> None:
    assert K.target("acme-apps/web-app") == K.ECR_SSM
    assert K.target("acme-org/inventory-sync") == K.COMPOSE
    assert K.target("acme-org/QA", ["deploy-app.yml"]) == K.PROVISIONING
    assert K.target("acme-org/unknown") is None
    over = K.parse_targets("acme-org/QA=cdk, bad=nope")
    assert over == {"acme-org/qa": "cdk"}
    assert K.target("acme-org/QA", ["deploy-app.yml"], over) == K.CDK


# ----------------------------------------------------------------- console


def test_typical_compares_like_with_like_and_excludes_the_run() -> None:
    rows = [
        row(1, event="pull_request", duration_s=100.0),
        row(2, event="pull_request", duration_s=200.0),
        row(3, event="push", duration_s=10.0),
        row(4, event="push", duration_s=500.0, deploy_outcome="deployed"),
        row(5, event="pull_request", status="failure", duration_s=1.0),
        row(6, event="pull_request", duration_s=999.0),
    ]
    t = C.typical(rows, 1, C.PR, exclude=6)
    assert (t.n, t.p50) == (2, 150.0)
    assert C.typical(rows, 1, C.DEPLOY).p50 == 500.0
    assert C.typical(rows, 1, C.MAIN).p50 == 10.0


def test_health_states() -> None:
    assert C.health([row(1), row(2, status="failure")], 1, NOW).state == "failing"
    recovered = [row(i) for i in range(1, 6)] + [row(6, status="failure"), row(7)]
    assert C.health(recovered, 1, NOW).state == "healthy"
    # A red PR doesn't make main red.
    assert C.health([row(1), row(2, event="pull_request", status="failure")], 1, NOW).state in ("healthy", "flaky")
    assert C.health([row(1, minutes_ago=60 * 24 * 10)], 1, NOW).state == "idle"
    flaky = [row(i, status="failure" if i % 2 else "success", event="pull_request") for i in range(10)] + [row(11)]
    assert C.health(flaky, 1, NOW).state == "flaky"
    h = C.health([row(1), row(2, status="failure"), row(3, status="error")], 1, NOW)
    assert h.failing_streak == 2 and h.last_main_number == 3


def test_deploy_events_merge_both_lanes_newest_first() -> None:
    rows = [row(7, deploy_outcome="deployed", deploy_s=90.0, minutes_ago=30), row(8, deploy_outcome="off")]
    gha = [
        {
            "repo": "acme-apps/web-app",
            "run_id": 99,
            "kind": "deploy",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "created_at": NOW - timedelta(minutes=10),
            "run_started_at": NOW - timedelta(minutes=10),
            "updated_at": NOW - timedelta(minutes=7),
            "head_sha": "abc",
            "workflow": "ecr-image.yml",
        },
        {"repo": "acme-apps/web-app", "run_id": 98, "kind": "ci", "created_at": NOW},
    ]
    ev = C.deploy_events(rows, gha, 1, "acme-apps/web-app", NOW - timedelta(days=1))
    assert [(e.lane, e.outcome) for e in ev] == [("github-actions", "deployed"), ("woodpecker", "deployed")]
    assert ev[0].duration_s == 180.0 and ev[0].url.endswith("/actions/runs/99")


def live_run(number: int, status: str, minutes_ago: float = 9, repo_id: int = 9, **kw) -> SimpleNamespace:
    created = NOW - timedelta(minutes=minutes_ago)
    ns = {
        "status": status,
        "repo": "acme-org/QA",
        "repo_id": repo_id,
        "number": number,
        "created": created,
        "started": created if status == "running" else None,
    }
    ns.update(kw)
    return SimpleNamespace(**ns)


REPOS = {1: "acme-apps/web-app", 2: "acme-org/grid-sim", 3: "acme-org/demo-repo"}


def test_attention_is_the_ci_system_ordered_by_severity() -> None:
    outage = SimpleNamespace(
        configured=True,
        lane="woodpecker",
        mode="auto",
        tripped=True,
        stale=False,
        last_sample_at=NOW,
        effective_changed_at=NOW - timedelta(minutes=3),
        repos=[],
    )
    live = [
        live_run(4, "pending"),
        live_run(5, "running", minutes_ago=50),
        live_run(6, "blocked"),
    ]
    queue = SimpleNamespace(available=True, agents_total=2, agents_online=1, paused=True)
    upstreams = [SimpleNamespace(key="tempo", label="Tempo", state="error", detail="connect timeout")]
    att = C.attention(
        now=NOW,
        live=live,
        outage=outage,
        queue=queue,
        engine={"disk_used": 90.0, "disk_total": 100.0, "engine_active": False},
        upstreams=upstreams,
    )
    keys = [a.key for a in att]
    assert keys[0] == "lane"
    assert {"pending:9:4", "long:9:5", "agents", "paused", "upstream:tempo", "engine-disk", "engine-down"} <= set(keys)
    details = {a.key: a.detail for a in att}
    assert details["engine-disk"] == "Engine host: cache GC runs near capacity; a full disk fails every build."
    assert details["engine-down"] == "dagger-engine.service is inactive."
    # Build trouble never lands here: no red lines, no approvals.
    assert not [k for k in keys if k.startswith(("red:", "blocked:"))]
    assert [a.severity for a in att] == sorted([a.severity for a in att], key=["critical", "warning", "info"].index)


def test_attention_flags_a_failsafe_switch_left_on_and_a_stale_watcher() -> None:
    outage = SimpleNamespace(
        configured=True,
        lane="github-actions",
        mode="auto",
        tripped=False,
        stale=True,
        last_sample_at=NOW - timedelta(minutes=12),
        effective_changed_at=None,
        repos=[
            SimpleNamespace(repo="acme-org/grid-sim", secret="on", secret_applied_at=NOW, lane_mode="gha_first"),
            # roadrunner_first repos are always switched on: expected, never attention.
            SimpleNamespace(repo="acme-org/rr", secret="on", secret_applied_at=NOW, lane_mode="roadrunner_first"),
        ],
    )
    att = C.attention(now=NOW, live=[], outage=outage, queue=None, engine=None, upstreams=[])
    assert [a.key for a in att] == ["switch:acme-org/grid-sim", "watcher-stale"]
    assert C.attention(now=NOW, live=[], outage=None, queue=None, engine=None, upstreams=[]) == []


def test_failing_holds_red_main_lines_and_approvals_newest_first() -> None:
    rows = [
        # Repo 1: main went red 20 min ago, two failures in a row.
        row(1),
        row(2, status="failure", minutes_ago=40),
        row(3, status="error", minutes_ago=20, message="fix the build\n\nlong body"),
        # Repo 2: a failsafe deploy failed 2 h ago.
        row(7, status="failure", minutes_ago=120, repo_id=2, deploy_outcome="failed"),
        # Repo 3: failed, then a later run went green: not failing.
        row(4, status="failure", minutes_ago=90, repo_id=3),
        row(5, minutes_ago=30, repo_id=3),
        # A red PR on repo 3 doesn't make main red.
        row(6, status="failure", event="pull_request", minutes_ago=5, repo_id=3),
        # Red, but four days ago: stale, not listed.
        row(8, status="failure", minutes_ago=60 * 24 * 4, repo_id=4),
    ]
    live = [live_run(11, "blocked", minutes_ago=10), live_run(12, "pending", minutes_ago=30)]
    repos = {**REPOS, 4: "acme-org/old"}
    f = C.failing(now=NOW, rows=rows, repos=repos, live=live)
    assert [a.key for a in f] == ["blocked:9:11", "red:1:3", "red:2:7"]
    blocked, red1, red2 = f
    assert (blocked.severity, blocked.number, blocked.route) == ("info", 11, "/pipelines/9/11")
    assert (red1.severity, red1.number, red1.repo_id, red1.repo) == ("warning", 3, 1, "acme-apps/web-app")
    assert red1.title == "web-app: main is red"
    assert red1.detail == "#3 error · 2 in a row · fix the build"
    assert red1.route == "/pipelines/1/3"
    assert (red2.severity, red2.title) == ("critical", "grid-sim: failsafe deploy failed")

    # None of it is system attention.
    att = C.attention(now=NOW, live=live, outage=None, queue=None, engine=None, upstreams=[])
    assert {a.key for a in att}.isdisjoint({a.key for a in f})


def test_failing_key_carries_the_run_so_a_newer_failure_is_new() -> None:
    first = C.failing(now=NOW, rows=[row(2, status="failure", minutes_ago=30)], repos=REPOS, live=[])
    later = C.failing(
        now=NOW,
        rows=[row(2, status="failure", minutes_ago=30), row(3, status="failure", minutes_ago=10)],
        repos=REPOS,
        live=[],
    )
    assert [a.key for a in first] == ["red:1:2"] and [a.key for a in later] == ["red:1:3"]
    # Green after red, or a repo the console doesn't list: nothing.
    green = [row(2, status="failure", minutes_ago=30), row(3, minutes_ago=10)]
    assert C.failing(now=NOW, rows=green, repos=REPOS, live=[]) == []
    assert C.failing(now=NOW, rows=[row(2, status="failure", repo_id=99)], repos=REPOS, live=[]) == []


def test_readiness_names_the_gaps() -> None:
    r = C.readiness(
        watched=False,
        deploy_workflows=[],
        target=None,
        outage=None,
        full_name="acme-org/x",
        rows=[],
        repo_id=1,
        app_key=False,
    )
    assert not r.ready and r.interlock == "unarmed" and len(r.gaps) == 4
    ok = C.readiness(
        watched=True,
        deploy_workflows=["ecr-image.yml"],
        target="ecr-ssm",
        outage=None,
        full_name="acme-apps/web-app",
        rows=[row(5, deploy_outcome="deployed", trigger="watcher")],
        repo_id=1,
        app_key=True,
    )
    assert ok.ready and ok.last_deploy_number == 5 and ok.last_deploy_trigger == "watcher" and not ok.gaps


# ----------------------------------------------------------------- endpoints (demo upstreams, no DB)


def test_now_without_history(auth_client: TestClient) -> None:
    r = auth_client.get("/api/now")
    assert r.status_code == 200
    body = r.json()
    assert body["slots"]["cap"] >= 1
    assert isinstance(body["repos"], list) and isinstance(body["attention"], list)
    assert isinstance(body["failing"], list)
    assert not [a for a in body["attention"] if a["key"].startswith(("red:", "blocked:"))]
    for t in body["repos"]:
        assert t["repo"]["full_name"]
    for a in body["activity"]:
        assert a["kind"] in K.KINDS and a["trigger"]


def test_runs_and_insights_without_history(auth_client: TestClient) -> None:
    r = auth_client.get("/api/runs")
    assert r.status_code == 200 and r.json()["configured"] is False
    r = auth_client.get("/api/repos/1/insights")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is False and body["failsafe"]["interlock"] in ("armed", "unarmed")
    r = auth_client.get("/api/pipelines/1/1/context")
    assert r.status_code == 200 and r.json()["configured"] is False


def test_pulse_buckets_by_hour() -> None:
    rows = [
        row(1, minutes_ago=10),
        row(2, status="failure", minutes_ago=70),
        row(3, deploy_outcome="deployed", minutes_ago=30),
    ]
    p = C.pulse(rows, NOW, hours=3)
    assert len(p) == 3
    assert p[-1].runs == 0  # the current hour has just begun
    assert (p[-2].runs, p[-2].deployed) == (2, 1)
    assert (p[-3].runs, p[-3].failed) == (1, 1)


def test_health_and_strip_from_per_repo_rows_match_the_full_history() -> None:
    """/api/now groups the history by repo once and hands each repo only its own rows; the
    verdicts must be exactly what the full-history scan gave."""
    statuses = ["success", "failure", "success", "killed", "success", "error", "success"]
    rows = [
        row(
            n,
            status=statuses[n % len(statuses)],
            event="pull_request" if n % 5 == 0 else "push",
            minutes_ago=n * 97,
            repo_id=1 + n % 4,
        )
        for n in range(1, 400)
    ]
    by_repo: dict[int, list[dict]] = {}
    for r in rows:
        by_repo.setdefault(r["repo_id"], []).append(r)
    for rid in (1, 2, 3, 4, 99):
        mine = by_repo.get(rid, [])
        assert C.health(mine, rid, NOW) == C.health(rows, rid, NOW)
        assert C.recent_strip(mine, rid) == C.recent_strip(rows, rid)

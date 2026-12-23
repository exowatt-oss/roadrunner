"""Roadrunner-first lane API (/api/roadrunner/lanes). Needs ROADRUNNER_TEST_DATABASE_URL (native Postgres)."""

from __future__ import annotations

import os
import uuid

import psycopg
import pytest

from app.config import Settings
from app.routers import outage
from app.routers import roadrunner as rr_router

BASE = os.environ.get("ROADRUNNER_TEST_DATABASE_URL")
WATCH = "acme-org/garden-app=deploy-app.yml,acme-org/build-matrix=deploy.yml;after=tests.yml"


@pytest.fixture()
def lane_settings(monkeypatch):
    if not BASE:
        pytest.skip("ROADRUNNER_TEST_DATABASE_URL not set")
    name = f"rr_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    s = Settings(
        environment="development",
        app_env="local",
        database_url=BASE.rsplit("/", 1)[0] + "/" + name,
        watch_repos=WATCH,
        roadrunner_admins="alice@example.com",
    )
    for mod in (outage, rr_router):
        monkeypatch.setattr(mod, "get_settings", lambda: s)
    ticks: list[str] = []
    monkeypatch.setattr(rr_router, "run_tick", lambda *a, **k: ticks.append(k.get("trigger")))
    yield s, ticks
    outage._store.cache_clear()
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_requires_sso(client):
    assert client.get("/api/roadrunner/lanes").status_code == 401
    r = client.put("/api/roadrunner/lanes/acme-org/x", json={"mode": "roadrunner_first", "reason": "x" * 5})
    assert r.status_code == 401


def test_flip_list_drill_and_back(auth_client, lane_settings):
    s, ticks = lane_settings
    body = auth_client.get("/api/roadrunner/lanes").json()
    assert body["repos"] == [] and body["health"]["down"] is False
    cand = {c["repo"]: c["blocked"] for c in body["candidates"]}
    assert cand["acme-org/garden-app"] is None and "workflow_run" in cand["acme-org/build-matrix"]
    assert body["thresholds"]["fallback_minutes"] == 10

    url = "/api/roadrunner/lanes/acme-org/garden-app"
    assert (
        auth_client.put(url, json={"mode": "roadrunner_first", "reason": "canary", "confirm": False}).status_code == 400
    )
    r = auth_client.put(url, json={"mode": "roadrunner_first", "reason": "canary 10%", "confirm": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert (
        out["mode"] == "roadrunner_first" and out["lane"] == "roadrunner" and out["updated_by"] == "alice@example.com"
    )
    assert ticks == ["lane"]
    # Case-insensitive path, canonical name stored.
    r = auth_client.put(
        "/api/roadrunner/lanes/acme-org/GARDEN-APP",
        json={"mode": "roadrunner_first", "reason": "re-arm", "confirm": True},
    )
    assert r.json()["repo"] == "acme-org/garden-app"
    r = auth_client.put(
        "/api/roadrunner/lanes/acme-org/build-matrix",
        json={"mode": "roadrunner_first", "reason": "x" * 5, "confirm": True},
    )
    assert r.status_code == 422
    r = auth_client.put(
        "/api/roadrunner/lanes/acme-org/nope", json={"mode": "roadrunner_first", "reason": "x" * 5, "confirm": True}
    )
    assert r.status_code == 422 and "WATCH_REPOS" in r.json()["detail"]

    body = auth_client.get("/api/roadrunner/lanes").json()
    assert [x["repo"] for x in body["repos"]] == ["acme-org/garden-app"]
    assert "acme-org/garden-app" not in {c["repo"] for c in body["candidates"]}
    o = auth_client.get("/api/outage").json()
    sr = next(x for x in o["repos"] if x["repo"] == "acme-org/garden-app")
    assert sr["lane_mode"] == "roadrunner_first" and sr["lane"] == "roadrunner"

    r = auth_client.post(url + "/drill", json={"minutes": 30, "reason": "fallback test"})
    assert r.status_code == 200 and r.json()["drill_until"] and r.json()["drill_by"] == "alice@example.com"
    assert auth_client.post(url + "/drill", json={"minutes": 500, "reason": "too long"}).status_code == 422
    r = auth_client.post(url + "/drill", json={"minutes": 0, "reason": "done"})
    assert r.json()["drill_until"] is None

    r = auth_client.put(url, json={"mode": "gha_first", "reason": "rollback", "confirm": True})
    assert r.status_code == 200 and r.json()["mode"] == "gha_first" and r.json()["lane"] is None
    events = [e["kind"] for e in auth_client.get("/api/outage/events").json()]
    assert events.count("lane_mode") == 3 and events.count("lane_drill") == 2


def test_drill_is_for_admins(auth_client, lane_settings, monkeypatch):
    s, _ = lane_settings
    auth_client.put(
        "/api/roadrunner/lanes/acme-org/garden-app",
        json={"mode": "roadrunner_first", "reason": "x" * 5, "confirm": True},
    )
    monkeypatch.setattr(s, "roadrunner_admins", "bob@example.com")
    r = auth_client.post("/api/roadrunner/lanes/acme-org/garden-app/drill", json={"minutes": 5, "reason": "x" * 5})
    assert r.status_code == 403


def test_reviewed_primary_fallback_is_explicit_and_preserves_registry(auth_client, lane_settings, monkeypatch):
    from datetime import UTC, datetime

    from pydantic import SecretStr

    from app.watcher import primary_lanes as pl
    from tests.test_primary_lanes import REPO, TARGET, FakeSource

    s, ticks = lane_settings
    s.github_bot_token = SecretStr("test-only")
    s.woodpecker_token = SecretStr("test-only")
    s.woodpecker_url = "https://test.invalid"
    store = outage._maybe_store(s)
    store.roadrunner_upsert(
        {
            "repo": REPO,
            "mode": "primary",
            "branch": "main",
            "wp_repo_id": 17,
            "forge_id": 27,
            "hook_id": 37,
            "deploy_workflows": "deploy-app.yml,first-deploy.yml",
        },
        "alice@example.com",
        datetime(2026, 10, 9, tzinfo=UTC),
    )
    source = FakeSource()
    monkeypatch.setattr(source, "close", lambda: None, raising=False)
    monkeypatch.setattr(rr_router.roadrunner, "BotGitHub", lambda *a, **k: source)
    monkeypatch.setattr(pl, "REVIEWED_TARGET_BLOBS", frozenset({pl._blob(TARGET)}))
    url = "/api/roadrunner/primary-fallback/" + REPO
    body = {"mode": "roadrunner_first", "confirm": True, "reason": "reviewed standalone fallback"}
    r = auth_client.put(url, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "roadrunner_first"
    assert store.roadrunner_repo(REPO)["mode"] == "primary"
    assert store.load().applied == {} and store.ledger_repo(REPO) == []
    assert ticks == ["primary-fallback"]
    drill = auth_client.post(
        "/api/roadrunner/lanes/" + REPO + "/drill", json={"minutes": 1, "reason": "not switch gated", "confirm": True}
    )
    assert drill.status_code == 422
    r = auth_client.put(url, json={**body, "mode": "gha_first"})
    assert r.status_code == 200 and store.roadrunner_repo(REPO)["mode"] == "primary"
    assert auth_client.put(url.replace("ops-console", "unreviewed"), json=body).status_code == 422
    assert auth_client.put(url, json={**body, "confirm": False}).status_code == 400

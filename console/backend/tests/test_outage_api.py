"""Outage Monitor API. DB-backed cases need ROADRUNNER_TEST_DATABASE_URL (native Postgres)."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.config import Settings
from app.routers import outage

BASE = os.environ.get("ROADRUNNER_TEST_DATABASE_URL")


def test_requires_sso(client):
    assert client.get("/api/outage").status_code == 401
    assert (
        client.post("/api/outage/override", json={"mode": "force_on", "reason": "x" * 5, "confirm": True}).status_code
        == 401
    )


def test_unconfigured_watcher_says_so(auth_client, monkeypatch):
    monkeypatch.setattr(outage, "get_settings", lambda: Settings(environment="development", app_env="local"))
    r = auth_client.get("/api/outage")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is False and "DATABASE_URL not set" in body["problems"]
    assert body["lane"] == "github-actions" and body["slack"]["mode"] == "disabled"
    assert body["thresholds"] == {
        "trip_samples": 3,
        "clear_minutes": 15.0,
        "missing_run_minutes": 10.0,
        "stuck_queued_minutes": 15.0,
        "tick_seconds": 60,
    }


def test_backtest_view(auth_client):
    body = auth_client.get("/api/outage/backtest").json()
    assert body["summary"]["false_positive_trips"] == 0 and body["summary"]["missed"] == []
    assert len(body["incidents"]) >= 14


@pytest.fixture()
def db_settings(monkeypatch):
    if not BASE:
        pytest.skip("ROADRUNNER_TEST_DATABASE_URL not set")
    name = f"rr_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    s = Settings(environment="development", app_env="local", database_url=BASE.rsplit("/", 1)[0] + "/" + name)
    monkeypatch.setattr(outage, "get_settings", lambda: s)
    # The override applies immediately via a background tick; keep it offline here.
    monkeypatch.setattr(outage, "run_tick", lambda *a, **k: None)
    yield s
    outage._store.cache_clear()
    with psycopg.connect(BASE, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_override_requires_confirm_and_records_actor(auth_client, db_settings):
    r = auth_client.post("/api/outage/override", json={"mode": "force_on", "reason": "drill", "confirm": False})
    assert r.status_code == 400
    r = auth_client.post("/api/outage/override", json={"mode": "bogus", "reason": "drill", "confirm": True})
    assert r.status_code == 422
    r = auth_client.post("/api/outage/override", json={"mode": "force_on", "reason": "failsafe drill", "confirm": True})
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] and body["mode"] == "force_on" and body["mode_actor"] == "alice@example.com"
    ev = body["events"][0]
    assert ev["kind"] == "override" and ev["actor"] == "alice@example.com" and "failsafe drill" in ev["message"]
    tl = auth_client.get("/api/outage/timeline", params={"hours": 1}).json()
    assert tl["samples"] == [] and tl["events"][0]["kind"] == "override"


def test_outage_drill_mode_expiry_and_ledger(auth_client, db_settings):
    r = auth_client.post(
        "/api/outage/override", json={"mode": "force_on_outage", "reason": "outage drill", "confirm": True}
    )
    assert r.status_code == 200
    body = r.json()
    changed = datetime.fromisoformat(body["mode_changed_at"])
    assert body["mode"] == "force_on_outage"
    assert datetime.fromisoformat(body["mode_expires_at"]) == changed + timedelta(hours=3)
    store = outage._maybe_store(db_settings)
    now = datetime.now(UTC)
    store.ledger_baseline("acme-org/a", "deploy-app.yml", "active", now)
    store.ledger_baseline("acme-org/b", "deploy-app.yml", "disabled_manually", now)
    store.ledger_baseline("acme-org/c", "deploy-app.yml", "active", now)
    store.ledger_update("acme-org/c", "deploy-app.yml", disabled_by="watcher", disabled_at=now)
    body = auth_client.get("/api/outage").json()
    assert {(w["repo"], w["baseline_state"], w["disabled_by"]) for w in body["workflows"]} == {
        ("acme-org/b", "disabled_manually", None),
        ("acme-org/c", "active", "watcher"),
    }
    full = auth_client.get("/api/outage/workflows").json()
    assert [w["repo"] for w in full] == ["acme-org/a", "acme-org/b", "acme-org/c"]
    auth_client.post("/api/outage/override", json={"mode": "auto", "reason": "done", "confirm": True})
    assert auth_client.get("/api/outage").json()["mode_expires_at"] is None


def test_waiting_onboard_events_stay_off_the_failsafe_page(auth_client, db_settings):
    store = outage._maybe_store(db_settings)
    now = datetime.now(UTC)
    new = "acme-org/new-app"
    store.event("roadrunner_auto_waiting", f"{new}: waiting for setup", repo=new, at=now)
    store.event("roadrunner_auto_failed", "acme-org/x: no_manifest", repo="acme-org/x", at=now)
    kinds = [e["kind"] for e in auth_client.get("/api/outage").json()["events"]]
    assert "roadrunner_auto_failed" in kinds and "roadrunner_auto_waiting" not in kinds
    tl = auth_client.get("/api/outage/timeline", params={"hours": 1}).json()
    assert [e["kind"] for e in tl["events"]] == ["roadrunner_auto_failed"]
    assert "roadrunner_auto_waiting" in [e["kind"] for e in auth_client.get("/api/outage/events").json()]

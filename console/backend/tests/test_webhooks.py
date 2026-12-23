"""Webhook health: summary of the two wp-reconciler instances' node_exporter metrics."""

from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from app.services import webhooks
from app.util import parse_prometheus


def test_webhook_health_demo(auth_client: TestClient) -> None:
    webhooks._CACHE.clear()
    r = auth_client.get("/api/webhooks/health")
    assert r.status_code == 200
    d = r.json()
    assert d["state"] == "ok"
    assert [x["role"] for x in d["reconcilers"]] == ["primary", "secondary"]
    assert [x["host"] for x in d["reconcilers"]] == ["primary", "secondary"]
    assert d["reconcilers"][1]["standby"] is True
    assert d["failed_24h"] == 5 and d["deliveries_24h"] == 348
    assert d["redelivered_24h"] == 3 and d["reconciled_24h"] == 2
    assert [f["repo"] for f in d["failing_repos"]] == ["acme-org/calorimeter", "acme-org/legal-tracker"]


def test_webhook_health_requires_identity(client: TestClient) -> None:
    assert client.get("/api/webhooks/health").status_code == 401


def test_stale_primary_and_waiting_commit(monkeypatch) -> None:
    """A dead primary and a commit still waiting: degraded, not ok; stale counters are ignored."""
    now = int(time.time())
    pages = {
        "p": f"""wp_reconciler_last_tick_timestamp_seconds{{reconciler="primary"}} {now - 900}
wp_reconciler_missing_shas{{reconciler="primary"}} 7
wp_reconciler_actions_24h{{action="redeliver",reconciler="primary",result="ok"}} 50
""",
        "s": f"""wp_reconciler_last_tick_timestamp_seconds{{reconciler="secondary"}} {now - 20}
wp_reconciler_peer_alive{{reconciler="secondary"}} 0
wp_reconciler_missing_shas{{reconciler="secondary"}} 1
wp_reconciler_missing_oldest_age_seconds{{reconciler="secondary"}} 190
wp_reconciler_actions_24h{{action="inject",reconciler="secondary",result="ok"}} 1
""",
    }

    async def fake_fetch(hub, url):  # noqa: ANN001
        return parse_prometheus(pages[url])

    class Settings:
        demo_mode = False
        webhook_metrics_urls = "p,s"

    class Hub:
        settings = Settings()

    monkeypatch.setattr(webhooks, "_fetch", fake_fetch)
    webhooks._CACHE.clear()
    out = asyncio.run(webhooks.webhook_health(Hub()))  # type: ignore[arg-type]
    webhooks._CACHE.clear()
    assert out.state == "degraded"
    assert out.missing_now == 1 and out.oldest_missing_s == 190
    assert out.redelivered_24h == 0 and out.reconciled_24h == 1
    assert [(r.role, r.alive, r.standby) for r in out.reconcilers] == [
        ("primary", False, False),
        ("secondary", True, False),
    ]

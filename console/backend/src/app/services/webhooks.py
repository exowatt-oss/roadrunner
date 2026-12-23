"""Webhook health: what the two wp-reconciler instances report.

wp-reconciler runs on two hosts (primary and secondary) and writes Prometheus textfile metrics that each
host's node_exporter serves. We read those two /metrics pages directly, no
Prometheus dependency, nothing secret, and keep only `wp_reconciler_*` /
`wp_webhook_*` samples.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

import httpx

from app.schemas import WebhookHealthOut, WebhookReconciler, WebhookRepoFailures
from app.upstreams.hub import Hub
from app.util import parse_prometheus

# A reconciler ticks every 60 s; its alert fires at 5 min.
_STALE_S = 300
_CACHE: dict[str, tuple[float, WebhookHealthOut]] = {}
_HOSTS = {"primary": "primary", "secondary": "secondary"}


def _urls(hub: Hub) -> list[str]:
    if hub.settings.demo_mode:
        return ["http://demo-reconciler-primary/metrics", "http://demo-reconciler-secondary/metrics"]
    return [u.strip() for u in hub.settings.webhook_metrics_urls.split(",") if u.strip()]


async def _fetch(hub: Hub, url: str) -> list[tuple[str, dict[str, str], float]] | None:
    try:
        r = await hub.client.get(url, timeout=hub.settings.upstream_timeout_s)
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    return [s for s in parse_prometheus(r.text) if s[0].startswith(("wp_reconciler_", "wp_webhook_"))]


def _ts(v: float | None) -> datetime | None:
    return datetime.fromtimestamp(v, UTC) if v else None


async def webhook_health(hub: Hub) -> WebhookHealthOut:
    """Summary for the Failsafe page; cached for 15 s (the sources change once a minute)."""
    hit = _CACHE.get("h")
    if hit and time.monotonic() - hit[0] < 15:
        return hit[1]
    urls = _urls(hub)
    if not urls:
        return WebhookHealthOut(state="unconfigured", detail="Set WEBHOOK_METRICS_URLS.")
    pages = await asyncio.gather(*(_fetch(hub, u) for u in urls))
    samples = [s for page in pages if page for s in page]
    now = time.time()

    by_role: dict[str, dict[str, float]] = {}
    for name, labels, value in samples:
        role = labels.get("reconciler")
        if role and not labels.get("repo") and name.startswith("wp_reconciler_") and len(labels) == 1:
            by_role.setdefault(role, {})[name] = value

    reconcilers: list[WebhookReconciler] = []
    fresh: set[str] = set()
    for role in sorted(by_role, key=lambda r: (r != "primary", r)):
        m = by_role[role]
        tick = m.get("wp_reconciler_last_tick_timestamp_seconds")
        alive = bool(tick) and now - tick < _STALE_S
        if alive:
            fresh.add(role)
        reconcilers.append(
            WebhookReconciler(
                role=role,
                host=_HOSTS.get(role, role),
                alive=alive,
                last_tick_at=_ts(tick),
                last_success_at=_ts(m.get("wp_reconciler_last_success_timestamp_seconds")),
                github_ok=m.get("wp_reconciler_github_up", 0) == 1,
                woodpecker_ok=m.get("wp_reconciler_woodpecker_up", 0) == 1,
                standby=role != "primary" and m.get("wp_reconciler_peer_alive", 0) == 1,
                repos=int(m.get("wp_reconciler_repos", 0)),
            )
        )

    def fresh_samples(name: str) -> list[tuple[dict[str, str], float]]:
        return [(lab, v) for n, lab, v in samples if n == name and lab.get("reconciler") in fresh]

    # Per-repo delivery health: the primary owns the sweeps; max() over instances covers a takeover.
    per_repo: dict[str, dict[str, float]] = {}
    for n, lab, v in samples:
        if n.startswith("wp_webhook_") and lab.get("repo"):
            d = per_repo.setdefault(lab["repo"], {})
            d[n] = max(d.get(n, 0.0), v)
    last_delivery = max((d.get("wp_webhook_last_delivery_timestamp_seconds", 0) for d in per_repo.values()), default=0)
    failing = sorted(
        (
            WebhookRepoFailures(
                repo=r,
                failed_24h=int(d.get("wp_webhook_failed_deliveries_24h", 0)),
                deliveries_24h=int(d.get("wp_webhook_deliveries_24h", 0)),
            )
            for r, d in per_repo.items()
            if d.get("wp_webhook_failed_deliveries_24h", 0) > 0
        ),
        key=lambda x: (-x.failed_24h, x.repo),
    )

    def actions(kinds: tuple[str, ...]) -> int:
        return int(
            sum(
                v
                for lab, v in fresh_samples("wp_reconciler_actions_24h")
                if lab.get("action") in kinds and lab.get("result") == "ok"
            )
        )

    missing = int(max((v for _, v in fresh_samples("wp_reconciler_missing_shas")), default=0))
    oldest = int(max((v for _, v in fresh_samples("wp_reconciler_missing_oldest_age_seconds")), default=0))

    if not reconcilers:
        state, detail = "unknown", "No reconciler metrics reachable."
    elif not fresh:
        state, detail = "down", "No reconciler has run in the last 5 minutes."
    elif missing:
        state, detail = "degraded", f"{missing} commit{'s' if missing != 1 else ''} waiting for a pipeline."
    elif len(fresh) < len(reconcilers) or len(reconcilers) < 2:
        state, detail = "degraded", "One reconciler is down; the other is covering."
    else:
        state, detail = "ok", None

    out = WebhookHealthOut(
        state=state,
        detail=detail,
        last_delivery_at=_ts(last_delivery),
        deliveries_24h=int(sum(d.get("wp_webhook_deliveries_24h", 0) for d in per_repo.values())),
        failed_24h=sum(f.failed_24h for f in failing),
        redelivered_24h=actions(("redeliver",)),
        reconciled_24h=actions(("inject", "manual")),
        missing_now=missing,
        oldest_missing_s=oldest,
        reconcilers=reconcilers,
        failing_repos=failing,
    )
    _CACHE["h"] = (time.monotonic(), out)
    return out

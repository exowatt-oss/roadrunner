"""Seed a LOCAL watcher database with a realistic day for visual QA (never prod).

Replays the real Oct 5 2026 "Incident with Actions" through the watcher rules
(backtest fixtures), shifted so it ends ~3 h ago, and writes the resulting
samples + lane events into DATABASE_URL, the Outage Monitor then shows a full
trip → hand-off → failsafe deploy → clear story without touching anything live.

    DATABASE_URL=postgresql://<you>@127.0.0.1:5432/roadrunner_qa uv run python scripts/watcher_seed_demo.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta

from app.watcher import rules
from app.watcher.backtest import StatusReplay, load_fixtures
from app.watcher.rules import AutoState, WatchConfig
from app.watcher.store import Store

SRC_START = datetime(2026, 10, 5, 13, 0, tzinfo=UTC)
SRC_END = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
LABELS = {
    "gh_component": "githubstatus.com, Actions component",
    "gh_incident": "githubstatus.com, open Actions incident",
    "probe_missing_run": "Probe, main push without a deploy run",
    "probe_stuck_queued": "Probe, run stuck in queue",
}


def main() -> int:
    dsn = os.environ.get("DATABASE_URL", "")
    if not dsn or "127.0.0.1" not in dsn and "localhost" not in dsn:
        print("refusing: DATABASE_URL must point at a local Postgres", file=sys.stderr)
        return 2
    store = Store(dsn)
    store.migrate()
    with store.tx() as cur:
        cur.execute("TRUNCATE watch_samples, watch_events, watch_heads, watch_failsafe")
        cur.execute("UPDATE watch_state SET mode='auto', mode_actor=NULL, mode_reason=NULL, applied='{}'::jsonb")
    incidents, _, _ = load_fixtures()
    replay = StatusReplay(incidents)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    shift = (now - timedelta(hours=1)) - SRC_END
    cfg = WatchConfig()
    st = AutoState()
    t = SRC_START
    repo = "acme-apps/web-app"
    sha = "538686a347b484dd14b60d7a6f39e5afa0744b9a"
    eff = False
    while t <= SRC_END:
        view = replay.view(t)
        sigs = [rules.signal_component(view), rules.signal_incident(view)]
        stuck = SRC_START + timedelta(hours=6, minutes=40) <= t <= SRC_START + timedelta(hours=7, minutes=10)
        sigs.append(rules.Signal("probe_missing_run", False, "every main HEAD has its deploy run"))
        sigs.append(
            rules.Signal("probe_stuck_queued", stuck, f"{repo} run 37480000001 queued 16 min" if stuck else "none")
        )
        bad = rules.sample_is_bad(sigs)
        st, ev = rules.step(st, bad, t, cfg)
        at = t + shift
        sj = [{"key": s.key, "label": LABELS[s.key], "state": s.state, "detail": s.detail} for s in sigs]
        store.sample(at, bad, st.tripped, st.tripped, "auto", sj)
        if ev == "trip":
            why = "; ".join(s.detail for s in sigs if s.bad)
            store.event("trip", f"Outage detected (3 bad samples): {why}", at=at, data={"notify": {"mode": "disabled"}})
            store.event("failsafe_on", "Deploy lane → Woodpecker failsafe (auto trip)", at=at)
            store.event("secret_set", "ci_failsafe_deploy=on", repo=repo, at=at)
            eff = True
        if eff and t == SRC_START + timedelta(hours=7, minutes=10):
            store.event(
                "gha_cancelled",
                "cancelled GitHub Actions run 37480000001 (538686a) queued 16 min",
                repo=repo,
                sha=sha,
                at=at,
            )
            store.event(
                "pipeline_created",
                "Woodpecker pipeline #22 for 538686a (failsafe deploy)",
                repo=repo,
                sha=sha,
                at=at + timedelta(seconds=2),
            )
        if eff and t == SRC_START + timedelta(hours=7, minutes=13):
            store.event("failsafe_deployed", "Woodpecker deployed 538686a", repo=repo, sha=sha, at=at)
        if ev == "clear":
            store.event("clear", "Healthy for 15 min", at=at)
            store.event("failsafe_off", "Deploy lane → GitHub Actions (auto clear)", at=at)
            store.event("secret_set", "ci_failsafe_deploy=off", repo=repo, at=at)
            eff = False
        t += timedelta(minutes=1)
    # Keep sampling healthily up to now.
    t = SRC_END + shift + timedelta(minutes=1)
    healthy = [
        {
            "key": "gh_component",
            "label": LABELS["gh_component"],
            "state": "ok",
            "detail": "Actions component: operational",
        },
        {"key": "gh_incident", "label": LABELS["gh_incident"], "state": "ok", "detail": "none open"},
        {
            "key": "probe_missing_run",
            "label": LABELS["probe_missing_run"],
            "state": "ok",
            "detail": "every main HEAD has its deploy run",
        },
        {"key": "probe_stuck_queued", "label": LABELS["probe_stuck_queued"], "state": "ok", "detail": "none"},
    ]
    while t <= now:
        store.sample(t, False, False, False, "auto", healthy)
        t += timedelta(minutes=1)
    store.save_auto(AutoState(tripped=False, bad_streak=0, healthy_since=now - timedelta(hours=5), last_sample_at=now))
    store.save_effective(False, now - timedelta(hours=5), None)
    store.save_applied(repo, "off", now - timedelta(minutes=4))
    print(json.dumps({"samples_until": now.isoformat(), "shift_hours": round(shift.total_seconds() / 3600, 1)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

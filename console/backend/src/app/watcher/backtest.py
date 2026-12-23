"""Backtest the watcher's rules against real GitHub incident history.

Replays githubstatus.com incident timelines (every update's Actions component
transition and incident status, as GitHub published them) plus web-app's
own Actions history (main pushes, deploy runs, queue times) at the live tick
cadence, through the exact :mod:`app.watcher.rules` the live watcher runs.

    uv run python -m app.watcher.backtest            # print the table
    uv run python -m app.watcher.backtest --write    # refresh backtest_results.json

Fixtures (committed, refreshed by ``scripts/backtest_fetch.py``):
``tests/fixtures/backtest/statuspage_incidents.json`` and
``tests/fixtures/backtest/web-app_history.json``. Labels in
``tests/fixtures/backtest/labels.json`` are human judgement, independent of the
rules: which incidents are GitHub Actions outages (must trip) and which are not
(must never trip).
"""

from __future__ import annotations

import argparse
import bisect
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.watcher import rules
from app.watcher.rules import AutoState, Head, Incident, RepoConfig, Run, StatusView, WatchConfig

HERE = Path(__file__).resolve().parent
RESULTS_PATH = HERE / "backtest_results.json"
FIXTURES = HERE.parents[2] / "tests" / "fixtures" / "backtest"
TICK = timedelta(seconds=60)
WINDOW_START = datetime(2026, 7, 8, tzinfo=UTC)
WINDOW_END = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
PROBE_REPO = RepoConfig(repo="acme-apps/web-app", deploy_workflows=("ecr-image.yml",))


def ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def iso(d: datetime | None) -> str | None:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


# --------------------------------------------------------------------------
# Status timeline replay
# --------------------------------------------------------------------------


@dataclass
class _Inc:
    id: str
    name: str
    impact: str
    created_at: datetime
    resolved_at: datetime | None
    shortlink: str | None
    updates: list[tuple[datetime, str, list[tuple[str, str]]]]  # (at, status, [(component, new_status)])

    def status_at(self, t: datetime) -> str:
        st = self.updates[0][1] if self.updates else "investigating"
        for at, s, _ in self.updates:
            if at <= t:
                st = s
        return st

    def components_at(self, t: datetime) -> tuple[str, ...]:
        names = {c for at, _, comps in self.updates if at <= t for c, _ in comps}
        return tuple(sorted(names))

    @property
    def components(self) -> tuple[str, ...]:
        return tuple(sorted({c for _, _, comps in self.updates for c, _ in comps}))

    def actions_impact(self) -> tuple[datetime, datetime] | None:
        """First non-operational transition → first return to operational after the last one."""
        seq = [(at, st) for at, _, comps in self.updates for c, st in comps if c == rules.ACTIONS_COMPONENT]
        bad = [at for at, st in seq if st in rules.BAD_COMPONENT_STATES]
        if not bad:
            return None
        ok_after = [at for at, st in seq if st == "operational" and at >= max(bad)]
        return min(bad), (min(ok_after) if ok_after else (self.resolved_at or max(bad)))


class StatusReplay:
    def __init__(self, incidents: list[dict]):
        self.incs = [
            _Inc(
                id=i["id"],
                name=i["name"],
                impact=i["impact"],
                created_at=ts(i["created_at"]),
                resolved_at=ts(i["resolved_at"]),
                shortlink=i.get("shortlink"),
                updates=sorted((ts(u["at"]), u["status"], [tuple(c) for c in u["components"]]) for u in i["updates"]),
            )
            for i in incidents
        ]
        trans = sorted(
            (at, st) for inc in self.incs for at, _, comps in inc.updates for c, st in comps if c == "Actions"
        )
        self._t = [a for a, _ in trans]
        self._s = [s for _, s in trans]

    def view(self, t: datetime) -> StatusView:
        i = bisect.bisect_right(self._t, t)
        comp = self._s[i - 1] if i else "operational"
        open_incs = tuple(
            Incident(id=x.id, name=x.name, status=x.status_at(t), components=x.components_at(t), impact=x.impact)
            for x in self.incs
            if x.created_at <= t and (x.resolved_at is None or t < x.resolved_at)
        )
        return StatusView(actions_component=comp, incidents=open_incs)


# --------------------------------------------------------------------------
# Probe replay (web-app's real Actions history)
# --------------------------------------------------------------------------


class ProbeReplay:
    def __init__(self, hist: dict):
        self.heads = sorted(
            (
                (
                    ts(c["pushed_at"]),
                    Head(
                        repo=PROBE_REPO.repo,
                        sha=c["sha"],
                        first_seen_at=ts(c["pushed_at"]),
                        message=c["message"],
                        files=tuple(c["files"]),
                    ),
                )
                for c in hist["main_first_parent"]
            ),
            key=lambda x: x[0],
        )
        self._ht = [h[0] for h in self.heads]
        self.deploy = sorted(
            (
                Run(
                    id=r["id"],
                    head_sha=r["head_sha"],
                    status="completed",
                    conclusion=r["conclusion"],
                    created_at=ts(r["created_at"]),
                    event=r["event"],
                )
                for r in hist["deploy_runs"]
            ),
            key=lambda r: r.created_at,
        )
        self._dt = [r.created_at for r in self.deploy]
        # (queued_from, queued_until, run id)
        self.queue = [(ts(q["created_at"]), ts(q["started_at"]), q["id"]) for q in hist["queue"]]

    def signals(self, t: datetime, cfg: WatchConfig) -> list[rules.Signal]:
        i = bisect.bisect_right(self._ht, t)
        if not i:
            return []
        head = self.heads[i - 1][1]
        known = self.deploy[: bisect.bisect_right(self._dt, t)]
        missing = rules.probe_missing_run([(PROBE_REPO, head)], {PROBE_REPO.repo: known}, t, cfg)
        queued = [
            Run(id=rid, head_sha="", status="queued", conclusion=None, created_at=c)
            for c, s, rid in self.queue
            if c <= t and (s is None or t < s)
        ]
        stuck = rules.probe_stuck_queued({PROBE_REPO.repo: queued}, t, cfg)
        return [missing, stuck]


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------


def load_fixtures(root: Path = FIXTURES) -> tuple[list[dict], dict, dict]:
    incidents = json.loads((root / "statuspage_incidents.json").read_text())["incidents"]
    hist = json.loads((root / "web-app_history.json").read_text())
    labels = json.loads((root / "labels.json").read_text())
    return incidents, hist, labels


def _ticks(start: datetime, end: datetime) -> Iterator[datetime]:
    t = start
    while t <= end:
        yield t
        t += TICK


def replay(incidents: list[dict], hist: dict | None, cfg: WatchConfig, start=WINDOW_START, end=WINDOW_END) -> dict:
    status = StatusReplay(incidents)
    probes = ProbeReplay(hist) if hist else None
    state = AutoState()
    trips: list[dict] = []
    cur: dict | None = None
    for t in _ticks(start, end):
        view = status.view(t)
        sigs = [rules.signal_component(view), rules.signal_incident(view)]
        if probes:
            sigs += probes.signals(t, cfg)
        bad = rules.sample_is_bad(sigs)
        state, ev = rules.step(state, bad, t, cfg)
        if ev == "trip":
            cur = {
                "trip_at": t,
                "clear_at": None,
                "cause": sorted({s.key for s in sigs if s.bad}),
                "detail": "; ".join(s.detail for s in sigs if s.bad),
            }
            trips.append(cur)
        elif ev == "clear" and cur:
            cur["clear_at"] = t
            cur = None
    return {"status": status, "trips": trips}


def _overlaps(a0, a1, b0, b1) -> bool:
    return a0 <= (b1 or a0) and b0 <= (a1 or b0)


def analyse(incidents: list[dict], hist: dict | None, labels: dict, cfg: WatchConfig = WatchConfig()) -> dict:
    res = replay(incidents, hist, cfg)
    status: StatusReplay = res["status"]
    trips = res["trips"]
    by_id = {i.id: i for i in status.incs}
    positives = labels["actions_outages"]
    other_actions = labels.get("other_actions", {})
    drills = labels.get("drills", [])
    actionsish = set(positives) | set(other_actions)
    margin = timedelta(minutes=30)

    def in_window(x: _Inc) -> bool:
        return WINDOW_START <= x.created_at <= WINDOW_END

    # Attribute each trip to the incidents (or drills) open when it tripped.
    for tr in trips:
        t = tr["trip_at"]
        tr["incidents"] = [
            x.id for x in status.incs if x.created_at - margin <= t <= (x.resolved_at or t) and x.id in actionsish
        ]
        tr["drill"] = next((d["name"] for d in drills if ts(d["start"]) - margin <= t <= ts(d["end"]) + margin), None)
        tr["false_positive"] = not tr["incidents"] and not tr["drill"]

    rows = []
    for iid, note in {**positives, **other_actions}.items():
        x = by_id.get(iid)
        if x is None or not in_window(x):
            continue
        imp = x.actions_impact()
        start = imp[0] if imp else x.created_at
        recovered = imp[1] if imp else x.resolved_at
        tr = next(
            (t for t in trips if _overlaps(t["trip_at"], t["clear_at"], x.created_at - margin, x.resolved_at)), None
        )
        rows.append(
            {
                "id": iid,
                "name": x.name,
                "label": "actions_outage" if iid in positives else "other_actions",
                "note": note,
                "impact": x.impact,
                "url": f"https://www.githubstatus.com/incidents/{iid}",
                "created_at": iso(x.created_at),
                "resolved_at": iso(x.resolved_at),
                "component_impact": [iso(imp[0]), iso(imp[1])] if imp else None,
                "tripped": tr is not None,
                "trip_at": iso(tr["trip_at"]) if tr else None,
                "clear_at": iso(tr["clear_at"]) if tr else None,
                "trip_delay_min": round((tr["trip_at"] - start).total_seconds() / 60, 1) if tr else None,
                "clear_after_recovery_min": (
                    round((tr["clear_at"] - recovered).total_seconds() / 60, 1)
                    if tr and tr["clear_at"] and recovered
                    else None
                ),
                "on_minutes": (
                    round((tr["clear_at"] - tr["trip_at"]).total_seconds() / 60) if tr and tr["clear_at"] else None
                ),
            }
        )
    rows.sort(key=lambda r: r["created_at"])

    negatives = []
    for x in status.incs:
        if x.id in actionsish or not in_window(x):
            continue
        hit = [t for t in trips if x.created_at <= t["trip_at"] <= (x.resolved_at or x.created_at)]
        negatives.append(
            {
                "id": x.id,
                "name": x.name,
                "impact": x.impact,
                "components": list(x.components),
                "kind": _neg_kind(x.components),
                "created_at": iso(x.created_at),
                "resolved_at": iso(x.resolved_at),
                "tripped": any(t["false_positive"] for t in hit),
            }
        )
    negatives.sort(key=lambda r: r["created_at"])

    must = [r for r in rows if r["label"] == "actions_outage" and positives[r["id"]] != "retroactive"]
    return {
        "generated_from": {
            "statuspage": "tests/fixtures/backtest/statuspage_incidents.json",
            "history": "tests/fixtures/backtest/web-app_history.json",
            "labels": "tests/fixtures/backtest/labels.json",
        },
        "window": {"start": iso(WINDOW_START), "end": iso(WINDOW_END), "tick_seconds": int(TICK.total_seconds())},
        "config": {
            "trip_samples": cfg.trip_samples,
            "clear_after_min": cfg.clear_after.total_seconds() / 60,
            "missing_run_after_min": cfg.missing_run_after.total_seconds() / 60,
            "stuck_queued_after_min": cfg.stuck_queued_after.total_seconds() / 60,
        },
        "summary": {
            "actions_outages": len(must),
            "actions_outages_tripped": sum(r["tripped"] for r in must),
            "missed": [r["id"] for r in must if not r["tripped"]],
            "median_trip_delay_min": _median([r["trip_delay_min"] for r in must if r["trip_delay_min"] is not None]),
            "max_trip_delay_min": max(
                (r["trip_delay_min"] for r in must if r["trip_delay_min"] is not None), default=None
            ),
            "non_actions_incidents": len(negatives),
            "non_actions_incidents_tripped": sum(n["tripped"] for n in negatives),
            "trips": len(trips),
            "false_positive_trips": sum(t["false_positive"] for t in trips),
            "drill_trips": sum(1 for t in trips if t["drill"]),
        },
        "incidents": rows,
        "trips": [
            {
                "trip_at": iso(t["trip_at"]),
                "clear_at": iso(t["clear_at"]),
                "cause": t["cause"],
                "incidents": t["incidents"],
                "drill": t["drill"],
                "false_positive": t["false_positive"],
            }
            for t in trips
        ],
        "negatives": negatives,
    }


def _neg_kind(components: tuple[str, ...]) -> str:
    c = set(components)
    if not c:
        return "no components"
    if c <= {"Copilot", "Copilot AI Model Providers"}:
        return "Copilot only"
    if c == {"Webhooks"}:
        return "Webhooks only"
    return "other services"


def _median(xs: list[float]) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else round((s[n // 2 - 1] + s[n // 2]) / 2, 1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write", action="store_true", help=f"write {RESULTS_PATH.name}")
    args = ap.parse_args(argv)
    incidents, hist, labels = load_fixtures()
    out = analyse(incidents, hist, labels)
    if args.write:
        RESULTS_PATH.write_text(json.dumps(out, indent=1) + "\n")
    s = out["summary"]
    print(f"Actions outages tripped: {s['actions_outages_tripped']}/{s['actions_outages']}  missed={s['missed']}")
    print(f"non-Actions incidents tripped: {s['non_actions_incidents_tripped']}/{s['non_actions_incidents']}")
    print(f"trips={s['trips']} false_positive={s['false_positive_trips']} drill={s['drill_trips']}")
    print(f"trip delay median {s['median_trip_delay_min']} min, max {s['max_trip_delay_min']} min")
    for r in out["incidents"]:
        print(
            f"{r['created_at'][:16]}  {r['label']:<15} {r['name'][:44]:<44} trip {str(r['trip_delay_min']):>6} min"
            f"  clear {str(r['clear_after_recovery_min']):>6} min after recovery  on {r['on_minutes']} min"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

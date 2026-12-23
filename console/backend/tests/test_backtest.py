"""Backtest against 90 days of real GitHub incident history (committed fixtures).

These are the acceptance tests for the watcher's rules: every labelled GitHub
Actions outage must trip within minutes, and nothing else may trip, no
Copilot-only, Webhooks-only or other non-Actions incident, and no probe-only
trip outside our own drills. The committed ``backtest_results.json`` (served on
the Outage Monitor's backtest view) must match a fresh replay.
"""

from __future__ import annotations

import json

import pytest

from app.watcher import backtest


@pytest.fixture(scope="module")
def result() -> dict:
    incidents, hist, labels = backtest.load_fixtures()
    return backtest.analyse(incidents, hist, labels)


def test_every_actions_outage_trips(result):
    s = result["summary"]
    assert s["actions_outages"] >= 14
    assert s["missed"] == []
    assert s["actions_outages_tripped"] == s["actions_outages"]


def test_trip_is_fast(result):
    must = [r for r in result["incidents"] if r["label"] == "actions_outage" and r["trip_delay_min"] is not None]
    assert must and all(r["trip_delay_min"] <= 5 for r in must)


def test_clear_waits_for_recovery_but_not_forever(result):
    for r in result["incidents"]:
        if r["label"] != "actions_outage" or r["clear_after_recovery_min"] is None:
            continue
        # Hysteresis: never clears before 15 min of healthy samples...
        assert r["clear_after_recovery_min"] >= 15, r
        # ...and at most ~1.5 h after the component recovered (an Actions-named incident
        # that GitHub keeps "investigating" holds it on until GitHub says monitoring/resolved).
        assert r["clear_after_recovery_min"] <= 90, r


def test_zero_false_positives(result):
    s = result["summary"]
    assert s["false_positive_trips"] == 0
    assert s["non_actions_incidents_tripped"] == 0
    kinds = {n["kind"] for n in result["negatives"]}
    assert {"Copilot only", "Webhooks only"} <= kinds  # the negatives really include those classes
    assert all(not n["tripped"] for n in result["negatives"])


def test_probe_trips_only_during_drills(result):
    probe_only = [t for t in result["trips"] if set(t["cause"]) <= {"probe_missing_run", "probe_stuck_queued"}]
    assert probe_only, "the Oct 6 drill (ecr-image.yml disabled) must be detected by the missing-run probe"
    assert all(t["drill"] for t in probe_only)


def test_committed_results_are_current(result):
    committed = json.loads(backtest.RESULTS_PATH.read_text())
    assert committed == json.loads(json.dumps(result)), "run `uv run python -m app.watcher.backtest --write`"

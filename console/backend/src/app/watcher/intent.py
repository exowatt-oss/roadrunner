"""Durable lane intent: the deploy-lane state must survive a wiped watcher store.

A repo test suite run by an automation worker once inherited the console's DATABASE_URL and ran
``TRUNCATE <every public table>`` on the production database. Every ``watch_repo_lanes`` row went
with it, so every Roadrunner-first repos read as GitHub Actions-first "never flipped", the
outage-window ledger re-baselined their (lane-disabled) deploy workflows as
``disabled_manually``, and Roadrunner deploys of the dispatch-only repos silently depended on
the fleet failsafe tripping.

Nothing in the app ever deletes a lane row (modes change; rows stay). So a lane that the last
tick saw and the database no longer has can only mean the store was lost. Every tick, before any
actuation, :func:`guard`:

1. reads the snapshot the previous tick wrote outside the database (``WATCH_INTENT_PATH``, a
   file on the app's disk);
2. if lanes of still-watched repos are missing from the database (at least
   ``LOSS_MIN`` of them, or ``LOSS_FRACTION`` of the snapshot), raises ``lane_state_lost``
   (Slack) and restores them through the same store calls the API uses, lane mode, held /
   fallback state, the pinned deploy-workflow baselines, the Roadrunner-primary inventory when
   that table is empty, and the fleet switch when its row is back at its defaults, or, with
   ``WATCH_INTENT_AUTORESTORE=false`` (or a failed restore), aborts the tick so nothing is
   actuated on a store that lost its intent;
3. writes a fresh snapshot of the (validated) database state.

Restore by hand from a snapshot or a JSON export: ``python -m app.watcher restore-lanes FILE``.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog

from app.watcher.rules import RepoConfig
from app.watcher.store import Store

log = structlog.get_logger()

VERSION = 1
LOSS_MIN = 3  # a rename or two between ticks is not a lost store
LOSS_FRACTION = 0.10
ACTOR = "watcher:intent"
REASON = "restored from the lane-intent snapshot after the watcher store lost its lanes"

_LANE_KEYS = ("repo", "mode", "reason", "updated_by", "updated_at", "held", "fallback_since", "fallback_sha")
_LANE_KEYS += ("fallback_reason", "fallback_cause")
_RR_KEYS = ("repo", "mode", "branch", "wp_repo_id", "forge_id", "hook_id", "deploy_workflows", "created_by")


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


def _dt(v: Any) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v))


def snapshot(store: Store, now: datetime) -> dict:
    """Everything needed to rebuild the lane state: lane rows, pinned workflow baselines,
    the Roadrunner-primary inventory and the fleet switch."""
    lanes = [{k: _iso(r.get(k)) for k in _LANE_KEYS} for r in store.lanes()]
    pinned = [
        {"repo": r["repo"], "workflow": r["workflow"], "baseline_state": r["baseline_state"]}
        for r in store.ledger("pinned")
    ]
    rr = [{k: r.get(k) for k in _RR_KEYS} for r in store.roadrunner_repos()]
    fleet = store.fleet()
    return {
        "version": VERSION,
        "at": now.isoformat(),
        "fleet": {"mode": fleet.get("mode") or "roadrunner", "reason": fleet.get("reason")},
        "lanes": lanes,
        "pinned": pinned,
        "roadrunner_repos": rr,
    }


def write(path: str | os.PathLike, snap: dict) -> None:
    """Atomic (temp file + rename in the same directory), owner-only."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".intent-", dir=p.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(snap, f, indent=1, sort_keys=True, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read(path: str | os.PathLike) -> dict | None:
    """The snapshot, or None when there is none yet (first run) or it is unreadable."""
    try:
        snap = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("lane_intent_unreadable", path=str(path), error=str(e))
        return None
    if not isinstance(snap, dict) or snap.get("version") != VERSION or not isinstance(snap.get("lanes"), list):
        log.warning("lane_intent_unreadable", path=str(path), error="unknown format")
        return None
    return snap


def missing_lanes(snap: dict, have: Iterable[str], watched: Iterable[str]) -> list[str]:
    """Snapshot lanes of still-watched repos that the database no longer has."""
    have_l = {r.lower() for r in have}
    watched_l = {r.lower() for r in watched}
    return sorted(
        r["repo"] for r in snap["lanes"] if r["repo"].lower() in watched_l and r["repo"].lower() not in have_l
    )


def is_loss(snap: dict, missing: list[str], watched: Iterable[str]) -> bool:
    watched_l = {r.lower() for r in watched}
    known = sum(1 for r in snap["lanes"] if r["repo"].lower() in watched_l)
    return bool(missing) and len(missing) >= max(LOSS_MIN, math.ceil(LOSS_FRACTION * known))


def restore(
    store: Store,
    snap: dict,
    watched: dict[str, RepoConfig],
    now: datetime,
    *,
    actor: str = ACTOR,
    reason: str = REASON,
) -> dict:
    """Recreate the snapshot's lanes that the database is missing (never touches a lane row
    the database still has). Order per repo: pinned baselines first, then the mode, so the
    lane logic never re-baselines a lane-disabled workflow as ``disabled_manually``. The
    caller holds the watcher lease (a tick) or must take it (the CLI)."""
    have = {r["repo"].lower() for r in store.lanes()}
    by_lower = {k.lower(): rc for k, rc in watched.items()}
    base = {(p["repo"].lower(), p["workflow"]): p["baseline_state"] for p in snap.get("pinned") or []}
    restored: list[str] = []
    held: list[str] = []
    skipped: list[str] = []
    for lane in snap["lanes"]:
        rc = by_lower.get(lane["repo"].lower())
        if rc is None:
            skipped.append(lane["repo"])
            continue
        if lane["repo"].lower() in have:
            continue
        repo = rc.repo
        if lane["mode"] == "roadrunner_first":
            current = {r["workflow"]: r for r in store.ledger_repo(repo)}
            for wf in rc.deploy_workflows:
                b = base.get((lane["repo"].lower(), wf))
                if b is None:
                    continue  # the lane logic baselines it from GitHub
                cur = current.get(wf)
                store.ledger_pin(repo, wf, b, cur["state"] if cur else None, now)
        store.lane_set_mode(repo, lane["mode"], actor, f"{reason} ({lane.get('reason') or 'no reason'})", now)
        if lane.get("held"):
            store.lane_update(
                repo,
                held=True,
                fallback_since=_dt(lane.get("fallback_since")),
                fallback_sha=lane.get("fallback_sha"),
                fallback_reason=lane.get("fallback_reason"),
                fallback_cause=lane.get("fallback_cause"),
            )
            held.append(repo)
        restored.append(repo)
    rr_restored = 0
    if not store.roadrunner_repos() and snap.get("roadrunner_repos"):
        # Only an empty inventory is a lost one: offboarding legitimately deletes single rows.
        for r in snap["roadrunner_repos"]:
            store.roadrunner_upsert(
                {k: r.get(k) for k in _RR_KEYS if k != "created_by"}
                | {"deploy_workflows": r.get("deploy_workflows") or ""},
                r.get("created_by") or actor,
                now,
            )
            rr_restored += 1
    fleet_restored = None
    fleet = store.fleet()
    want = (snap.get("fleet") or {}).get("mode")
    if want and fleet.get("mode") != want and not fleet.get("updated_at"):
        # The row is back at its defaults (never set since the loss): put the switch back.
        store.fleet_set(want, actor, reason, now)
        fleet_restored = want
    return {
        "restored": restored,
        "held": held,
        "skipped_not_watched": skipped,
        "roadrunner_repos": rr_restored,
        "fleet": fleet_restored,
        "snapshot_at": snap.get("at"),
    }


def guard(
    settings,
    store: Store,
    watched: list[RepoConfig],
    now: datetime,
    errors: list[str],
    actions: list[str],
    emit: Callable[..., None],
) -> bool:
    """Run before the tick reads lanes or actuates. False = abort the tick (no actuation)."""
    path = getattr(settings, "watch_intent_path", "")
    if not path:
        return True
    names = {rc.repo: rc for rc in watched}
    snap = read(path)
    if snap is not None:
        missing = missing_lanes(snap, (r["repo"] for r in store.lanes()), names)
        if is_loss(snap, missing, names):
            msg = (
                f"{len(missing)} deploy lanes of watched repos are missing from the watcher store "
                f"(snapshot {snap.get('at')}: {len(snap['lanes'])} lanes), e.g. {', '.join(missing[:5])}"
            )
            if not settings.watch_intent_autorestore:
                emit("lane_state_lost", msg + "; WATCH_INTENT_AUTORESTORE is off: not actuating", level="warn")
                errors.append("lane state lost: " + msg)
                return False
            try:
                out = restore(store, snap, names, now)
            except Exception as e:  # noqa: BLE001 - abort the tick rather than actuate a half-restored store
                log.exception("lane_restore_failed")
                emit(
                    "lane_state_lost", msg + f"; restore failed ({type(e).__name__}: {e}): not actuating", level="warn"
                )
                errors.append(f"lane state lost; restore failed: {e}")
                return False
            emit(
                "lane_state_lost",
                msg + f"; restored {len(out['restored'])} lanes ({len(out['held'])} held), "
                f"{out['roadrunner_repos']} Roadrunner-primary repos"
                + (f", fleet {out['fleet']}" if out["fleet"] else ""),
                level="warn",
                data=out,
            )
            actions.append(f"restored {len(out['restored'])} lanes from the lane-intent snapshot")
    try:
        write(path, snapshot(store, now))
    except OSError as e:
        errors.append(f"lane-intent snapshot not written: {e}")
    return True

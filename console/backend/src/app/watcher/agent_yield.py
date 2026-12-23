"""Shared host yield (docs/roadrunner.md): while the macOS agent (RR_YIELD_TO) runs a
workflow, the Linux agents on the same host (name prefix RR_YIELD_AGENTS) take no new work;
when it is idle again they resume. Running workflows are never touched.

Mechanism: Woodpecker agent ``filters`` are admin-set labels the server applies over the
agent's own labels on every poll. Yield = add the required label ``!rr-yield: macos`` (no task
carries it, so the agent matches nothing); resume = remove that key. ``no_schedule`` (the
operators' drain knob) and every other filter key are left alone. PATCH /agents/:id replaces
name, filters and no_schedule together, so each change is GET → modify filters → PATCH the
whole agent back.

Safety: off unless both settings are set; only prefix-matching agents that opted in with the
server-side filter ``rr-shared-host: mac-mini`` (set when the shared host's engine VM is
provisioned; no task carries that label, so it never changes scheduling) are ever modified,
so a broad prefix can never touch other engines' agents or the macOS agent; any read
error changes nothing this tick; no PATCH when an agent is already in the desired state.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

import structlog

from app.watcher.sources import WoodpeckerError

log = structlog.get_logger("watcher.agent_yield")

YIELD_KEY = "!rr-yield"
YIELD_VALUE = "macos"
# The opt-in marker in an agent's filters (formerly the pull_request pin, when the shared host's
# agents took pull requests only; they now take push and deploy work too).
OPT_IN = ("rr-shared-host", "mac-mini")


@dataclass
class YieldResult:
    # off | busy (yielding) | idle (resuming) | unknown (target missing) | error (read failed)
    state: str
    changed: list[str] = field(default_factory=list)  # "<name>: yield" / "<name>: resume"
    refused: list[str] = field(default_factory=list)  # prefix matched, but no OPT_IN marker
    errors: list[str] = field(default_factory=list)


def _filters(agent: dict) -> dict[str, str]:
    f = agent.get("filters")
    return dict(f) if isinstance(f, dict) else {}


def _eligible(agent: dict, prefix: str, target: str) -> bool:
    name = str(agent.get("name") or "")
    return (
        name.startswith(prefix)
        and name != target
        and isinstance(agent.get("id"), int)
        and _filters(agent).get(OPT_IN[0]) == OPT_IN[1]
    )


def _desired(filters: dict[str, str], busy: bool) -> dict[str, str]:
    out = {k: v for k, v in filters.items() if k != YIELD_KEY}
    if busy:
        out[YIELD_KEY] = YIELD_VALUE
    return out


def yield_agents(settings, wp) -> YieldResult:
    """One pass; never raises for Woodpecker/payload errors (the tick continues)."""
    prefix = (getattr(settings, "rr_yield_agents", "") or "").strip()
    target = (getattr(settings, "rr_yield_to", "") or "").strip()
    if not prefix or not target or wp is None:
        return YieldResult(state="off")
    try:
        agents = [a for a in wp.agents() if isinstance(a, dict)]
        busy_ids = wp.busy_agents()
    except (WoodpeckerError, ValueError, KeyError, TypeError) as e:
        log.warning("agent_yield_read_failed", error=str(e)[:200])
        return YieldResult(state="error", errors=[f"agent yield: read failed ({str(e)[:200]})"])

    targets = [a for a in agents if a.get("name") == target]
    if not targets:
        # Do nothing (not "resume all"): a missing target is ambiguous, deregistered while
        # re-registering, renamed, or past the first page of /agents, and it may still be
        # running a workflow. Keeping the last state never starts work next to a macOS build;
        # the cost is that a yield can outlive a removed macOS agent until someone fixes the
        # name or empties RR_YIELD_AGENTS and removes the key by hand (docs/roadrunner.md).
        log.warning("agent_yield_target_missing", target=target)
        return YieldResult(state="unknown", errors=[f"agent yield: agent {target!r} not registered; nothing changed"])
    busy = any(a.get("id") in busy_ids for a in targets)

    matched = [a for a in agents if str(a.get("name") or "").startswith(prefix) and a.get("name") != target]
    res = YieldResult(state="busy" if busy else "idle")
    res.refused = sorted(str(a.get("name")) for a in matched if not _eligible(a, prefix, target))
    if res.refused:
        log.info("agent_yield_refused", agents=res.refused, reason=f"no {OPT_IN[0]}: {OPT_IN[1]} filter")
    todo = [a for a in matched if _eligible(a, prefix, target) and _filters(a) != _desired(_filters(a), busy)]
    if not todo:
        return res

    # Every read before any write: one failed read changes nothing this tick.
    fresh: list[dict] = []
    try:
        for a in todo:
            got = wp.agent(a["id"])
            if not isinstance(got, dict):
                raise ValueError(f"agent {a['id']}: unexpected payload")
            fresh.append(got)
    except (WoodpeckerError, ValueError, KeyError, TypeError) as e:
        log.warning("agent_yield_read_failed", error=str(e)[:200])
        res.state = "error"
        res.errors.append(f"agent yield: read failed ({str(e)[:200]})")
        return res

    for got in fresh:
        name = str(got.get("name") or "")
        # Re-check on the fresh copy: someone may have changed it since the list read.
        if not _eligible(got, prefix, target):
            if name not in res.refused:
                res.refused.append(name)
            continue
        want = _desired(_filters(got), busy)
        if _filters(got) == want:
            continue
        body = copy.deepcopy(got)
        body["filters"] = want
        verb = "yield" if busy else "resume"
        try:
            wp.patch_agent(got["id"], body)
        except WoodpeckerError as e:
            log.warning("agent_yield_patch_failed", agent=name, error=str(e)[:200])
            res.errors.append(f"agent yield: {name}: {verb} failed ({str(e)[:200]})")
            continue
        log.info("agent_yield_changed", agent=name, agent_id=got["id"], action=verb, macos=target)
        res.changed.append(f"{name}: {verb}")
    return res

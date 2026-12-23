"""Pure classifiers for the analytics collector (unit-tested, no I/O).

* :func:`deploy_outcome` reads a Woodpecker deploy step's log: the failsafe
  deploy step always runs, and prints exactly one of the interlock verdicts.
* :func:`ci_cache_state` reads the CI steps' Dagger progress output: the
  ci-dagger dependency image says ``dep cache: miss`` (cold: dependencies were
  installed from scratch) or ``dep cache: hit`` (warm); a run whose top-level
  function calls are all ``CACHED`` did no work at all (identical tree).
* :func:`gha_kind` sorts GitHub Actions workflow files into CI / deploy.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# ----------------------------------------------------------------- deploy step

DEPLOYED = "deployed"  # the failsafe lane deployed this commit
SKIPPED = "skipped"  # interlock refused (GitHub Actions or an earlier run deployed it)
OFF = "off"  # ci_failsafe_deploy=off: the step was a no-op
FAILED = "failed"  # the step failed before/while deploying
UNKNOWN = "unknown"


def strip_ansi(line: str) -> str:
    return ANSI.sub("", line)


def deploy_outcome(lines: Iterable[str], step_state: str | None = None) -> str:
    """The failsafe deploy step's verdict, from its log lines."""
    deployed = skipped = off = False
    for raw in lines:
        line = strip_ansi(raw)
        if "interlock: deployed" in line:
            deployed = True
        elif "interlock: skipped" in line or "interlock: skip" in line:
            skipped = True
        elif "ci_failsafe_deploy=off" in line:
            off = True
    if deployed:
        return DEPLOYED
    if step_state in ("failure", "error", "killed"):
        return FAILED
    if skipped:
        return SKIPPED
    if off:
        return OFF
    return UNKNOWN


def is_deploy_step(name: str) -> bool:
    n = name.lower()
    return "deploy" in n and n != "clone"


# ----------------------------------------------------------------- CI cache state

COLD = "cold"  # a dependency image was missing: installed from scratch
WARM = "warm"  # dependency image hit; the checks ran
CACHED = "cached"  # every top-level call came from the Dagger cache: no work ran
RAN = "ran"  # ran, but printed no dependency-cache verdict (custom modules)

_DEP = re.compile(r"dep cache: (hit|miss)\b")
# Dagger's plain progress: "11  : Ci.npm DONE [27.1s]"; nested calls carry "┆".
_TOP_CALL = re.compile(r"^\s*\d+\s*:\s*([A-Z][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*) (CACHED|DONE|ERROR|CANCELED)\b")


def step_cache_state(lines: Iterable[str]) -> str | None:
    """One CI step: cold / warm / cached / ran, or None if it never called Dagger."""
    dep: set[str] = set()
    calls: list[str] = []
    for raw in lines:
        line = strip_ansi(raw)
        m = _DEP.search(line)
        if m:
            dep.add(m.group(1))
            continue
        if "┆" in line:
            continue
        c = _TOP_CALL.match(line)
        if c and c.group(1) not in ("Address", "Query"):
            calls.append(c.group(3))
    if "miss" in dep:
        return COLD
    if "hit" in dep:
        return WARM
    if calls and all(c == "CACHED" for c in calls):
        return CACHED
    if calls:
        return RAN
    return None


def ci_cache_state(per_step: Iterable[str | None]) -> str | None:
    """Combine the CI steps of one pipeline: any cold step makes the run cold."""
    states = [s for s in per_step if s]
    if not states:
        return None
    for s in (COLD, WARM, RAN):
        if s in states:
            return s
    return CACHED


# ----------------------------------------------------------------- GitHub Actions

_CI_FILES = {
    "ci.yml",
    "ci.yaml",
    "test.yml",
    "test.yaml",
    "tests.yml",
    "tests.yaml",
    "pr-checks.yml",
    "pr-checks.yaml",
    "build.yml",
    "build.yaml",
}


def gha_kind(path: str, overrides: dict[str, str] | None = None) -> str | None:
    """`.github/workflows/deploy-app.yml` → 'deploy'; CI files → 'ci'; else None."""
    f = path.rsplit("/", 1)[-1].split("@", 1)[0].lower()
    if overrides and f in overrides:
        return overrides[f]
    if f in _CI_FILES:
        return "ci"
    if "docs" in f:
        return None
    if "deploy" in f or f in ("ecr-image.yml", "ecr-image.yaml"):
        return "deploy"
    return None


def parse_gha_overrides(spec: str) -> dict[str, dict[str, str]]:
    """``ANALYTICS_GHA_WORKFLOWS``: ``Owner/name=ci:a.yml|b.yml;deploy:c.yml, …``.

    Returns ``{repo_lower: {file_lower: kind}}``; malformed parts are ignored.
    """
    out: dict[str, dict[str, str]] = {}
    for entry in (spec or "").split(","):
        if "=" not in entry:
            continue
        repo, rest = entry.split("=", 1)
        files: dict[str, str] = {}
        for part in rest.split(";"):
            if ":" not in part:
                continue
            kind, names = part.split(":", 1)
            kind = kind.strip().lower()
            if kind not in ("ci", "deploy", "ignore"):
                continue
            for n in names.split("|"):
                if n.strip():
                    files[n.strip().lower()] = kind
        if repo.strip() and files:
            out[repo.strip().lower()] = files
    return out

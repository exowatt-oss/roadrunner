"""Refresh the backtest fixtures from real history (network; run by hand).

    cd backend
    GITHUB_TOKEN=$(gh auth token) uv run python scripts/backtest_fetch.py --since 2026-07-01
    uv run python -m app.watcher.backtest --write

* githubstatus.com: every incident in ``history.json`` since ``--since``, with
  each update's status and affected-component transitions.
* GitHub (read-only): web-app's first-parent main history (push time = the
  earliest push-event run for the commit, else the committer date), files per
  commit, every ``ecr-image.yml`` run, and per-run queue time (run created →
  first job started).

Only the fields the backtest needs are kept, so the fixtures stay small and
contain nothing sensitive.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "backtest"
SP = "https://www.githubstatus.com"
GH = "https://api.github.com"
REPO = "acme-apps/web-app"


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fetch_statuspage(since: datetime) -> list[dict]:
    codes: list[str] = []
    with httpx.Client(timeout=30) as c:
        for page in range(1, 8):
            months = c.get(f"{SP}/history.json", params={"page": page}).json().get("months", [])
            if not months:
                break
            for m in months:
                codes += [i["code"] for i in m.get("incidents", [])]
            last = months[-1]
            if datetime(last["year"], _month(last["name"]), 1, tzinfo=UTC) < since.replace(day=1):
                break

        def one(code: str) -> dict:
            return c.get(f"{SP}/api/v2/incidents/{code}.json").json()["incident"]

        with ThreadPoolExecutor(8) as ex:
            raw = list(ex.map(one, sorted(set(codes))))
    out = []
    for i in raw:
        if _ts(i["created_at"]) < since:
            continue
        out.append(
            {
                "id": i["id"],
                "name": i["name"],
                "impact": i["impact"],
                "created_at": i["created_at"],
                "monitoring_at": i.get("monitoring_at"),
                "resolved_at": i.get("resolved_at"),
                "shortlink": i.get("shortlink"),
                "updates": [
                    {
                        "at": u["display_at"],
                        "status": u["status"],
                        "components": [[a["name"], a["new_status"]] for a in (u.get("affected_components") or [])],
                    }
                    for u in sorted(i["incident_updates"], key=lambda u: u["display_at"])
                ],
            }
        )
    return sorted(out, key=lambda i: i["created_at"])


def _month(name: str) -> int:
    return datetime.strptime(name, "%B").month


def fetch_history(since: datetime, token: str) -> dict:
    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    with httpx.Client(timeout=30, headers=h) as c:

        def pages(url: str, key: str | None = None, params: dict | None = None) -> list:
            items, nxt, p = [], url, dict(params or {}, per_page=100)
            while nxt:
                r = c.get(nxt, params=p)
                r.raise_for_status()
                data = r.json()
                items += data[key] if key else data
                m = re.search(r'<([^>]+)>;\s*rel="next"', r.headers.get("link", ""))
                nxt, p = (m.group(1), None) if m else (None, None)
            return items

        since_s = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        commits = {x["sha"]: x for x in pages(f"{GH}/repos/{REPO}/commits", params={"sha": "main", "since": since_s})}
        runs = pages(f"{GH}/repos/{REPO}/actions/runs", "workflow_runs", {"created": f">={since:%Y-%m-%d}"})
        head = c.get(f"{GH}/repos/{REPO}/commits/main").json()["sha"]
        chain, s = [], head
        while s in commits:
            chain.append(s)
            ps = commits[s]["parents"]
            s = ps[0]["sha"] if ps else None

        def files(sha: str) -> list[str]:
            return [f["filename"] for f in c.get(f"{GH}/repos/{REPO}/commits/{sha}").json().get("files", [])]

        def first_start(run_id: int) -> str | None:
            jobs = c.get(
                f"{GH}/repos/{REPO}/actions/runs/{run_id}/jobs", params={"filter": "all", "per_page": 100}
            ).json()
            starts = [j["started_at"] for j in jobs.get("jobs", []) if j.get("started_at")]
            return min(starts) if starts else None

        with ThreadPoolExecutor(8) as ex:
            fmap = dict(zip(chain, ex.map(files, chain), strict=True))
            starts = dict(zip([r["id"] for r in runs], ex.map(first_start, [r["id"] for r in runs]), strict=True))

    push_runs: dict[str, str] = {}
    for r in runs:
        if r["event"] == "push":
            push_runs[r["head_sha"]] = min(push_runs.get(r["head_sha"], r["created_at"]), r["created_at"])
    return {
        "repo": REPO,
        "since": since_s,
        "main_first_parent": [
            {
                "sha": s,
                "pushed_at": push_runs.get(s, commits[s]["commit"]["committer"]["date"]),
                "committed_at": commits[s]["commit"]["committer"]["date"],
                "message": commits[s]["commit"]["message"].split("\n")[0][:120],
                "files": fmap[s][:50],
            }
            for s in reversed(chain)
        ],
        "deploy_runs": [
            {
                "id": r["id"],
                "head_sha": r["head_sha"],
                "event": r["event"],
                "conclusion": r["conclusion"],
                "created_at": r["created_at"],
            }
            for r in runs
            if r["path"].endswith("/ecr-image.yml")
        ],
        "queue": [
            {
                "id": r["id"],
                "workflow": r["path"].rsplit("/", 1)[-1],
                "created_at": r["created_at"],
                "started_at": starts[r["id"]] or r["updated_at"],
            }
            for r in runs
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-07-01")
    args = ap.parse_args()
    since = datetime.fromisoformat(args.since).replace(tzinfo=UTC)
    OUT.mkdir(parents=True, exist_ok=True)
    inc = fetch_statuspage(since)
    (OUT / "statuspage_incidents.json").write_text(json.dumps({"source": SP, "incidents": inc}, indent=1) + "\n")
    print(f"{len(inc)} incidents")
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        hist = fetch_history(since, token)
        (OUT / "web-app_history.json").write_text(json.dumps(hist, indent=1) + "\n")
        n_main, n_deploy, n_runs = len(hist["main_first_parent"]), len(hist["deploy_runs"]), len(hist["queue"])
        print(f"{n_main} main commits, {n_deploy} deploy runs, {n_runs} runs")


if __name__ == "__main__":
    main()

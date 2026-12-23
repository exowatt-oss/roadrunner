"""Demo upstreams for local development, visual QA and tests.

An ``httpx.MockTransport`` that answers with the real wire formats of
Woodpecker v3, Tempo 2.5 (OTLP-JSON, base64 ids) and Loki (collector `loki`
exporter JSON lines), so the same adapters run against this and against
production. Everything is generated
relative to "now" so live views visibly move. Only on with
``ROADRUNNER_DEMO_MODE=true``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx

CYCLE_S = 420  # the "running" demo pipeline restarts every 7 minutes


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _hex(seed: str, n: int) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[: n * 2]


def _b64(hexstr: str) -> str:
    return base64.b64encode(bytes.fromhex(hexstr)).decode()


def _now() -> float:
    return time.time()


# ------------------------------------------------------------------ woodpecker

REPOS = [
    {"id": 1, "owner": "acme-apps", "name": "web-app", "full_name": "acme-apps/web-app"},
    {"id": 2, "owner": "acme-apps", "name": "api-service", "full_name": "acme-apps/api-service"},
    {"id": 3, "owner": "acme-org", "name": "demo-repo", "full_name": "acme-org/demo-repo"},
]
MESSAGES = [
    "fix(dashboard): keep status tiles stable while the stream reconnects",
    "feat(alerts): group alerts by service and severity",
    "chore(deps): bump vite to 7.3",
    "ci: run Dagger checks under Woodpecker",
    "refactor(api-client): generate types from the new OpenAPI contract",
    "fix(auth): refresh tokens before expiry on long-lived tabs",
    "feat(reports): export the daily summary as CSV",
    "test: cover schedule editor edge cases",
]
AUTHORS = ["alice", "bob", "carol", "dave"]

# Step plan per workflow: (name, seconds). The dagger step dominates.
CI_STEPS = [("clone", 6), ("dagger", 214)]
DEPLOY_STEPS = [("clone", 5), ("deploy", 71)]


def _pipeline(repo: dict[str, Any], number: int, now: float) -> dict[str, Any]:
    """Deterministic pipeline #number for a repo; the newest one on repo 1 is live."""
    rid = repo["id"]
    rnd = random.Random(rid * 1000 + number)
    latest = 40 - rid * 7
    cycle_start = now - (now % CYCLE_S)
    age = (latest - number) * (2400 + rid * 600) + rnd.randint(0, 900)
    created = cycle_start - age if not (rid == 1 and number == latest) else cycle_start
    branch = "main" if number % 3 else rnd.choice(["feat/alert-groups", "fix/status-tiles", "renovate/vite-7.x"])
    event = "push" if branch == "main" else "pull_request"
    sha = _hex(f"{rid}:{number}", 20)
    failing = (rid == 1 and number == latest - 2) or (rid == 2 and number == latest - 1)
    with_deploy = branch == "main"
    workflows = []
    t = created + 4
    pid = 1
    ci_failed = False
    for wname, steps in [("ci", CI_STEPS)] + ([("deploy", DEPLOY_STEPS)] if with_deploy else []):
        wstart = t
        wpid = pid
        pid += 1
        children = []
        for sname, secs in steps:
            secs = secs + rnd.randint(-15, 25) if secs > 20 else secs
            s_start, s_end = t, t + secs
            exit_code = 0
            if ci_failed:
                state, st, fn = "skipped", 0, 0
            elif now < s_start:
                state, st, fn = "pending", 0, 0
            elif now < s_end:
                state, st, fn = "running", int(s_start), 0
            else:
                state, st, fn = "success", int(s_start), int(s_end)
                if failing and sname == "dagger":
                    state, exit_code = "failure", 1
            children.append(
                {
                    "id": rid * 100000 + number * 10 + pid,
                    "uuid": _hex(f"step:{rid}:{number}:{pid}", 16),
                    "pipeline_id": rid * 1000 + number,
                    "pid": pid,
                    "ppid": wpid,
                    "name": sname,
                    "state": state,
                    "error": "exit status 1" if exit_code else "",
                    "failure": "",
                    "exit_code": exit_code,
                    "started": st,
                    "finished": fn,
                    "type": "clone" if sname == "clone" else "commands",
                }
            )
            pid += 1
            t = s_end
        states = {c["state"] for c in children}
        if states == {"skipped"}:
            wstate = "skipped"
        elif "failure" in states:
            wstate = "failure"
            ci_failed = True
        elif states == {"pending"}:
            wstate = "pending"
        elif "running" in states or "pending" in states:
            wstate = "running"
        else:
            wstate = "success"
        workflows.append(
            {
                "id": rid * 10000 + number * 10 + wpid,
                "pipeline_id": rid * 1000 + number,
                "pid": wpid,
                "name": wname,
                "state": wstate,
                "error": "",
                "started": int(wstart) if wstate not in ("pending", "skipped") else 0,
                "finished": int(t) if wstate in ("success", "failure") else 0,
                "agent_id": 1,
                "platform": "linux/amd64",
                "environ": {},
                "children": children,
            }
        )
    wstates = [w["state"] for w in workflows]
    if "failure" in wstates:
        status = "failure"
    elif "running" in wstates:
        status = "running"
    elif all(w == "pending" for w in wstates):
        status = "pending"
    elif "pending" in wstates:
        status = "running"
    else:
        status = "success"
    started = int(created + 2) if status != "pending" else 0
    finished = max((w["finished"] for w in workflows), default=0) if status in ("success", "failure") else 0
    return {
        "id": rid * 1000 + number,
        "number": number,
        "author": rnd.choice(AUTHORS),
        "parent": 0,
        "event": event,
        "event_reason": [],
        "status": status,
        "errors": None,
        "created": int(created),
        "updated": int(now),
        "started": started,
        "finished": finished,
        "deploy_to": "",
        "deploy_task": "",
        "commit": sha,
        "branch": branch,
        "ref": f"refs/heads/{branch}" if event == "push" else f"refs/pull/{number + 200}/head",
        "refspec": "",
        "title": "",
        "message": rnd.choice(MESSAGES),
        "timestamp": int(created - 30),
        "sender": rnd.choice(AUTHORS),
        "author_avatar": "",
        "author_email": "",
        "forge_url": f"https://github.com/{repo['full_name']}/commit/{sha}",
        "reviewed_by": "",
        "reviewed": 0,
        "changed_files": None,
        "variables": None,
        "pr_labels": None,
        "is_prerelease": False,
        "from_fork": False,
        "workflows": workflows,
    }


def _latest(repo: dict[str, Any]) -> int:
    return 40 - repo["id"] * 7


def _repo_json(repo: dict[str, Any], now: float, with_last: bool) -> dict[str, Any]:
    out = {
        "id": repo["id"],
        "forge_id": 1,
        "forge_remote_id": str(10000 + repo["id"]),
        "org_id": 1,
        "owner": repo["owner"],
        "name": repo["name"],
        "full_name": repo["full_name"],
        "avatar_url": "",
        "forge_url": f"https://github.com/{repo['full_name']}",
        "clone_url": f"https://github.com/{repo['full_name']}.git",
        "default_branch": "main",
        "private": True,
        "trusted": {"network": False, "volumes": False, "security": False},
        "visibility": "private",
        "active": True,
    }
    if with_last:
        p = _pipeline(repo, _latest(repo), now)
        p.pop("workflows", None)
        out["last_pipeline"] = p
    return out


def _log_lines(step_name: str, number: int, started: int, finished: int, failed: bool, now: float) -> list[dict]:
    if not started:
        return []
    if step_name == "clone":
        text = [
            "+ git init --object-format sha1 -b main",
            "Initialized empty Git repository in /woodpecker/src/github.com/acme-apps/web-app/.git/",
            "+ git remote add origin https://github.com/acme-apps/web-app.git",
            "+ git fetch --no-tags --depth=1 --filter=tree:0 origin +HEAD:",
            "+ git reset --hard -q FETCH_HEAD",
            "+ git submodule update --init --recursive --depth=1",
        ]
    elif step_name == "deploy":
        text = [
            "+ dagger call --source=. deploy --target=planner",
            "▶ connect 1.4s",
            "▶ load module: ./ci 3.1s",
            '▶ Ci.deploy(target: "planner"): String! 64.2s',
            "  POST deploy-api /api/containers/demo-repo/redeploy → 200",
            "  health check https://web-app.example.com/api/healthz → 200",
            "deployed demo-repo@" + _hex(f"d{number}", 4),
        ]
    else:
        text = [
            "+ dagger version",
            "dagger v0.21.10 (docker-image://registry.dagger.io/engine:v0.21.10) linux/amd64",
            "+ dagger call --source=. ci",
            "▶ connect 2.1s",
            "▶ load module: ./ci 6.3s",
            "▶ parsing command line arguments 0.0s",
            "▶ Ci.ci: Void 3m24s",
            "  ✔ Ci.lint: Void 38.2s",
            "  ✔ Ci.typecheck: Void 51.7s",
            "  " + ("✘" if failed else "✔") + " Ci.test: Void 2m03s",
            "  ✔ Ci.build: Directory! 1m12s",
        ]
        if failed:
            text += [
                "",
                " FAIL  src/features/fleet/alarms.test.tsx > groups alarms by site",
                "AssertionError: expected [ 'site-2b1c', 'site-9e01' ] to deeply equal [ 'site-9e01', 'site-2b1c' ]",
                "",
                'Error: process "npx vitest run --reporter=dot" did not complete successfully: exit code: 1',
            ]
        else:
            text += ["", "Trace: open in ci.example.com"]
    end = finished or now
    span = max(1.0, end - started)
    if not finished:
        visible = max(1, int(len(text) * min(1.0, (now - started) / 200)))
        text = text[:visible]
    return [
        {
            "id": i + 1,
            "step_id": 0,
            "time": int(i * span / max(1, len(text))),
            "line": i,
            "data": base64.b64encode(t.encode()).decode(),
            "type": 0,
        }
        for i, t in enumerate(text)
    ]


# ------------------------------------------------------------------ dagger trace

# (name, parent, start_s, dur_s, cached, internal, error, logs)
_PLAN = [
    ("connect", "root", 0.0, 2.1, False, False, False, []),
    ("starting engine", "connect", 0.0, 0.4, False, False, False, []),
    ("connecting to engine", "connect", 0.4, 0.8, False, False, False, ["engine v0.21.10 (Linux, amd64)"]),
    ("starting session", "connect", 1.2, 0.9, False, False, False, []),
    ("load module: ./ci", "root", 2.1, 6.3, False, False, False, []),
    ("finding module configuration", "load module: ./ci", 2.1, 0.3, False, False, False, []),
    ("initializing module", "load module: ./ci", 2.4, 4.1, True, False, False, []),
    ("inspecting module metadata", "load module: ./ci", 6.5, 1.2, False, False, False, []),
    ("loading type definitions", "load module: ./ci", 7.7, 0.7, False, False, False, []),
    ("parsing command line arguments", "root", 8.4, 0.02, False, False, False, []),
    ("Ci.ci: Void", "root", 8.5, 204.0, False, False, False, []),
    ("Ci.lint: Void", "Ci.ci: Void", 8.6, 38.2, False, False, False, []),
    ('Container.from(address: "node:22-bookworm-slim")', "Ci.lint: Void", 8.6, 0.6, True, False, False, []),
    ("exec npm ci", "Ci.lint: Void", 9.2, 0.4, True, False, False, []),
    (
        "exec npm run lint",
        "Ci.lint: Void",
        9.6,
        37.1,
        False,
        False,
        False,
        ["> web-app@0.0.0 lint", "> eslint .", "", "✔ 412 files linted, 0 problems"],
    ),
    ("Ci.typecheck: Void", "Ci.ci: Void", 8.6, 51.7, False, False, False, []),
    ("exec npm ci", "Ci.typecheck: Void", 8.7, 0.4, True, False, False, []),
    (
        "exec npm run typecheck",
        "Ci.typecheck: Void",
        9.1,
        51.1,
        False,
        False,
        False,
        ["> web-app@0.0.0 typecheck", "> tsc -b --noEmit"],
    ),
    ("Ci.test: Void", "Ci.ci: Void", 8.6, 123.4, False, False, None, []),
    ("exec npm ci", "Ci.test: Void", 8.7, 0.4, True, False, False, []),
    (
        "exec npx vitest run --reporter=dot",
        "Ci.test: Void",
        9.1,
        122.8,
        False,
        False,
        None,
        [
            "",
            " RUN  v4.1.2 /src",
            "",
            "·································································",
            "·································································",
            "",
            " Test Files  148 passed (148)",
            "      Tests  1206 passed (1206)",
            "   Duration  118.40s",
        ],
    ),
    ("Ci.build: Directory!", "Ci.ci: Void", 132.2, 72.1, False, False, False, []),
    ("exec npm ci", "Ci.build: Directory!", 132.3, 0.5, True, False, False, []),
    (
        "exec npm run build",
        "Ci.build: Directory!",
        132.8,
        71.2,
        False,
        False,
        False,
        [
            "> web-app@0.0.0 build",
            "> tsc -b && vite build",
            "vite v7.3.0 building for production...",
            "✓ 2841 modules transformed.",
            "dist/index.html                   0.71 kB │ gzip:   0.39 kB",
            "dist/assets/index-Cq3k1dPa.css   61.40 kB │ gzip:  10.82 kB",
            "dist/assets/index-BvA2xQe1.js   948.15 kB │ gzip: 281.03 kB",
            "✓ built in 66.18s",
        ],
    ),
    ('Directory.export(path: "dist")', "Ci.build: Directory!", 204.0, 0.4, False, False, False, []),
    ("buildkit solve", "exec npm run build", 133.0, 70.8, False, True, False, []),
]

_FAIL_LOGS = [
    "",
    " RUN  v4.1.2 /src",
    "",
    "··········································x······················",
    "",
    " FAIL  src/features/fleet/alarms.test.tsx > groups alarms by site",
    "AssertionError: expected [ 'site-2b1c', 'site-9e01' ] to deeply equal [ 'site-9e01', 'site-2b1c' ]",
    " ❯ src/features/fleet/alarms.test.tsx:88:31",
    "",
    " Test Files  1 failed | 147 passed (148)",
    "      Tests  1 failed | 1205 passed (1206)",
]


def _trace_spec(repo: dict[str, Any], number: int, now: float) -> dict[str, Any] | None:
    """Locate the dagger step for pipeline #number and derive its trace."""
    p = _pipeline(repo, number, now)
    for w in p["workflows"]:
        for c in w["children"]:
            if c["name"] == "dagger" and c["started"]:
                return {
                    "pipeline": p,
                    "trace_id": _hex(f"trace:{repo['id']}:{number}", 16),
                    "start": float(c["started"]) + 3.0,
                    "end": float(c["finished"]) if c["finished"] else None,
                    "failed": c["state"] == "failure",
                }
    return None


def _trace_otlp(repo: dict[str, Any], spec: dict[str, Any], now: float) -> dict[str, Any]:
    p = spec["pipeline"]
    tid = spec["trace_id"]
    t0 = spec["start"]
    failed = spec["failed"]
    ids = {"root": _hex(f"{tid}:root", 8)}
    spans: list[dict[str, Any]] = []

    def attr(k: str, v: Any) -> dict[str, Any]:
        if isinstance(v, bool):
            return {"key": k, "value": {"boolValue": v}}
        if isinstance(v, int):
            return {"key": k, "value": {"intValue": str(v)}}
        return {"key": k, "value": {"stringValue": str(v)}}

    total = 212.6
    if not spec["end"] and now < t0 + total:
        horizon = now - t0  # only spans that have ended are in Tempo
    else:
        horizon = 1e9
    for idx, (name, parent, st, dur, cached, internal, err, _logs) in enumerate(_PLAN):
        key = f"{name}#{idx}"
        sid = _hex(f"{tid}:{key}", 8)
        ids[name] = ids.get(name) or sid
        ids[key] = sid
        if st + dur > horizon:
            continue
        is_err = bool(err) or (err is None and failed)
        pid = ids.get(parent)
        a = [attr("dagger.io/dag.digest", "xxh3:" + _hex(key, 8))]
        if cached:
            a.append(attr("dagger.io/dag.cached", True))
        if internal:
            a.append(attr("dagger.io/ui.internal", True))
        if name.startswith("Ci."):
            a.append(attr("dagger.io/ui.boundary", True))
        if name.startswith("exec "):
            a.append(attr("dagger.io/ui.passthrough", False))
        spans.append(
            {
                "traceId": _b64(tid),
                "spanId": _b64(sid),
                "parentSpanId": _b64(pid) if pid else "",
                "name": name,
                "kind": "SPAN_KIND_INTERNAL",
                "startTimeUnixNano": str(int((t0 + st) * 1e9)),
                "endTimeUnixNano": str(int((t0 + st + dur) * 1e9)),
                "attributes": a,
                "status": {"code": 2, "message": "exit code: 1"} if is_err else {},
            }
        )
    root_end = t0 + 0.0 + 212.6
    if horizon >= 212.6:
        spans.insert(
            0,
            {
                "traceId": _b64(tid),
                "spanId": _b64(ids["root"]),
                "parentSpanId": "",
                "name": "dagger call --source=. ci",
                "kind": "SPAN_KIND_INTERNAL",
                "startTimeUnixNano": str(int(t0 * 1e9)),
                "endTimeUnixNano": str(int(root_end * 1e9)),
                "attributes": [attr("dagger.io/ui.reveal", True)],
                "status": {"code": 2, "message": "exit code: 1"} if failed else {"code": 1},
            },
        )
    resource = [
        attr("service.name", "dagger-woodpecker"),
        attr("git.sha", p["commit"]),
        attr("repo", repo["full_name"]),
        attr("woodpecker.pipeline", str(p["number"])),
        attr("woodpecker.repo_id", str(repo["id"])),
        attr("git.branch", p["branch"]),
    ]
    return {
        "batches": [
            {
                "resource": {"attributes": resource},
                "scopeSpans": [{"scope": {"name": "dagger.io/engine"}, "spans": spans}],
            }
        ]
    }


def _span_logs(repo: dict[str, Any], spec: dict[str, Any], now: float) -> list[list[str]]:
    tid = spec["trace_id"]
    t0 = spec["start"]
    out: list[list[str]] = []
    for idx, (name, _parent, st, dur, _c, _i, err, logs) in enumerate(_PLAN):
        if err is None and spec["failed"]:
            logs = _FAIL_LOGS
        if not logs:
            continue
        sid = _hex(f"{tid}:{name}#{idx}", 8)
        for j, line in enumerate(logs):
            ts = t0 + st + (dur * (j + 1) / (len(logs) + 1))
            if ts > now:
                break
            body = {
                "body": line,
                "traceid": tid,
                "spanid": sid,
                "severity": "",
                "attributes": {"stdio.stream": 2 if "FAIL" in line or "Error" in line else 1},
                "resources": {"service.name": "dagger-woodpecker"},
            }
            out.append([str(int(ts * 1e9)), json.dumps(body)])
    return out


# ------------------------------------------------------------------ transport


def reconciler_metrics(role: str, now: float) -> str:
    """wp-reconciler textfile metrics as node_exporter serves them (a primary and a secondary host)."""
    t = int(now) - (12 if role == "primary" else 31)
    lines = [
        f'wp_reconciler_last_tick_timestamp_seconds{{reconciler="{role}"}} {t}',
        f'wp_reconciler_last_success_timestamp_seconds{{reconciler="{role}"}} {t}',
        f'wp_reconciler_github_up{{reconciler="{role}"}} 1',
        f'wp_reconciler_woodpecker_up{{reconciler="{role}"}} 1',
        f'wp_reconciler_repos{{reconciler="{role}"}} 31',
        f'wp_reconciler_missing_shas{{reconciler="{role}"}} 0',
        f'wp_reconciler_missing_oldest_age_seconds{{reconciler="{role}"}} 0',
    ]
    if role == "secondary":
        lines.append('wp_reconciler_peer_alive{reconciler="secondary"} 1')
    acts = {"primary": {("redeliver", "ok"): 3, ("inject", "ok"): 2, ("manual", "ok"): 0}, "secondary": {}}[role]
    for (a, r), n in acts.items():
        lines.append(f'wp_reconciler_actions_24h{{action="{a}",reconciler="{role}",result="{r}"}} {n}')
    if role == "primary":
        for repo, total, failed in (
            ("acme-apps/web-app", 41, 0),
            ("acme-org/calorimeter", 38, 3),
            ("acme-org/legal-tracker", 212, 2),
            ("acme-org/reports", 57, 0),
        ):
            lab = f'reconciler="primary",repo="{repo}"'
            lines += [
                f"wp_webhook_deliveries_24h{{{lab}}} {total}",
                f"wp_webhook_failed_deliveries_24h{{{lab}}} {failed}",
                f"wp_webhook_last_delivery_timestamp_seconds{{{lab}}} {int(now) - 95}",
            ]
    return "\n".join(lines) + "\n"


def engine_metrics(vm: str, now: float) -> str:
    """node_exporter on a Dagger engine host (demo: Engine 1 busy, Engine 2 lighter, its cache on its own disk)."""
    busy = vm == "1"
    ncpu = 8
    # Counters that advance with wall time, so two scrapes give a steady CPU rate.
    idle_share = 0.38 if busy else 0.81
    lines = []
    for c in range(ncpu):
        t = now + c * 13.0
        lines.append(f'node_cpu_seconds_total{{cpu="{c}",mode="idle"}} {t * idle_share:.2f}')
        lines.append(f'node_cpu_seconds_total{{cpu="{c}",mode="iowait"}} {t * 0.03:.2f}')
        lines.append(f'node_cpu_seconds_total{{cpu="{c}",mode="user"}} {t * (0.97 - idle_share):.2f}')
    gib = 1024**3
    root_free = (129 if busy else 268) * gib
    lines += [
        f'node_uname_info{{nodename="engine-{vm}",release="6.12.48"}} 1',
        f"node_memory_MemTotal_bytes {23.5 * gib:.0f}",
        f"node_memory_MemAvailable_bytes {(7.1 if busy else 16.4) * gib:.0f}",
        f'node_filesystem_size_bytes{{device="/dev/sda1",fstype="ext4",mountpoint="/"}} {295 * gib:.0f}',
        f'node_filesystem_avail_bytes{{device="/dev/sda1",fstype="ext4",mountpoint="/"}} {root_free:.0f}',
        f"node_load1 {11.4 if busy else 2.6}",
        f"node_boot_time_seconds {int(now) - (6 * 86400 + 3600 if busy else 5 * 3600)}",
        f"node_time_seconds {now:.3f}",
        'node_systemd_unit_state{name="dagger-engine.service",state="active",type="simple"} 1',
        'node_systemd_unit_state{name="woodpecker-agent@1.service",state="active",type="simple"} 1',
        # dagger-engine.prom (textfile): the engine's own view.
        "dagger_engine_up 1",
        f"dagger_engine_sessions {3 if busy else 1}",
        f"dagger_engine_execs {5 if busy else 0}",
        f"dagger_engine_start_time_seconds {int(now) - (2 * 86400 if busy else 3 * 3600)}",
        f"dagger_engine_dagql_cache_entries {18234 if busy else 4417}",
        f'dagger_engine_memory_bytes{{scope="container"}} {(5.2 if busy else 0.3) * gib:.0f}',
        f'dagger_engine_memory_max_bytes{{scope="container"}} {21 * gib:.0f}',
        f'dagger_engine_oom_kills_total{{scope="container"}} {0 if busy else 1}',
    ]
    if busy:
        lines.append(f"dagger_engine_cache_bytes {84.2 * gib:.0f}")
        lines += [
            'dagger_ci_vm_oom_kills{window="24h",kind="memcg"} 0',
            'dagger_ci_vm_oom_kills{window="7d",kind="memcg"} 1',
            'dagger_ci_vm_oom_kills{window="24h",kind="global"} 0',
            'dagger_ci_vm_oom_kills{window="7d",kind="global"} 0',
            f"dagger_ci_vm_last_oom_kill_timestamp_seconds {int(now) - 2 * 86400 - 5400}",
        ]
    else:
        lines += [
            f'node_filesystem_size_bytes{{device="/dev/sdb",fstype="ext4",mountpoint="/srv/dagger"}} {200 * gib:.0f}',
            f'node_filesystem_avail_bytes{{device="/dev/sdb",fstype="ext4",mountpoint="/srv/dagger"}} {187 * gib:.0f}',
        ]
    return "\n".join(lines) + "\n"


def _json(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


def _repo_by_id(rid: int) -> dict[str, Any] | None:
    return next((r for r in REPOS if r["id"] == rid), None)


def handle(request: httpx.Request) -> httpx.Response:
    now = _now()
    host = request.url.host
    path = request.url.path
    q = request.url.params

    if host == "demo-woodpecker":
        if path == "/api/user":
            return _json({"id": 1, "login": "roadrunner-readonly", "admin": True})
        if path == "/api/user/repos":
            return _json([_repo_json(r, now, True) for r in REPOS])
        if path == "/api/user/feed":
            feed = []
            for r in REPOS:
                for n in range(_latest(r), _latest(r) - 6, -1):
                    p = _pipeline(r, n, now)
                    p.pop("workflows", None)
                    p.update({"repo_id": r["id"], "full_name": r["full_name"], "name": r["name"], "owner": r["owner"]})
                    feed.append(p)
            feed.sort(key=lambda p: p["created"], reverse=True)
            return _json(feed[:20])
        if path == "/api/queue/info":
            running = sum(1 for r in REPOS if _pipeline(r, _latest(r), now)["status"] == "running")
            return _json(
                {
                    "pending": None,
                    "waiting_on_deps": None,
                    "running": [
                        {"id": str(700 + i), "agent_id": 1 + i % 2, "labels": {"tier": "0"}} for i in range(running)
                    ],
                    "stats": {
                        "worker_count": 2,
                        "pending_count": 0,
                        "waiting_on_deps_count": 0,
                        "running_count": running,
                        "completed_count": 0,
                    },
                    "paused": False,
                }
            )
        if path == "/api/agents":
            return _json(
                [
                    {
                        "id": i + 1,
                        "name": name,
                        "platform": "linux/amd64",
                        "backend": "local",
                        "capacity": 5,
                        "version": "3.18.1",
                        "last_contact": int(now) - 4,
                        "no_schedule": False,
                        "custom_labels": {"tier": "0"},
                        "token": "REDACTED",
                    }
                    for i, name in enumerate(("engine-1-agent-1", "engine-2-agent-1"))
                ]
            )
        m = re.fullmatch(r"/api/repos/(\d+)", path)
        if m:
            r = _repo_by_id(int(m.group(1)))
            return _json(_repo_json(r, now, False)) if r else _json({"message": "not found"}, 404)
        m = re.fullmatch(r"/api/repos/(\d+)/pipelines", path)
        if m:
            r = _repo_by_id(int(m.group(1)))
            if not r:
                return _json({"message": "not found"}, 404)
            page = int(q.get("page", "1"))
            per = int(q.get("perPage", "25"))
            nums = list(range(_latest(r), 0, -1))[(page - 1) * per : page * per]
            out = []
            for n in nums:
                p = _pipeline(r, n, now)
                p.pop("workflows", None)
                if q.get("branch") and p["branch"] != q.get("branch"):
                    continue
                if q.get("status") and p["status"] != q.get("status"):
                    continue
                out.append(p)
            return _json(out)
        m = re.fullmatch(r"/api/repos/(\d+)/pipelines/(\d+)", path)
        if m:
            r = _repo_by_id(int(m.group(1)))
            n = int(m.group(2))
            if not r or n < 1 or n > _latest(r):
                return _json({"message": "not found"}, 404)
            return _json(_pipeline(r, n, now))
        m = re.fullmatch(r"/api/repos/(\d+)/logs/(\d+)/(\d+)", path)
        if m:
            r = _repo_by_id(int(m.group(1)))
            n, step_id = int(m.group(2)), int(m.group(3))
            if not r:
                return _json({"message": "not found"}, 404)
            p = _pipeline(r, n, now)
            for w in p["workflows"]:
                for c in w["children"]:
                    if c["id"] == step_id:
                        return _json(
                            _log_lines(c["name"], n, c["started"], c["finished"], c["state"] == "failure", now)
                        )
            return _json({"message": "not found"}, 404)

    if host == "demo-tempo":
        if path == "/api/echo":
            return httpx.Response(200, text="echo")
        if path == "/api/search":
            query = q.get("q", "")
            sha = re.search(r'\.git\.sha = "([0-9a-f]+)"', query)
            hits = []
            for r in REPOS:
                for n in range(_latest(r), max(0, _latest(r) - 12), -1):
                    spec = _trace_spec(r, n, now)
                    if not spec:
                        continue
                    if sha and not spec["pipeline"]["commit"].startswith(sha.group(1)):
                        continue
                    if spec["end"] is None and now - spec["start"] < 10:
                        continue
                    end = spec["end"] or now
                    hits.append(
                        {
                            "traceID": spec["trace_id"],
                            "rootServiceName": "dagger-woodpecker",
                            "rootTraceName": "dagger call --source=. ci",
                            "startTimeUnixNano": str(int(spec["start"] * 1e9)),
                            "durationMs": int((end - spec["start"]) * 1000),
                            "spanSets": [{"matched": 26}],
                        }
                    )
            return _json({"traces": hits[: int(q.get("limit", "20"))], "metrics": {"inspectedTraces": 40}})
        m = re.fullmatch(r"/api/traces/([0-9a-f]{32})", path)
        if m:
            for r in REPOS:
                for n in range(_latest(r), 0, -1):
                    spec = _trace_spec(r, n, now)
                    if spec and spec["trace_id"] == m.group(1):
                        return _json(_trace_otlp(r, spec, now))
            return httpx.Response(404, text="trace not found")

    if host == "demo-loki":
        if path == "/ready":
            return httpx.Response(200, text="ready")
        if path == "/loki/api/v1/query_range":
            query = q.get("query", "")
            tid = re.search(r'"([0-9a-f]{32})"', query)
            values: list[list[str]] = []
            if tid:
                for r in REPOS:
                    for n in range(_latest(r), 0, -1):
                        spec = _trace_spec(r, n, now)
                        if spec and spec["trace_id"] == tid.group(1):
                            values = _span_logs(r, spec, now)
                            break
                    if values:
                        break
            result = [{"stream": {"exporter": "OTLP", "job": "dagger-woodpecker"}, "values": values}] if values else []
            return _json({"status": "success", "data": {"resultType": "streams", "result": result}})

    if host.startswith("demo-engine-") and path == "/metrics":
        return httpx.Response(200, text=engine_metrics(host.removeprefix("demo-engine-"), now))

    if host.startswith("demo-reconciler-") and path == "/metrics":
        return httpx.Response(200, text=reconciler_metrics(host.removeprefix("demo-reconciler-"), now))

    return httpx.Response(404, text=f"demo: no route for {host}{path}")


class DemoTransport(httpx.MockTransport):
    def __init__(self) -> None:
        super().__init__(handle)

"""The analytics collector: one bounded pass, run every minute by the
app-platform scheduled task ``python -m app.analytics collect``.

Each pass (lease-guarded, ~45 s budget):

1. sample, the engine host's node-exporter (CPU counters, memory, disk, load, engine
   unit) and Woodpecker ``/api/queue/info`` into ``an_samples``.
2. pipelines, every active Woodpecker repo's newest page (30-day backfill
   once per repo); each new or unfinished pipeline is read in detail and, once
   finished, its CI step logs (``dep cache: hit|miss`` → cold / warm / cached)
   and deploy step log (``interlock: deployed|skipped``, ``ci_failsafe_deploy=off``).
3. traces, Tempo search for ``dagger-woodpecker`` roots, then whole traces
   fetched one at a time (a burst of parallel trace reads has OOM-killed
   a memory-tight Tempo) to count Dagger ops and cached ops.
4. GitHub Actions, every 10 minutes, the same repos' CI and deploy
   workflow runs via the rr-ci-failsafe App (read-only use).

Everything is read-only towards the CI systems.
"""

from __future__ import annotations

import base64
import gzip
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

from app.analytics import classify
from app.analytics.store import META_V, AnalyticsStore
from app.config import Settings
from app.services import runkind
from app.services.engines import parse_engine_hosts
from app.services.traces import normalize_trace
from app.util import as_int, parse_prometheus, parse_time, seconds_between
from app.watcher import rules
from app.watcher.sources import GitHubApp, GitHubError

log = structlog.get_logger("analytics")

TERMINAL = {"success", "failure", "error", "killed", "skipped", "declined"}
BACKFILL_DAYS = 30
MAX_PAGES = 10
MAX_DETAILS_PER_TICK = 40
MAX_DETAIL_ATTEMPTS = 5
TRACE_WINDOW_RECENT = timedelta(hours=3)
TRACE_WINDOW_WIDE = timedelta(days=6)  # Tempo rejects searches longer than 168 h
TRACE_WIDE_EVERY = timedelta(minutes=30)
TRACE_SETTLE = timedelta(seconds=120)
MAX_TRACE_ATTEMPTS = 3
# Re-read already-counted traces that have no snapshot yet while Tempo still has them.
SNAP_FRESH = timedelta(minutes=20)
GHA_EVERY = timedelta(minutes=10)
GHA_RECENT_DAYS = 3
GHA_MAX_PAGES = 5


@dataclass
class CollectResult:
    ran: bool
    at: datetime | None = None
    counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class _Deadline:
    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        return self.end - time.monotonic()


# --------------------------------------------------------------------------- HTTP


class _Http:
    """Tiny sync GET helper; raises RuntimeError with a short, token-free reason."""

    def __init__(self, client: httpx.Client):
        self.c = client

    def get(self, url: str, *, token: str = "", params: dict | None = None, timeout: float = 10.0) -> httpx.Response:
        headers = {"Accept": "application/json", "User-Agent": "roadrunner-analytics"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            r = self.c.get(url, params=params, headers=headers, timeout=timeout)
        except httpx.HTTPError as e:
            raise RuntimeError(f"GET {url.split('?')[0]}: {type(e).__name__}") from e
        if r.status_code >= 300:
            raise RuntimeError(f"GET {url.split('?')[0]}: HTTP {r.status_code}")
        return r

    def json(self, url: str, **kw: Any) -> Any:
        r = self.get(url, **kw)
        try:
            return r.json()
        except ValueError as e:
            raise RuntimeError(f"GET {url.split('?')[0]}: not JSON") from e


# --------------------------------------------------------------------------- pure mapping


def _epoch(dt: datetime | None) -> int | None:
    return int(dt.timestamp()) if dt else None


def _span(started: datetime | None, finished: datetime | None) -> float | None:
    return seconds_between(started, finished)


def is_deploy_workflow(name: str) -> bool:
    return "deploy" in name.lower()


def pipeline_row(repo_id: int, full_name: str, p: dict[str, Any]) -> dict[str, Any]:
    """Woodpecker pipeline detail → an_pipelines row (logs not yet applied)."""
    created = parse_time(p.get("created"))
    started = parse_time(p.get("started"))
    finished = parse_time(p.get("finished"))
    status = str(p.get("status") or "unknown")
    workflows = []
    ci_start: datetime | None = None
    ci_end: datetime | None = None
    dep_s: float | None = None
    for w in p.get("workflows") or []:
        name = str(w.get("name") or "workflow")
        w_start, w_end = parse_time(w.get("started")), parse_time(w.get("finished"))
        steps = [
            {
                "id": as_int(s.get("id")),
                "n": str(s.get("name") or "step"),
                "s": str(s.get("state") or "unknown"),
                "t": s.get("type"),
                "a": _epoch(parse_time(s.get("started"))),
                "f": _epoch(parse_time(s.get("finished"))),
            }
            for s in sorted(w.get("children") or [], key=lambda s: as_int(s.get("pid")) or 0)
        ]
        workflows.append(
            {
                "n": name,
                "s": str(w.get("state") or "unknown"),
                "a": _epoch(w_start),
                "f": _epoch(w_end),
                "ag": as_int(w.get("agent_id")),
                "steps": steps,
            }
        )
        if is_deploy_workflow(name):
            d = _span(w_start, w_end)
            if d is not None:
                dep_s = d if dep_s is None else dep_s + d
        else:
            if w_start and (ci_start is None or w_start < ci_start):
                ci_start = w_start
            if w_end and (ci_end is None or w_end > ci_end):
                ci_end = w_end
    return {
        "repo_id": repo_id,
        "number": as_int(p.get("number")) or 0,
        "repo": full_name,
        "event": p.get("event"),
        "status": status,
        "branch": p.get("branch") or None,
        "commit": p.get("commit") or None,
        "created": created,
        "started": started,
        "finished": finished,
        "queue_s": _span(created, started),
        "duration_s": _span(started, finished),
        "ci_s": _span(ci_start, ci_end) if ci_end else None,
        "ci_state": None,
        "deploy_s": dep_s,
        "deploy_outcome": None,
        "workflows": workflows,
        "complete": False,
        **pipeline_meta(p),
    }


def pipeline_meta(p: dict[str, Any]) -> dict[str, Any]:
    """Run identity for the console's lists: message, author, ref, trigger."""
    msg = str(p.get("message") or p.get("title") or "").strip().splitlines()
    return {
        "message": (msg[0][:300] if msg else None) or None,
        "author": (p.get("author") or p.get("sender") or None),
        "avatar": p.get("author_avatar") or None,
        "ref": p.get("ref") or None,
        "refspec": p.get("refspec") or None,
        "trigger": runkind.trigger(p.get("event"), p.get("variables")),
        "meta_v": META_V,
    }


def log_lines(raw: Any) -> list[str]:
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict):
            continue
        data = e.get("data")
        if isinstance(data, str):
            try:
                out.append(base64.b64decode(data, validate=True).decode("utf-8", "replace").rstrip("\n"))
            except ValueError:
                out.append(data)
    return out


# dagger-engine.prom metric → sample key (per `scope` label where the metric has one).
ENGINE_TEXTFILE: dict[str, str | dict[str, str]] = {
    "dagger_engine_up": "engine_up",
    "dagger_engine_sessions": "sessions",
    "dagger_engine_execs": "execs",
    "dagger_engine_threads": "engine_threads",
    "dagger_engine_memory_bytes": {"container": "engine_mem", "exec": "exec_mem"},
    "dagger_engine_memory_max_bytes": {"container": "engine_mem_max", "exec": "exec_mem_max"},
    "dagger_engine_oom_kills_total": {"container": "oom_kills", "exec": "exec_oom_kills"},
}


def node_sample(text: str) -> dict[str, Any]:
    """node-exporter text → the engine host fields we keep."""
    out: dict[str, Any] = {}
    cpu_total = cpu_idle = cpu_iowait = 0.0
    cpus: set[str] = set()
    agents = 0
    mirror_ts: list[float] = []
    for name, labels, value in parse_prometheus(text):
        if name == "node_cpu_seconds_total":
            cpu_total += value
            cpus.add(labels.get("cpu", ""))
            if labels.get("mode") == "idle":
                cpu_idle += value
            elif labels.get("mode") == "iowait":
                cpu_iowait += value
        elif name == "node_memory_MemTotal_bytes":
            out["mem_total"] = value
        elif name == "node_memory_MemAvailable_bytes":
            out["mem_avail"] = value
        elif name in ("node_filesystem_size_bytes", "node_filesystem_avail_bytes") and labels.get("mountpoint") == "/":
            out["disk_total" if name.endswith("size_bytes") else "disk_avail"] = value
        elif name == "node_load1":
            out["load1"] = value
        elif name == "node_load5":
            out["load5"] = value
        elif name == "node_systemd_unit_state" and labels.get("state") == "active" and value == 1:
            unit = labels.get("name", "")
            if unit == "dagger-engine.service":
                out["engine_active"] = 1
            elif unit.startswith("woodpecker-agent"):
                agents += 1
        elif name == "ci_mirror_last_success_timestamp_seconds":
            mirror_ts.append(value)
        elif name in ("dagger_engine_cache_bytes", "dagger_cache_used_bytes"):
            out["cache_bytes"] = value
        # The engine's own textfile metrics (dagger-engine.prom, written by the
        # dagger-engine-metrics timer), where the host exports them.
        elif name in ENGINE_TEXTFILE:
            key = ENGINE_TEXTFILE[name]
            if isinstance(key, dict):
                key = key.get(labels.get("scope", ""))
            if key:
                out[key] = value
        elif name == "node_boot_time_seconds":
            out["boot"] = value
    if cpus:
        out.update(cpu_total=cpu_total, cpu_idle=cpu_idle, cpu_iowait=cpu_iowait, ncpu=len(cpus))
    out.setdefault("engine_active", 0)
    out["agents_active"] = agents
    if mirror_ts:
        out["mirror_oldest"] = min(mirror_ts)
    return out


def gha_row(repo: str, kind: str, r: dict[str, Any]) -> dict[str, Any]:
    return {
        "repo": repo,
        "run_id": int(r["id"]),
        "attempt": as_int(r.get("run_attempt")) or 1,
        "workflow": str(r.get("path") or r.get("name") or "").rsplit("/", 1)[-1].split("@", 1)[0],
        "kind": kind,
        "event": r.get("event"),
        "status": r.get("status"),
        "conclusion": r.get("conclusion"),
        "created_at": parse_time(r.get("created_at")),
        "run_started_at": parse_time(r.get("run_started_at")),
        "updated_at": parse_time(r.get("updated_at")),
        "head_sha": r.get("head_sha"),
        "branch": r.get("head_branch"),
    }


def gha_order(repos: set[str], seen: set[str], cursor: str | None) -> list[str]:
    """The repos one GitHub Actions tick visits: never-synced repos first (their
    30-day backfill), then the rest in name order after ``cursor`` (the last repo
    a previous tick reached before its budget ran out). A full pass rarely fits in
    one tick; restarting from the top every tick starved the tail of the list."""
    new = sorted(r for r in repos if r not in seen)
    rest = sorted(r for r in repos if r in seen and (cursor is None or r > cursor))
    return new + rest


def trace_counts(trace: dict[str, Any]) -> dict[str, int]:
    """Tempo OTLP-JSON trace → span / Dagger op / cached-op counts."""
    spans = ops = cached = 0
    for b in trace.get("batches") or trace.get("resourceSpans") or []:
        for ss in b.get("scopeSpans") or b.get("instrumentationLibrarySpans") or []:
            for sp in ss.get("spans") or []:
                spans += 1
                keys = {}
                for kv in sp.get("attributes") or []:
                    k = kv.get("key")
                    if k in ("dagger.io/dag.digest", "dagger.io/dag.cached"):
                        keys[k] = kv.get("value") or {}
                if "dagger.io/dag.digest" in keys:
                    ops += 1
                    v = keys.get("dagger.io/dag.cached") or {}
                    if v.get("boolValue") is True or str(v.get("stringValue", "")).lower() == "true":
                        cached += 1
    return {"spans": spans, "ops": ops, "cached": cached}


def _hit_attrs(t: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for ss in t.get("spanSets") or ([t["spanSet"]] if t.get("spanSet") else []):
        for sp in ss.get("spans") or []:
            for kv in sp.get("attributes") or []:
                if kv.get("key") and kv["key"] not in out:
                    val = kv.get("value") or {}
                    out[kv["key"]] = next(iter(val.values()), None) if val else None
    return out


# --------------------------------------------------------------------------- collector


class Collector:
    def __init__(
        self,
        settings: Settings,
        store: AnalyticsStore,
        http: httpx.Client,
        gh: GitHubApp | None,
        now: datetime,
        deadline: _Deadline,
    ):
        self.s = settings
        self.store = store
        self.h = _Http(http)
        self.gh = gh
        self.now = now
        self.dl = deadline
        self.res = CollectResult(ran=True, at=now)
        self.wp_token = settings.woodpecker_token.get_secret_value()

    def count(self, key: str, n: int = 1) -> None:
        self.res.counts[key] = self.res.counts.get(key, 0) + n

    def err(self, msg: str) -> None:
        self.res.errors.append(msg)
        log.warning("analytics_error", error=msg)

    # ----------------------------------------------------------------- samples

    def sample(self) -> None:
        data: dict[str, Any] = {}
        if self.s.engine_node_exporter_url:
            try:
                r = self.h.get(f"{self.s.engine_node_exporter_url}/metrics", timeout=6)
                data["node"] = node_sample(r.text)
            except RuntimeError as e:
                self.err(f"node-exporter: {e}")
        # Every engine VM (ENGINE_HOSTS): data["engines"][<key, e.g. vm154>] = node sample + label.
        # data["node"] stays the single-engine sample the existing series read.
        engines: dict[str, Any] = {}
        for spec in parse_engine_hosts(self.s.engine_hosts) if self.s.engine_hosts else []:
            try:
                r = self.h.get(spec.url, timeout=6)
                engines[spec.key] = {"label": spec.label, "host": spec.host, **node_sample(r.text)}
            except RuntimeError as e:
                self.err(f"node-exporter {spec.label}: {e}")
        if engines:
            data["engines"] = engines
            if "node" not in data:
                first = next(iter(engines.values()))
                data["node"] = {k: v for k, v in first.items() if k not in ("label", "host")}
        if self.s.woodpecker_url and self.wp_token:
            try:
                q = self.h.json(f"{self.s.woodpecker_url}/api/queue/info", token=self.wp_token, timeout=6)
                st = (q or {}).get("stats") or {}
                data["wp"] = {
                    "pending": as_int(st.get("pending_count")) or len(q.get("pending") or []),
                    "running": as_int(st.get("running_count")) or len(q.get("running") or []),
                    "waiting": as_int(st.get("waiting_on_deps_count")) or len(q.get("waiting_on_deps") or []),
                    "workers": as_int(st.get("worker_count")) or 0,
                    "paused": bool(q.get("paused")),
                }
            except RuntimeError as e:
                self.err(f"woodpecker queue: {e}")
        if data:
            self.store.add_sample(self.now.replace(second=0, microsecond=0), data)
            self.count("samples")

    # ----------------------------------------------------------------- pipelines

    def wp(self, path: str, params: dict | None = None, timeout: float = 10) -> Any:
        return self.h.json(f"{self.s.woodpecker_url}/api{path}", token=self.wp_token, params=params, timeout=timeout)

    def pipelines(self) -> None:
        if not (self.s.woodpecker_url and self.wp_token):
            return
        try:
            repos = [r for r in self.wp("/user/repos") or [] if isinstance(r, dict) and r.get("active", True)]
        except RuntimeError as e:
            self.err(f"woodpecker repos: {e}")
            return
        known_repos = self.store.repos()
        todo: list[tuple[datetime, int, str, int]] = []
        meta_todo: list[tuple[datetime, int, str, int]] = []
        cutoff = self.now - timedelta(days=BACKFILL_DAYS)
        for r in repos:
            rid = as_int(r.get("id"))
            if not rid:
                continue
            full = str(r.get("full_name") or "")
            self.store.see_repo(rid, full, self.now)
            backfilled = bool(known_repos.get(rid, {}).get("backfilled_at"))
            index = self.store.pipeline_index(rid)
            pages = 1 if backfilled else MAX_PAGES
            done_paging = True
            for page in range(1, pages + 1):
                if self.dl.left() < 15:
                    done_paging = False
                    break
                try:
                    items = self.wp(f"/repos/{rid}/pipelines", {"page": page, "perPage": 50}) or []
                except RuntimeError as e:
                    self.err(f"{full} pipelines: {e}")
                    done_paging = False
                    break
                oldest = None
                for p in items:
                    num = as_int(p.get("number"))
                    if not num:
                        continue
                    created = parse_time(p.get("created")) or self.now
                    oldest = created if oldest is None or created < oldest else oldest
                    if created < cutoff:
                        continue
                    have = index.get(num)
                    if have and (have["complete"] or have["attempts"] >= MAX_DETAIL_ATTEMPTS):
                        if (have.get("meta_v") or 0) < META_V:
                            meta_todo.append((created, rid, full, num))
                        continue
                    todo.append((created, rid, full, num))
                if len(items) < 50 or (oldest and oldest < cutoff):
                    break
            if not backfilled and done_paging:
                self.store.mark_backfilled(rid, self.now)
        # Newest first: live dashboards care about the last hour, the backfill can trail.
        todo.sort(key=lambda t: t[0], reverse=True)
        todo = todo[:MAX_DETAILS_PER_TICK]
        # Detail + log reads run 4 at a time (Woodpecker serves them from its file
        # store); every database write stays on this thread.
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.fetch_pipeline, rid, full, num) for _c, rid, full, num in todo]
            for fut, (_c, rid, full, num) in zip(futures, todo, strict=True):
                try:
                    row, errors, logs = fut.result(timeout=max(1.0, self.dl.left()))
                except TimeoutError:
                    break
                for e in errors:
                    self.err(e)
                self.count("logs", logs)
                if row is None:
                    self.store.bump_attempt(rid, num)
                    continue
                self.store.upsert_pipeline(row)
                if not row["complete"] and row["status"] in TERMINAL:
                    self.store.bump_attempt(rid, num)
                self.count("pipelines")
        # Rows stored before the identity columns existed: one detail read each, no logs.
        meta_todo.sort(key=lambda t: t[0], reverse=True)
        meta_todo = meta_todo[: max(0, MAX_DETAILS_PER_TICK - len(todo))]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self._detail, rid, num) for _c, rid, _f, num in meta_todo]
            for fut, (_c, rid, full, num) in zip(futures, meta_todo, strict=True):
                if self.dl.left() < 5:
                    break
                try:
                    p = fut.result(timeout=max(1.0, self.dl.left()))
                except (TimeoutError, RuntimeError) as e:
                    self.err(f"{full}#{num} meta: {e}")
                    continue
                if p:
                    self.store.update_meta(rid, num, pipeline_meta(p))
                    self.count("meta")

    def _detail(self, rid: int, num: int) -> dict | None:
        if self.dl.left() < 8:
            return None
        p = self.wp(f"/repos/{rid}/pipelines/{num}")
        return p if isinstance(p, dict) else None

    def fetch_pipeline(self, rid: int, full: str, num: int) -> tuple[dict | None, list[str], int]:
        """Read one pipeline (+ step logs once finished). HTTP only; no database."""
        errors: list[str] = []
        if self.dl.left() < 10:
            return None, [], 0
        try:
            p = self.wp(f"/repos/{rid}/pipelines/{num}")
        except RuntimeError as e:
            return None, [f"{full}#{num}: {e}"], 0
        row = pipeline_row(rid, full, p or {})
        n_logs = 0
        if row["status"] in TERMINAL:
            ci_states: list[str | None] = []
            outcomes: list[str] = []
            ok = True
            for w in row["workflows"]:
                deploy_wf = is_deploy_workflow(w["n"])
                for s in w["steps"]:
                    if s["n"] == "clone" or s["t"] == "clone" or not s["id"] or s["s"] in ("skipped", "pending"):
                        continue
                    if classify.is_deploy_step(s["n"]):
                        kind = "deploy"
                    elif not deploy_wf:
                        kind = "ci"
                    else:
                        continue
                    try:
                        lines = log_lines(self.wp(f"/repos/{rid}/logs/{num}/{s['id']}", timeout=15))
                    except RuntimeError as e:
                        if "HTTP 404" in str(e):
                            lines = []
                        else:
                            errors.append(f"{full}#{num} logs: {e}")
                            ok = False
                            continue
                    n_logs += 1
                    if kind == "ci":
                        ci_states.append(classify.step_cache_state(lines))
                    else:
                        outcomes.append(classify.deploy_outcome(lines, s["s"]))
            row["ci_state"] = classify.ci_cache_state(ci_states)
            for o in (classify.DEPLOYED, classify.FAILED, classify.SKIPPED, classify.OFF, classify.UNKNOWN):
                if o in outcomes:
                    row["deploy_outcome"] = o
                    break
            row["complete"] = ok
        return row, errors, n_logs

    # ----------------------------------------------------------------- traces

    def traces(self) -> None:
        if not self.s.tempo_url:
            return
        st = self.store.state()
        wide_at = st.get("traces_wide_at")
        wide = not wide_at or self.now - wide_at >= TRACE_WIDE_EVERY
        window = TRACE_WINDOW_WIDE if wide else TRACE_WINDOW_RECENT
        q = (
            '{ resource.service.name = "dagger-woodpecker" }'
            " | select(resource.repo, resource.woodpecker.pipeline, resource.woodpecker.workflow)"
        )
        try:
            body = self.h.json(
                f"{self.s.tempo_url}/api/search",
                params={
                    "q": q,
                    "start": int((self.now - window).timestamp()),
                    "end": int(self.now.timestamp()),
                    "limit": 1000,
                    "spss": 1,
                },
                timeout=30,
            )
        except RuntimeError as e:
            self.err(f"tempo search: {e}")
            return
        if wide:
            self.store.mark("traces_wide_at", self.now)
        hits = body.get("traces") or []
        known = self.store.trace_ids(self.now - TRACE_WINDOW_WIDE - timedelta(days=1))
        snapped = self.store.snap_ids(self.now - TRACE_WINDOW_WIDE - timedelta(days=1))
        todo = []
        for t in hits:
            tid = t.get("traceID")
            if not tid:
                continue
            have = known.get(tid)
            fresh = t.get("startTimeUnixNano") and parse_time(int(t["startTimeUnixNano"])) > self.now - SNAP_FRESH
            if have and (have["attempts"] >= MAX_TRACE_ATTEMPTS or (have["ok"] and (tid in snapped or not fresh))):
                continue
            a = _hit_attrs(t)
            pipe = str(a.get("woodpecker.pipeline") or "")
            if not pipe.isdigit():
                continue  # local/experimental runs never match a pipeline
            start = parse_time(int(t.get("startTimeUnixNano") or 0)) if t.get("startTimeUnixNano") else None
            dur = float(t.get("durationMs") or 0)
            if start is None or start + timedelta(milliseconds=dur) > self.now - TRACE_SETTLE:
                continue
            if str(t.get("rootServiceName") or "").startswith("<root span not yet"):
                if start > self.now - timedelta(minutes=30):
                    continue  # the root may still arrive
            todo.append((start, tid, a, t, dur))
        todo.sort(key=lambda x: x[0], reverse=True)
        budget = self.s.analytics_trace_budget
        for start, tid, a, t, dur in todo[:budget]:
            if self.dl.left() < 8:
                break
            row = {
                "trace_id": tid,
                "repo": a.get("repo"),
                "pipeline": str(a.get("woodpecker.pipeline") or ""),
                "workflow": a.get("woodpecker.workflow"),
                "root": str(t.get("rootTraceName") or "")[:200],
                "started": start,
                "duration_ms": dur,
                "fetched_at": self.now,
                "ok": False,
            }
            try:
                tr = self.h.json(f"{self.s.tempo_url}/api/traces/{tid}", timeout=20)
                row.update(trace_counts(tr or {}), ok=True)
                self.count("traces")
                self._snap(tid, tr or {}, row)
            except RuntimeError as e:
                self.err(f"tempo trace {tid[:8]}: {e}")
            self.store.upsert_trace(row)
            time.sleep(0.3)  # one at a time, spaced: a small Tempo is memory-tight

    def _snap(self, tid: str, raw: dict[str, Any], row: dict[str, Any]) -> None:
        """Keep the normalised trace: Tempo can forget traces long before its retention."""
        try:
            tr = normalize_trace(raw, tid)
            if tr is None or not tr.spans:
                return
            self.store.put_snap(
                {
                    "trace_id": tid,
                    "repo": row.get("repo"),
                    "pipeline": row.get("pipeline"),
                    "root": row.get("root"),
                    "service": tr.services[0] if tr.services else None,
                    "started": tr.start,
                    "duration_ms": tr.duration_ms,
                    "span_count": len(tr.spans),
                    "data": gzip.compress(tr.model_dump_json().encode(), compresslevel=6),
                }
            )
            self.count("snaps")
        except Exception as e:  # noqa: BLE001, a snapshot is a convenience, never a failed tick
            self.err(f"snapshot {tid[:8]}: {e}")

    # ----------------------------------------------------------------- GitHub Actions

    def gha(self) -> None:
        if self.gh is None:
            return
        st = self.store.state()
        last = st.get("gha_synced_at")
        cursor = st.get("gha_cursor")
        if last and self.now - last < GHA_EVERY and not cursor:
            return
        overrides = classify.parse_gha_overrides(self.s.analytics_gha_workflows)
        deploy_files: dict[str, set[str]] = {}
        for rc in rules.parse_watch_repos(self.s.watch_repos, []):
            deploy_files[rc.repo.lower()] = {w.lower() for w in rc.deploy_workflows}
        seen = self.store.gha_repos()
        seen_wf = self.store.gha_workflow_keys()
        repos = gha_order({r["full_name"] for r in self.store.repos().values()}, seen, cursor)
        complete = True
        reached: str | None = None
        for repo in repos:
            if self.dl.left() < 10:
                complete = False
                break
            if repo in seen:
                reached = repo
            ov = dict(overrides.get(repo.lower(), {}))
            for f in deploy_files.get(repo.lower(), set()):
                ov.setdefault(f, "deploy")
            try:
                wfs = self.gh._req("GET", f"/repos/{repo}/actions/workflows", params={"per_page": 100}) or {}
            except GitHubError as e:
                self.err(f"gha {repo}: {e}")
                continue
            rows: list[dict] = []
            for wf in wfs.get("workflows") or []:
                kind = classify.gha_kind(str(wf.get("path") or ""), ov)
                if kind not in ("ci", "deploy"):
                    continue
                # Backfill per workflow: one newly classified (an ANALYTICS_GHA_WORKFLOWS
                # override) on an already-synced repo still gets its 30 days.
                fname = str(wf.get("path") or "").rsplit("/", 1)[-1].split("@", 1)[0]
                first = (repo.lower(), fname.lower()) not in seen_wf
                since = (self.now - timedelta(days=BACKFILL_DAYS if first else GHA_RECENT_DAYS)).date().isoformat()
                for page in range(1, (GHA_MAX_PAGES if first else 2) + 1):
                    try:
                        d = self.gh._req(
                            "GET",
                            f"/repos/{repo}/actions/workflows/{wf['id']}/runs",
                            params={"per_page": 100, "page": page, "created": f">={since}"},
                        )
                    except GitHubError as e:
                        self.err(f"gha {repo} {wf.get('path')}: {e}")
                        break
                    runs = (d or {}).get("workflow_runs") or []
                    rows.extend(gha_row(repo, kind, r) for r in runs if r.get("id"))
                    if len(runs) < 100:
                        break
            self.store.upsert_gha_runs(rows)
            self.count("gha_runs", len(rows))
        if complete:
            # a pass is complete once it reaches the end of the list, across ticks
            self.store.mark("gha_synced_at", self.now)
            self.store.set_gha_cursor(None)
        elif reached:
            self.store.set_gha_cursor(reached)


def run_collect(
    settings: Settings,
    *,
    store: AnalyticsStore | None = None,
    http: httpx.Client | None = None,
    gh: GitHubApp | None = None,
    now: datetime | None = None,
    budget_s: float = 45.0,
) -> CollectResult:
    dsn = settings.database_url.get_secret_value()
    if store is None:
        if not dsn:
            return CollectResult(ran=False, errors=["DATABASE_URL not set"])
        store = AnalyticsStore(dsn)
    store.migrate()
    if not store.acquire_lease():
        return CollectResult(ran=False, errors=["another collector holds the lease"])
    own_http = http is None
    http = http or httpx.Client(follow_redirects=False)
    own_gh = gh is None
    if gh is None:
        from app.watcher.tick import github_app

        gh = github_app(settings)
    now = now or datetime.now(UTC)
    c = Collector(settings, store, http, gh, now, _Deadline(budget_s))
    try:
        for part in (c.sample, c.pipelines, c.traces, c.gha):
            try:
                part()
            except Exception as e:  # noqa: BLE001, one failing source must not stop the others
                c.err(f"{part.__name__}: {type(e).__name__}: {e}")
        if now.minute % 30 == 0:
            store.prune(settings.analytics_retention_days)
    finally:
        store.release_lease()
        if own_http:
            http.close()
        if own_gh and gh is not None:
            gh.close()
    log.info("analytics_collect", counts=c.res.counts, errors=len(c.res.errors))
    return c.res

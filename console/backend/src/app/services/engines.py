"""Dagger engine hosts, live: host load (node_exporter), Woodpecker slots per host, today's usage.

Each engine host runs one Dagger engine plus the Woodpecker agents that drive it, and a
node_exporter on :9100. We read those /metrics pages directly, no Prometheus credentials,
nothing secret, and pair them with Woodpecker's queue and agent list to say how busy each
engine is.

Engine list (first one set wins):

1. ``ENGINE_HOSTS``, ``[label=]host[:port][;agents=prefix][;health=0]``, comma-separated. ``host``
   may be a bare IP, ``host:port`` or a full ``http://host:9100/metrics`` URL; a bare-number label is
   a VM id. Agents belong to an engine when their Woodpecker name starts with ``agents=``, else when
   it carries the engine's VM id (``dagger-ci-201-1`` → ``VM 201``), else, with a single engine:
   every agent without a VM id in its name does. ``health=0``: shown here and sampled, but never
   counted by Roadrunner's health probe (app.watcher.lanes.probe), an engine that is not always
   available (a shared host that yields to other work) must not keep the deploy lanes from
   failing over.
2. ``ENGINE_NODE_EXPORTER_URL``, the analytics collector's single engine.
3. Neither set: no engines (origin ``unconfigured``).

Agents that name a VM id no listed engine has (``dagger-ci-202-1``) add that engine on their own:
its node_exporter is read when its address is known (KNOWN), else the card shows slots only.

CPU is a rate: the first read of a host takes two scrapes a second apart; later reads
diff against the previous scrape (every open browser polls, so it stays fresh).
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.schemas import EngineAgentOut, EngineHostOut, EngineQueueOut, EnginesOut, EngineTodayOut
from app.upstreams.base import UpstreamError
from app.upstreams.hub import Hub
from app.util import as_int, parse_prometheus, parse_time

# Known engine hosts by address (empty by default; a deploy may fill them): a label when
# ENGINE_HOSTS gives none, and where to read an engine discovered from its agents' names.
KNOWN: dict[str, str] = {}
KNOWN_BY_VMID: dict[str, str] = {}
# Demo mode: two engines, each owning the agents whose names start with its prefix (demo.py).
DEMO_ENGINE_HOSTS = "Engine 1=demo-engine-1:9100;agents=engine-1-,Engine 2=demo-engine-2:9100;agents=engine-2-"
# Mounts that hold the engine's cache when it has its own disk.
CACHE_MOUNTS = ("/srv/dagger", "/srv/dagger/state", "/var/lib/dagger")
AGENT_ONLINE_S = 90
HOST_TTL_S = 4.0

# url -> (monotonic, cpu_total, cpu_idle, cpu_iowait)
_PREV: dict[str, tuple[float, float, float, float]] = {}
_HOST_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}


@dataclass(frozen=True)
class EngineSpec:
    key: str
    label: str
    url: str
    host: str
    agents_prefix: str | None = None
    vmid: str | None = None
    health: bool = True


def _url(target: str) -> str:
    t = target.strip()
    if "://" not in t:
        t = f"http://{t}"
    scheme, rest = t.split("://", 1)
    hostport, _, path = rest.partition("/")
    if ":" not in hostport:
        hostport += ":9100"
    return f"{scheme}://{hostport}/{path or 'metrics'}"


def _host(url: str) -> str:
    return httpx.URL(url).host or url


def _vmid(*texts: str | None) -> str | None:
    for t in texts:
        m = re.search(r"(?<!\d)(\d{3,4})(?!\d)", t or "")
        if m:
            return m.group(1)
    return None


def parse_engine_hosts(raw: str | list[str] | None) -> list[EngineSpec]:
    """ENGINE_HOSTS → specs. Tolerates a list, blank entries and duplicate hosts."""
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    out: list[EngineSpec] = []
    seen: set[str] = set()
    for item in items:
        entry = str(item).strip()
        if not entry:
            continue
        head, *opts = [p.strip() for p in entry.split(";")]
        label = None
        if "=" in head and not re.search(r"[/:]", head.split("=", 1)[0]):
            label, head = (x.strip() for x in head.split("=", 1))
        options = dict(o.split("=", 1) for o in opts if "=" in o)
        url = _url(head)
        if url in seen:
            continue
        seen.add(url)
        host = _host(url)
        if label and label.isdigit():
            label = f"VM {label}"
        # A VM id comes from a given or known label, never from the address itself (198.51.100.5).
        vmid = _vmid(label, KNOWN.get(host))
        label = label or KNOWN.get(host) or host
        key = f"vm{vmid}" if vmid else re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")
        health = options.get("health", "1").strip().lower() not in ("0", "false", "no", "off")
        out.append(EngineSpec(key, label, url, host, options.get("agents") or None, vmid, health))
    return out


def engine_specs(settings: Any) -> tuple[list[EngineSpec], str]:
    """The engines to show and where the list came from."""
    if settings.demo_mode:
        return parse_engine_hosts(DEMO_ENGINE_HOSTS), "demo"
    raw = getattr(settings, "engine_hosts", None)
    specs = parse_engine_hosts(raw) if raw else []
    if specs:
        return specs, "ENGINE_HOSTS"
    if settings.engine_node_exporter_url:
        return parse_engine_hosts(settings.engine_node_exporter_url), "ENGINE_NODE_EXPORTER_URL"
    return [], "unconfigured"


# ----------------------------------------------------------------- node_exporter


def host_sample(text: str) -> dict[str, Any]:
    """node_exporter text → the engine host fields we show (counters kept raw)."""
    out: dict[str, Any] = {"agents_units": 0, "engine_active": False}
    cpu_total = cpu_idle = cpu_iowait = 0.0
    cpus: set[str] = set()
    fs: dict[str, dict[str, float]] = {}
    for name, labels, value in parse_prometheus(text):
        if name == "node_cpu_seconds_total":
            cpu_total += value
            cpus.add(labels.get("cpu", ""))
            mode = labels.get("mode")
            if mode == "idle":
                cpu_idle += value
            elif mode == "iowait":
                cpu_iowait += value
        elif name == "node_memory_MemTotal_bytes":
            out["mem_total"] = value
        elif name == "node_memory_MemAvailable_bytes":
            out["mem_avail"] = value
        elif name in ("node_filesystem_size_bytes", "node_filesystem_avail_bytes"):
            mp = labels.get("mountpoint", "")
            fs.setdefault(mp, {})["size" if name.endswith("size_bytes") else "avail"] = value
        elif name == "node_load1":
            out["load1"] = value
        elif name == "node_boot_time_seconds":
            out["boot"] = value
        elif name == "node_time_seconds":
            out["time"] = value
        elif name == "node_uname_info":
            out["nodename"] = labels.get("nodename")
        elif name == "node_systemd_unit_state" and labels.get("state") == "active" and value == 1:
            unit = labels.get("name", "")
            if unit == "dagger-engine.service":
                out["engine_active"] = True
            elif unit.startswith("woodpecker-agent"):
                out["agents_units"] += 1
        elif name in ("dagger_engine_cache_bytes", "dagger_cache_used_bytes"):
            out["cache_bytes"] = value
        # The engine's own textfile metrics (dagger-engine.prom), where the VM has them.
        elif name == "dagger_engine_up":
            out["engine_up"] = value == 1
        elif name == "dagger_engine_sessions":
            out["sessions"] = int(value)
        elif name == "dagger_engine_execs":
            out["execs"] = int(value)
        elif name == "dagger_engine_start_time_seconds":
            out["engine_start"] = value
        elif name == "dagger_engine_dagql_cache_entries":
            out["cache_entries"] = int(value)
        # Kernel OOM kills on the VM over a window, from its kernel log (dagger-engine-metrics):
        # unlike the cgroup counters below they survive an engine restart.
        elif name == "dagger_ci_vm_oom_kills" and labels.get("window") in ("24h", "7d"):
            key = "vm_oom_kills_" + labels["window"]
            out[key] = out.get(key, 0) + int(value)
        elif name == "dagger_ci_vm_last_oom_kill_timestamp_seconds":
            out["last_oom_kill"] = value or None
        elif labels.get("scope") == "container" and name in (
            "dagger_engine_memory_bytes",
            "dagger_engine_memory_max_bytes",
            "dagger_engine_oom_kills_total",
        ):
            key = {"dagger_engine_memory_bytes": "engine_mem", "dagger_engine_memory_max_bytes": "engine_mem_max"}
            out[key.get(name, "oom_kills")] = value
    if "engine_up" in out:
        out["engine_active"] = out["engine_up"]
    if cpus:
        out.update(cpu_total=cpu_total, cpu_idle=cpu_idle, cpu_iowait=cpu_iowait, ncpu=len(cpus))
    root = fs.get("/") or {}
    if "size" in root and "avail" in root:
        out["disk_total"] = root["size"]
        out["disk_used"] = root["size"] - root["avail"]
    for mp in CACHE_MOUNTS:
        m = fs.get(mp)
        if m and "size" in m and "avail" in m:
            out["cache_disk_total"] = m["size"]
            out["cache_disk_used"] = m["size"] - m["avail"]
            break
    return out


async def _scrape(hub: Hub, url: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        r = await hub.client.get(url, timeout=min(hub.settings.upstream_timeout_s, 5.0))
    except httpx.HTTPError as e:
        return None, f"node_exporter unreachable ({type(e).__name__})"
    if r.status_code != 200:
        return None, f"node_exporter answered HTTP {r.status_code}"
    return host_sample(r.text), None


def cpu_between(prev: tuple[float, float, float, float], cur: dict[str, Any]) -> tuple[float, float] | None:
    """(cpu %, iowait %) between a previous scrape and this one."""
    _, total0, idle0, io0 = prev
    dt = cur["cpu_total"] - total0
    if dt <= 0:
        return None
    busy = 100.0 * (1 - (cur["cpu_idle"] - idle0) / dt)
    io = 100.0 * (cur["cpu_iowait"] - io0) / dt
    return round(min(max(busy, 0.0), 100.0), 1), round(min(max(io, 0.0), 100.0), 1)


async def _read_host(hub: Hub, url: str) -> tuple[dict[str, Any] | None, str | None]:
    now = time.monotonic()
    hit = _HOST_CACHE.get(url)
    if hit and now - hit[0] < HOST_TTL_S and hit[1] is not None:
        return hit[1], None
    sample, problem = await _scrape(hub, url)
    if sample is None:
        _HOST_CACHE.pop(url, None)
        return None, problem
    prev = _PREV.get(url)
    if "cpu_total" in sample and (prev is None or not 1.0 <= now - prev[0] <= 600):
        # No usable previous scrape: take a second one a second later.
        _PREV[url] = (now, sample["cpu_total"], sample["cpu_idle"], sample["cpu_iowait"])
        await asyncio.sleep(1.0)
        again, _ = await _scrape(hub, url)
        if again is not None and "cpu_total" in again:
            prev, sample, now = _PREV[url], again, time.monotonic()
    if "cpu_total" in sample:
        rates = cpu_between(prev, sample) if prev else None
        if rates:
            sample["cpu_pct"], sample["iowait_pct"] = rates
        _PREV[url] = (now, sample["cpu_total"], sample["cpu_idle"], sample["cpu_iowait"])
    _HOST_CACHE[url] = (now, sample)
    return sample, None


# ----------------------------------------------------------------- woodpecker


def agent_engine(name: str, specs: list[EngineSpec]) -> str | None:
    """Which engine a Woodpecker agent drives, by name."""
    for s in specs:
        if s.agents_prefix and name.startswith(s.agents_prefix):
            return s.key
    for s in specs:
        if not s.agents_prefix and s.vmid and re.search(rf"(?<!\d){s.vmid}(?!\d)", name):
            return s.key
    if len(specs) == 1 and not specs[0].agents_prefix and not _vmid(name):
        return specs[0].key
    return None


# A workflow Woodpecker still marks running is counted up to now only while its pipeline is
# active, and at most this long: Woodpecker leaves workflows "running" forever when an agent
# dies mid-run (the pipeline itself ends killed), and those ghosts used to add hours per day.
OPEN_WORKFLOW_MAX_S = 2 * 3600
ACTIVE_PIPELINE = ("running", "pending", "blocked")


def _span_today(start: float, end: float, since_s: float) -> tuple[float, float] | None:
    if end <= since_s or end <= start:
        return None
    return max(start, since_s), end


def _wall_s(spans: list[tuple[float, float]]) -> float:
    return max(b for _a, b in spans) - min(a for a, _b in spans) if spans else 0.0


def workflow_end(w: dict[str, Any], r: dict[str, Any], now_s: float) -> tuple[float | None, bool]:
    """(end, hung) of one workflow. Open workflows of an ended pipeline end with the pipeline."""
    start, fin = float(w["a"]), w.get("f")
    if fin:
        return float(fin), False
    if w.get("s") != "running":
        return None, False
    if r.get("status") in ACTIVE_PIPELINE:
        if now_s - start > OPEN_WORKFLOW_MAX_S:
            return start + OPEN_WORKFLOW_MAX_S, True
        return now_s, False
    ended = r.get("finished")
    ended_s = ended.timestamp() if isinstance(ended, datetime) else (float(ended) if ended else None)
    if ended_s and ended_s > start:
        return min(ended_s, start + OPEN_WORKFLOW_MAX_S), False
    return None, False


def today_usage(
    rows: list[dict[str, Any]], since: datetime, now: datetime, agent_to_engine: dict[int, str]
) -> tuple[EngineTodayOut, dict[str, EngineTodayOut]]:
    """Pipelines since `since`, their wall time, and busy slot time (summed workflows) per engine.

    Wall time is each pipeline's first workflow start to its last workflow end (per engine: on that
    engine), summed over pipelines; slot time sums every workflow, so two parallel workflows count
    twice there. Both are clipped to `since`.
    """
    total = EngineTodayOut()
    per: dict[str, EngineTodayOut] = {}
    since_s, now_s = since.timestamp(), now.timestamp()
    for r in rows:
        created = r.get("created")
        if created is not None and created >= since:
            total.pipelines += 1
            if r.get("status") in ("failure", "error", "killed"):
                total.failed += 1
        spans: list[tuple[float, float]] = []
        by_engine: dict[str, list[tuple[float, float]]] = {}
        started_today: set[str] = set()
        for w in r.get("workflows") or []:
            if not w.get("a"):
                continue
            end, hung = workflow_end(w, r, now_s)
            if hung:
                total.hung += 1
            if end is None:
                continue
            span = _span_today(float(w["a"]), end, since_s)
            if span is None:
                continue
            secs = span[1] - span[0]
            spans.append(span)
            total.minutes += secs / 60
            key = agent_to_engine.get(as_int(w.get("ag")) or -1)
            if key:
                e = per.setdefault(key, EngineTodayOut())
                e.minutes += secs / 60
                if hung:
                    e.hung += 1
                by_engine.setdefault(key, []).append(span)
                if float(w["a"]) >= since_s:
                    started_today.add(key)
        total.wall_minutes += _wall_s(spans) / 60
        for key, sp in by_engine.items():
            e = per[key]
            e.wall_minutes += _wall_s(sp) / 60
            if key in started_today:
                e.pipelines += 1
    for e in (total, *per.values()):
        e.minutes = round(e.minutes, 1)
        e.wall_minutes = round(e.wall_minutes, 1)
    return total, per


# ----------------------------------------------------------------- the view


async def engines_view(hub: Hub, rows: list[dict[str, Any]] | None, since: datetime | None) -> EnginesOut:
    now = datetime.now(UTC)
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    since = since or now.replace(hour=0, minute=0, second=0, microsecond=0)
    if since > now or now - since > timedelta(days=2):
        since = now - timedelta(days=1)
    specs, origin = engine_specs(hub.settings)
    problems: list[str] = []

    async def wp(path: str, ttl: float | None = None) -> Any:
        try:
            return await hub.woodpecker.get_json(path, ttl=ttl)
        except UpstreamError as e:
            return e

    hosts, queue_raw, agents_raw = await asyncio.gather(
        asyncio.gather(*(_read_host(hub, s.url) for s in specs)),
        wp("/api/queue/info"),
        wp("/api/agents", ttl=15),
    )
    hosts = list(hosts)
    metrics = {s.key: True for s in specs}

    # Engines named only by their agents (a VM brought up before ENGINE_HOSTS lists it).
    listed = {s.vmid for s in specs if s.vmid}
    found: list[str] = []
    for a in agents_raw if isinstance(agents_raw, list) else []:
        name = str((a or {}).get("name") or "") if isinstance(a, dict) else ""
        vmid = _vmid(name)
        if vmid and vmid not in listed and vmid not in found and agent_engine(name, specs) is None:
            found.append(vmid)
    if found:
        extra = [
            parse_engine_hosts(f"VM {v}={KNOWN_BY_VMID[v]}")[0]
            if v in KNOWN_BY_VMID
            else EngineSpec(f"vm{v}", f"VM {v}", "", "", None, v)
            for v in sorted(found)
        ]
        reads = await asyncio.gather(*(_read_host(hub, x.url) for x in extra if x.url))
        it = iter(reads)
        for x in extra:
            specs.append(x)
            metrics[x.key] = bool(x.url)
            hosts.append(next(it) if x.url else (None, "Host metrics not configured: add it to ENGINE_HOSTS."))

    # Agents → engines; running workflows per agent.
    cutoff = now.timestamp() - AGENT_ONLINE_S
    agents_by_engine: dict[str, list[EngineAgentOut]] = {s.key: [] for s in specs}
    agent_to_engine: dict[int, str] = {}
    unassigned: list[EngineAgentOut] = []
    running_by_agent: dict[int, int] = {}
    queue = EngineQueueOut(available=isinstance(queue_raw, dict))
    if isinstance(queue_raw, dict):
        st = queue_raw.get("stats") or {}
        queue.pending = as_int(st.get("pending_count")) or len(queue_raw.get("pending") or [])
        queue.waiting_on_deps = as_int(st.get("waiting_on_deps_count")) or len(queue_raw.get("waiting_on_deps") or [])
        queue.running = as_int(st.get("running_count")) or len(queue_raw.get("running") or [])
        queue.idle_workers = as_int(st.get("worker_count")) or 0
        queue.paused = bool(queue_raw.get("paused"))
        for t in queue_raw.get("running") or []:
            aid = as_int((t or {}).get("agent_id"))
            if aid:
                running_by_agent[aid] = running_by_agent.get(aid, 0) + 1
    else:
        problems.append("Woodpecker queue unavailable: slots per engine unknown.")
    if isinstance(agents_raw, list):
        for a in agents_raw:
            if not isinstance(a, dict):
                continue
            aid = as_int(a.get("id")) or 0
            seen = a.get("last_contact")
            seen_dt = parse_time(seen) if not isinstance(seen, int | float) else datetime.fromtimestamp(seen, UTC)
            out = EngineAgentOut(
                id=aid,
                name=str(a.get("name") or f"agent {aid}"),
                capacity=max(as_int(a.get("capacity")) or 0, 0),
                running=running_by_agent.get(aid, 0),
                online=bool(seen_dt and seen_dt.timestamp() >= cutoff),
                paused=bool(a.get("no_schedule")),
                last_contact=seen_dt,
            )
            key = agent_engine(out.name, specs)
            if key:
                agents_by_engine[key].append(out)
                agent_to_engine[aid] = key
            else:
                unassigned.append(out)
    queue.capacity = sum(
        a.capacity for a in [*unassigned, *(x for v in agents_by_engine.values() for x in v)] if a.online
    )
    if not queue.capacity and queue.available:
        queue.capacity = queue.idle_workers + queue.running

    today, per = today_usage(rows or [], since, now, agent_to_engine) if rows is not None else (EngineTodayOut(), {})
    if rows is None:
        problems.append("History unavailable (no database): today's usage is not counted.")
    if today.hung:
        problems.append(
            f"{today.hung} workflow{'s' if today.hung != 1 else ''} marked running for over "
            f"{OPEN_WORKFLOW_MAX_S // 3600} h (counted {OPEN_WORKFLOW_MAX_S // 3600} h each): check Woodpecker."
        )

    engines: list[EngineHostOut] = []
    for s, (h, problem) in zip(specs, hosts, strict=True):
        ags = sorted(agents_by_engine[s.key], key=lambda a: a.name)
        e = EngineHostOut(
            key=s.key,
            label=s.label,
            host=s.host,
            metrics=metrics.get(s.key, True),
            reachable=h is not None,
            problem=problem,
            agents=ags,
            slots=sum(a.capacity for a in ags if a.online),
            running=sum(a.running for a in ags),
            today=per.get(s.key, EngineTodayOut()),
        )
        if h:
            boot, t = h.get("boot"), h.get("time")
            mem_total, mem_avail = h.get("mem_total"), h.get("mem_avail")
            e.nodename = h.get("nodename")
            e.engine_active = h.get("engine_active")
            e.agent_units = h.get("agents_units")
            e.cpu_pct = h.get("cpu_pct")
            e.iowait_pct = h.get("iowait_pct")
            e.ncpu = h.get("ncpu")
            e.load1 = h.get("load1")
            e.mem_total = mem_total
            e.mem_used = mem_total - mem_avail if mem_total is not None and mem_avail is not None else None
            e.disk_total = h.get("disk_total")
            e.disk_used = h.get("disk_used")
            e.cache_bytes = h.get("cache_bytes", h.get("cache_disk_used"))
            # The cache's own mount, else (an exported size on the root disk) the root disk.
            e.cache_total = h.get("cache_disk_total") or (h.get("disk_total") if "cache_bytes" in h else None)
            e.uptime_s = t - boot if t and boot else None
            start = h.get("engine_start")
            e.engine_uptime_s = t - start if t and start else None
            e.sessions = h.get("sessions")
            e.execs = h.get("execs")
            e.engine_mem = h.get("engine_mem")
            e.engine_mem_max = h.get("engine_mem_max")
            e.oom_kills = int(h["oom_kills"]) if h.get("oom_kills") is not None else None
            e.cache_entries = h.get("cache_entries")
            e.vm_oom_kills_24h = h.get("vm_oom_kills_24h")
            e.vm_oom_kills_7d = h.get("vm_oom_kills_7d")
            e.last_oom_kill = h.get("last_oom_kill")
        engines.append(e)

    return EnginesOut(
        generated_at=now,
        since=since,
        source=origin,
        engines=engines,
        unassigned_agents=sorted(unassigned, key=lambda a: a.name),
        queue=queue,
        today=today,
        problems=problems,
    )

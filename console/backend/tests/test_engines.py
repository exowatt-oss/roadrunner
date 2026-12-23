"""Dagger engine hosts on the Now page: config parsing, agent mapping, host metrics, today's usage."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from app.services import engines as E


def test_parse_engine_hosts_forms() -> None:
    specs = E.parse_engine_hosts(
        "VM 201=198.51.100.8, VM 202=198.51.100.9:9100;agents=dagger-ci-2-, http://198.51.100.5:9200/metrics,,198.51.100.8"
    )
    assert [(s.key, s.label, s.url, s.agents_prefix) for s in specs] == [
        ("vm201", "VM 201", "http://198.51.100.8:9100/metrics", None),
        ("vm202", "VM 202", "http://198.51.100.9:9100/metrics", "dagger-ci-2-"),
        ("198-51-100-5", "198.51.100.5", "http://198.51.100.5:9200/metrics", None),
    ]
    assert [s.label for s in E.parse_engine_hosts(["dagger-ci-202=198.51.100.10"])] == ["dagger-ci-202"]


def test_parse_engine_hosts_shared_host_health_off() -> None:
    specs = E.parse_engine_hosts(
        "VM 201=198.51.100.8,VM 202=198.51.100.9,Shared host=198.51.100.30:9101;agents=dagger-ci-shared-;health=0"
    )
    shared = specs[2]
    assert (shared.key, shared.label, shared.url, shared.agents_prefix, shared.vmid, shared.health) == (
        "198-51-100-30",
        "Shared host",
        "http://198.51.100.30:9101/metrics",
        "dagger-ci-shared-",
        None,
        False,
    )
    assert [s.health for s in specs] == [True, True, False]
    assert E.agent_engine("dagger-ci-shared-1", specs) == shared.key
    assert E.agent_engine("dagger-ci-201-2", specs) == "vm201"
    assert E.agent_engine("rr-macos-1", specs) is None  # the macOS agent is not a Dagger engine's
    assert E.parse_engine_hosts("198.51.100.5;health=no")[0].health is False
    assert E.parse_engine_hosts("198.51.100.5;health=1")[0].health is True


def test_engine_specs_precedence() -> None:
    base = {"demo_mode": False, "engine_node_exporter_url": "http://198.51.100.8:9100"}
    specs, origin = E.engine_specs(SimpleNamespace(**base, engine_hosts="VM 201=198.51.100.8,VM 202=198.51.100.9"))
    assert origin == "ENGINE_HOSTS" and [s.key for s in specs] == ["vm201", "vm202"]
    specs, origin = E.engine_specs(SimpleNamespace(**base))  # no ENGINE_HOSTS attribute at all
    assert origin == "ENGINE_NODE_EXPORTER_URL" and [s.label for s in specs] == ["198.51.100.8"]
    # Neither set: no engines, nothing scraped.
    specs, origin = E.engine_specs(SimpleNamespace(demo_mode=False, engine_node_exporter_url="", engine_hosts=""))
    assert (specs, origin) == ([], "unconfigured")
    specs, origin = E.engine_specs(SimpleNamespace(demo_mode=True))
    assert origin == "demo" and [s.label for s in specs] == ["Engine 1", "Engine 2"]
    assert E.agent_engine("engine-1-agent-1", specs) == specs[0].key
    assert E.agent_engine("engine-2-agent-1", specs) == specs[1].key


def test_agent_engine_mapping() -> None:
    two = E.parse_engine_hosts("VM 201=198.51.100.8,VM 202=198.51.100.9")
    assert E.agent_engine("dagger-ci-201-1", two) == "vm201"
    assert E.agent_engine("dagger-ci-202-2", two) == "vm202"
    assert E.agent_engine("other-agent", two) is None
    # A short number in a label is not a VM id: "dagger-ci-2" must not claim dagger-ci-201-2.
    named = E.parse_engine_hosts("dagger-ci-201=198.51.100.8,dagger-ci-2=198.51.100.9;agents=dagger-ci-2-")
    assert E.agent_engine("dagger-ci-201-2", named) == "vm201"
    assert E.agent_engine("dagger-ci-2-1", named) == named[1].key
    one = E.parse_engine_hosts("198.51.100.5")
    assert E.agent_engine("anything", one) == one[0].key
    # A single engine with a VM id takes agents without one, never another VM's agents.
    vm201 = E.parse_engine_hosts("201=198.51.100.8")
    assert E.agent_engine("woodpecker-agent-1", vm201) == "vm201"
    assert E.agent_engine("dagger-ci-202-1", vm201) is None
    assert [s.label for s in E.parse_engine_hosts("202=198.51.100.9")] == ["VM 202"]


NODE = """# HELP node_cpu_seconds_total x
node_cpu_seconds_total{cpu="0",mode="idle"} 100
node_cpu_seconds_total{cpu="0",mode="user"} 50
node_cpu_seconds_total{cpu="0",mode="iowait"} 10
node_cpu_seconds_total{cpu="1",mode="idle"} 100
node_cpu_seconds_total{cpu="1",mode="user"} 50
node_cpu_seconds_total{cpu="1",mode="iowait"} 10
node_memory_MemTotal_bytes 1000
node_memory_MemAvailable_bytes 250
node_filesystem_size_bytes{mountpoint="/"} 500
node_filesystem_avail_bytes{mountpoint="/"} 200
node_filesystem_size_bytes{mountpoint="/srv/dagger"} 300
node_filesystem_avail_bytes{mountpoint="/srv/dagger"} 100
node_load1 3.5
node_boot_time_seconds 1000
node_time_seconds 4600
node_uname_info{nodename="engine-1"} 1
node_systemd_unit_state{name="dagger-engine.service",state="active"} 1
node_systemd_unit_state{name="woodpecker-agent@1.service",state="active"} 1
node_systemd_unit_state{name="woodpecker-agent@2.service",state="active"} 1
node_systemd_unit_state{name="woodpecker-agent@3.service",state="failed"} 1
dagger_engine_up 1
dagger_engine_sessions 3
dagger_engine_execs 7
dagger_engine_start_time_seconds 4000
dagger_engine_dagql_cache_entries 8023
dagger_engine_memory_bytes{scope="container"} 400
dagger_engine_memory_bytes{scope="exec"} 9
dagger_engine_memory_max_bytes{scope="container"} 800
dagger_engine_oom_kills_total{scope="container"} 1
dagger_engine_oom_kills_total{scope="exec"} 5
dagger_ci_vm_oom_kills{window="24h",kind="memcg"} 1
dagger_ci_vm_oom_kills{window="7d",kind="memcg"} 2
dagger_ci_vm_oom_kills{window="24h",kind="global"} 0
dagger_ci_vm_oom_kills{window="7d",kind="global"} 1
dagger_ci_vm_last_oom_kill_timestamp_seconds 4500
"""


def test_host_sample_and_cpu_rate() -> None:
    h = E.host_sample(NODE)
    assert h["ncpu"] == 2 and h["cpu_total"] == 320 and h["cpu_idle"] == 200
    assert h["mem_total"] == 1000 and h["mem_avail"] == 250
    assert h["disk_used"] == 300 and h["disk_total"] == 500
    assert h["cache_disk_used"] == 200 and h["cache_disk_total"] == 300
    assert h["engine_active"] is True and h["agents_units"] == 2 and h["nodename"] == "engine-1"
    assert (h["sessions"], h["execs"], h["engine_start"], h["cache_entries"]) == (3, 7, 4000, 8023)
    assert (h["engine_mem"], h["engine_mem_max"], h["oom_kills"]) == (400, 800, 1)
    # Kernel OOM kills summed over kinds per window (survive an engine restart).
    assert (h["vm_oom_kills_24h"], h["vm_oom_kills_7d"], h["last_oom_kill"]) == (1, 3, 4500)
    assert "vm_oom_kills_7d" not in E.host_sample("dagger_engine_up 1\n")
    assert E.host_sample(NODE.replace("dagger_engine_up 1", "dagger_engine_up 0"))["engine_active"] is False
    # 100 more CPU-seconds, 25 of them idle and 5 iowait → 75% busy, 5% iowait.
    later = {"cpu_total": 420.0, "cpu_idle": 225.0, "cpu_iowait": 25.0}
    assert E.cpu_between((0.0, 320.0, 200.0, 20.0), later) == (75.0, 5.0)
    assert E.cpu_between((0.0, 420.0, 225.0, 25.0), later) is None


def test_today_usage_per_engine() -> None:
    now = datetime(2026, 10, 7, 18, 0, tzinfo=UTC)
    since = datetime(2026, 10, 7, 5, 0, tzinfo=UTC)
    s = since.timestamp()
    rows = [
        # Today, 10 min on agent 1 (VM 201) + 5 min on agent 2 (VM 202).
        {
            "created": since + timedelta(hours=1),
            "status": "success",
            "workflows": [
                {"ag": 1, "a": s + 3600, "f": s + 4200, "s": "success"},
                {"ag": 2, "a": s + 4200, "f": s + 4500, "s": "success"},
            ],
        },
        # Failed today, 2 min on agent 1.
        {
            "created": since + timedelta(hours=2),
            "status": "failure",
            "workflows": [{"ag": 1, "a": s + 7200, "f": s + 7320}],
        },
        # Started yesterday, finished 1 min into today: counts 1 min, not a pipeline of today.
        {
            "created": since - timedelta(minutes=5),
            "status": "success",
            "workflows": [{"ag": 1, "a": s - 240, "f": s + 60}],
        },
        # Yesterday entirely.
        {
            "created": since - timedelta(hours=3),
            "status": "success",
            "workflows": [{"ag": 1, "a": s - 9000, "f": s - 8000}],
        },
    ]
    total, per = E.today_usage(rows, since, now, {1: "vm201", 2: "vm202"})
    assert (total.pipelines, total.failed, total.minutes, total.wall_minutes) == (2, 1, 18.0, 18.0)
    assert (per["vm201"].pipelines, per["vm201"].minutes) == (2, 13.0)
    assert (per["vm202"].pipelines, per["vm202"].minutes) == (1, 5.0)


def test_today_usage_wall_vs_slot_and_ghost_workflows() -> None:
    """Live 2026-10-09: six workflows of pipelines killed on 10-07 were still 'running' in
    Woodpecker and each added (now - midnight) to one engine's day: 69 h over 1.8 h of real work."""
    now = datetime(2026, 10, 9, 16, 30, tzinfo=UTC)
    since = datetime(2026, 10, 9, 5, 0, tzinfo=UTC)
    s = since.timestamp()
    two_days_ago = s - 2 * 86400
    rows = [
        # Two parallel workflows of one pipeline, 10 min each: 10 min wall, 20 min of slots.
        {
            "created": since + timedelta(hours=1),
            "status": "success",
            "workflows": [
                {"ag": 1, "a": s + 3600, "f": s + 4200, "s": "success"},
                {"ag": 2, "a": s + 3600, "f": s + 4200, "s": "success"},
            ],
        },
        # Ghost: pipeline killed two days ago, its workflow never got a finish time.
        {
            "created": since - timedelta(days=2),
            "status": "killed",
            "finished": datetime.fromtimestamp(two_days_ago + 1080, UTC),
            "workflows": [{"ag": 1, "a": two_days_ago, "f": None, "s": "running"}],
        },
        # Ghost with no pipeline finish time either: not counted at all.
        {
            "created": since - timedelta(days=2),
            "status": "killed",
            "workflows": [{"ag": 2, "a": two_days_ago, "f": None, "s": "running"}],
        },
        # Still running now (pipeline active): counted up to now.
        {
            "created": now - timedelta(minutes=4),
            "status": "running",
            "workflows": [{"ag": 1, "a": now.timestamp() - 180, "f": None, "s": "running"}],
        },
        # Hung: pipeline active, workflow open for 5 h: counted 2 h and flagged.
        {
            "created": now - timedelta(hours=5),
            "status": "running",
            "workflows": [{"ag": 2, "a": now.timestamp() - 5 * 3600, "f": None, "s": "running"}],
        },
    ]
    total, per = E.today_usage(rows, since, now, {1: "vm201", 2: "vm202"})
    assert (total.pipelines, total.minutes, total.wall_minutes, total.hung) == (3, 143.0, 133.0, 1)
    assert (per["vm201"].pipelines, per["vm201"].minutes, per["vm201"].wall_minutes) == (2, 13.0, 13.0)
    vm202 = per["vm202"]
    assert (vm202.pipelines, vm202.minutes, vm202.wall_minutes, vm202.hung) == (2, 130.0, 130.0, 1)


def test_engines_demo(auth_client: TestClient) -> None:
    E._PREV.clear()
    E._HOST_CACHE.clear()
    since = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    r = auth_client.get("/api/engines", params={"since": since})
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "demo"
    assert [e["label"] for e in d["engines"]] == ["Engine 1", "Engine 2"]
    e1, e2 = d["engines"]
    assert e1["reachable"] and e1["engine_active"] is True
    assert 55 <= e1["cpu_pct"] <= 65 and e2["cpu_pct"] < 25
    # An exported cache size on the root disk is shown against the root disk.
    assert e1["cache_bytes"] > 80 * 1024**3 and e1["cache_total"] == e1["disk_total"] == 295 * 1024**3
    assert (e1["vm_oom_kills_7d"], e1["vm_oom_kills_24h"]) == (1, 0) and e1["last_oom_kill"] > 0
    assert e2["vm_oom_kills_7d"] is None and e2["oom_kills"] == 1
    assert e2["cache_total"] == 200 * 1024**3  # its own cache disk
    assert [a["name"] for a in e1["agents"]] == ["engine-1-agent-1"]
    assert [a["name"] for a in e2["agents"]] == ["engine-2-agent-1"]
    assert e1["slots"] == 5 and d["queue"]["capacity"] == 10
    assert e1["running"] + e2["running"] == d["queue"]["running"]
    assert d["unassigned_agents"] == []


def test_engines_requires_identity(client: TestClient) -> None:
    assert client.get("/api/engines").status_code == 401


def test_engines_discovered_from_agents(monkeypatch) -> None:
    """VM 202's agents connected before ENGINE_HOSTS lists it: its card appears anyway."""
    E._PREV.clear()
    E._HOST_CACHE.clear()
    agents = [
        {"id": 1, "name": "dagger-ci-201-1", "capacity": 5, "last_contact": 4_000_000_000},
        {"id": 2, "name": "dagger-ci-202-1", "capacity": 5, "last_contact": 4_000_000_000},
    ]

    class WP:
        async def get_json(self, path: str, ttl: float | None = None) -> object:
            return agents if path == "/api/agents" else {"stats": {}, "running": []}

    class Client:
        async def get(self, url: str, timeout: float | None = None) -> httpx.Response:
            return httpx.Response(200, text=NODE)

    settings = SimpleNamespace(
        demo_mode=False, engine_hosts="VM 201=198.51.100.8", engine_node_exporter_url="", upstream_timeout_s=5.0
    )
    hub = SimpleNamespace(settings=settings, woodpecker=WP(), client=Client())
    for host in ("198.51.100.8", "198.51.100.9"):  # a recent previous scrape: no second read
        E._PREV[f"http://{host}:9100/metrics"] = (time.monotonic() - 10, 0.0, 0.0, 0.0)

    monkeypatch.setattr(E, "KNOWN_BY_VMID", {"202": "198.51.100.9"})
    d = asyncio.run(E.engines_view(hub, [], None))  # type: ignore[arg-type]
    assert [(e.label, e.metrics, e.reachable) for e in d.engines] == [("VM 201", True, True), ("VM 202", True, True)]
    assert [a.name for a in d.engines[1].agents] == ["dagger-ci-202-1"]
    assert d.unassigned_agents == []

    E._HOST_CACHE.clear()
    monkeypatch.setattr(E, "KNOWN_BY_VMID", {})
    d = asyncio.run(E.engines_view(hub, [], None))  # type: ignore[arg-type]
    vm202 = d.engines[1]
    assert (vm202.label, vm202.metrics, vm202.reachable, vm202.slots) == ("VM 202", False, False, 5)

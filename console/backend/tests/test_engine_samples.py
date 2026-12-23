"""Analytics samples for every engine VM listed in ENGINE_HOSTS (no database needed)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

from app.analytics.collect import Collector, _Deadline, node_sample
from app.config import Settings

ENGINE_PROM = "\n".join(
    [
        'node_cpu_seconds_total{cpu="0",mode="idle"} 90',
        'node_cpu_seconds_total{cpu="0",mode="user"} 10',
        "node_memory_MemTotal_bytes 100",
        "node_memory_MemAvailable_bytes 40",
        'node_systemd_unit_state{name="dagger-engine.service",state="active",type="simple"} 1',
        "dagger_engine_up 1",
        "dagger_engine_sessions 7",
        "dagger_engine_execs 12",
        "dagger_engine_threads 310",
        'dagger_engine_memory_bytes{scope="container"} 9000',
        'dagger_engine_memory_bytes{scope="exec"} 6000',
        'dagger_engine_memory_bytes{scope="engine"} 3000',
        'dagger_engine_memory_max_bytes{scope="container"} 21000',
        'dagger_engine_memory_max_bytes{scope="exec"} +Inf',
        'dagger_engine_oom_kills_total{scope="container"} 1',
        'dagger_engine_oom_kills_total{scope="exec"} 1',
    ]
)


class _Store:
    def __init__(self) -> None:
        self.samples: list[tuple[datetime, dict[str, Any]]] = []

    def add_sample(self, at: datetime, data: dict[str, Any]) -> None:
        self.samples.append((at, data))


def _collector(settings: Settings, handler) -> tuple[Collector, _Store]:
    store = _Store()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    c = Collector(settings, store, client, None, datetime(2026, 10, 7, 18, 0, 30, tzinfo=UTC), _Deadline(10))  # type: ignore[arg-type]
    return c, store


def test_node_sample_reads_engine_textfile() -> None:
    n = node_sample(ENGINE_PROM)
    assert n["engine_up"] == 1 and n["sessions"] == 7 and n["execs"] == 12 and n["engine_threads"] == 310
    assert n["engine_mem"] == 9000 and n["exec_mem"] == 6000 and n["engine_mem_max"] == 21000
    assert n["exec_mem_max"] == float("inf") and n["oom_kills"] == 1 and n["exec_oom_kills"] == 1
    assert "engine" not in n  # the init-cgroup scope is not kept


def test_sample_every_engine_host_and_keep_node() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.host == "198.51.100.10":
            return httpx.Response(503)
        return httpx.Response(200, text=ENGINE_PROM)

    s = Settings(
        engine_node_exporter_url="http://198.51.100.8:9100",
        engine_hosts="VM 201=198.51.100.8, VM 202=198.51.100.9 ,203=198.51.100.10",
    )
    c, store = _collector(s, handler)
    c.sample()
    ((at, data),) = store.samples
    assert at.second == 0
    assert set(data["engines"]) == {"vm201", "vm202"}
    assert data["engines"]["vm202"]["label"] == "VM 202" and data["engines"]["vm202"]["host"] == "198.51.100.9"
    assert data["engines"]["vm202"]["sessions"] == 7
    assert data["node"]["engine_active"] == 1  # still the single-engine sample
    assert "http://198.51.100.9:9100/metrics" in seen
    assert any("VM 203" in e and "503" in e for e in c.res.errors)


def test_engine_hosts_alone_fills_node() -> None:
    s = Settings(engine_hosts="VM 202=198.51.100.9")
    c, store = _collector(s, lambda req: httpx.Response(200, text=ENGINE_PROM))
    c.sample()
    ((_, data),) = store.samples
    assert data["node"]["sessions"] == 7 and "label" not in data["node"]


def test_no_engine_hosts_no_engines_key() -> None:
    s = Settings(engine_node_exporter_url="http://198.51.100.8:9100")
    c, store = _collector(s, lambda req: httpx.Response(200, text=ENGINE_PROM))
    c.sample()
    ((_, data),) = store.samples
    assert "engines" not in data and data["node"]["exec_mem"] == 6000

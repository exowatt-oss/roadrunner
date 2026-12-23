"""With no upstream config the app must degrade to an honest 'not connected' state."""

from __future__ import annotations

import asyncio

from app.config import Settings
from app.services import engines, overview, pipelines
from app.upstreams.hub import build_hub


def _hub(**kw):
    s = Settings(app_env="local", environment="development", demo_mode=False, **kw)
    return build_hub(s)


def test_unconfigured_everything() -> None:
    async def run() -> None:
        hub = _hub(tempo_url="", loki_url="")
        try:
            out = await overview.build_overview(hub)
            assert {u.state for u in out.upstreams} == {"unconfigured"}
            assert {lane.state for lane in out.lanes} == {"unconfigured"}
            repos = await pipelines.list_repos(hub)
            assert repos.problem and "WOODPECKER_URL" in repos.problem.detail
        finally:
            await hub.aclose()

    asyncio.run(run())


def test_engines_unconfigured_scrape_nothing() -> None:
    """No ENGINE_HOSTS and no ENGINE_NODE_EXPORTER_URL: no engine cards, no guessed address scraped."""

    async def run() -> None:
        hub = _hub(engine_hosts="", engine_node_exporter_url="")
        try:
            out = await engines.engines_view(hub, None, None)
            assert out.source == "unconfigured" and out.engines == []
        finally:
            await hub.aclose()

    asyncio.run(run())


def test_url_without_token_is_unconfigured() -> None:
    async def run() -> None:
        hub = _hub(woodpecker_url="https://ci.example.invalid")
        try:
            repos = await pipelines.list_repos(hub)
            assert repos.upstream.state == "unconfigured"
            assert repos.upstream.env_hint == ["WOODPECKER_TOKEN"]
        finally:
            await hub.aclose()

    asyncio.run(run())


def test_demo_mode_env_names(monkeypatch) -> None:
    monkeypatch.delenv("ROADRUNNER_DEMO_MODE", raising=False)
    monkeypatch.setenv("CICD_DEMO_MODE", "true")
    assert Settings(_env_file=None).demo_mode
    monkeypatch.delenv("CICD_DEMO_MODE")
    monkeypatch.setenv("ROADRUNNER_DEMO_MODE", "false")
    assert not Settings(_env_file=None).demo_mode

"""The set of upstreams this app talks to, built once per process from Settings.

In demo mode (local dev / visual QA only) every upstream points at a fake host
served by an in-process ``httpx.MockTransport`` that speaks the real
upstream wire formats, so the same parsing code runs in demo and in prod.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.config import Settings
from app.upstreams.base import Upstream


@dataclass
class Hub:
    woodpecker: Upstream
    tempo: Upstream
    loki: Upstream
    client: httpx.AsyncClient
    settings: Settings

    def all(self) -> list[Upstream]:
        return [self.woodpecker, self.tempo, self.loki]

    async def aclose(self) -> None:
        await self.client.aclose()


def build_hub(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> Hub:
    demo = settings.demo_mode
    if demo and transport is None:
        from app.demo import DemoTransport

        transport = DemoTransport()

    client = httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=8),
    )
    kw = {"client": client, "timeout_s": settings.upstream_timeout_s, "ttl_s": settings.cache_ttl_s, "demo": demo}

    if demo:
        urls = {
            "woodpecker": "http://demo-woodpecker",
            "tempo": "http://demo-tempo",
            "loki": "http://demo-loki",
        }
        tokens = {"woodpecker": "demo"}
    else:
        urls = {
            "woodpecker": settings.woodpecker_url,
            "tempo": settings.tempo_url,
            "loki": settings.loki_url,
        }
        tokens = {
            "woodpecker": settings.woodpecker_token.get_secret_value(),
        }

    return Hub(
        woodpecker=Upstream(
            key="woodpecker",
            label="Woodpecker",
            base_url=urls["woodpecker"],
            token=tokens["woodpecker"],
            env_hint=("WOODPECKER_URL", "WOODPECKER_TOKEN"),
            requires_token=True,
            **kw,
        ),
        tempo=Upstream(
            key="tempo",
            label="Tempo (traces)",
            base_url=urls["tempo"],
            env_hint=("TEMPO_URL",),
            **kw,
        ),
        loki=Upstream(
            key="loki",
            label="Loki (span logs)",
            base_url=urls["loki"],
            env_hint=("LOKI_URL",),
            **kw,
        ),
        client=client,
        settings=settings,
    )

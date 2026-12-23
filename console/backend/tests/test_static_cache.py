"""SPA caching and response compression (stale-chunk + slow-navigation fix).

Each deploy replaces frontend/dist wholesale, so a cached index.html points at chunk files that
no longer exist. The shell must revalidate on every load, hashed assets are immutable, an old
chunk URL stays an honest 404 (never the HTML shell, which the browser would reject as a module
with a MIME error), and big JSON goes out gzipped.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.main import ASSET_CACHE, SHELL_CACHE, SelectiveGZip, SPAStaticFiles, app, cache_control


@pytest.fixture()
def spa(tmp_path: Path) -> TestClient:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<!doctype html><script type="module" src="/assets/index-NEW.js"></script>')
    (tmp_path / "assets" / "Fleet-NEW.js").write_text("export const FleetPage = 1;\n" * 200)
    (tmp_path / "favicon.png").write_bytes(b"\x89PNG")
    a = FastAPI()
    a.add_middleware(SelectiveGZip)
    a.mount("/", SPAStaticFiles(directory=str(tmp_path), html=True), name="static")
    return TestClient(a)


@pytest.mark.parametrize("path", ["/", "/index.html", "/fleet", "/pipelines/12/345"])
def test_shell_is_revalidated_every_load(spa: TestClient, path: str) -> None:
    r = spa.get(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == SHELL_CACHE


def test_shell_revalidation_304_keeps_no_cache(spa: TestClient) -> None:
    etag = spa.get("/").headers["etag"]
    r = spa.get("/", headers={"If-None-Match": etag})
    assert r.status_code == 304
    assert r.headers["cache-control"] == SHELL_CACHE


def test_hashed_assets_are_immutable_and_gzipped(spa: TestClient) -> None:
    r = spa.get("/assets/Fleet-NEW.js", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == ASSET_CACHE
    assert r.headers["content-encoding"] == "gzip"


def test_old_chunk_after_a_deploy_is_a_404_not_the_shell(spa: TestClient) -> None:
    r = spa.get("/assets/Fleet-OLD.js")
    assert r.status_code == 404
    assert not r.headers["content-type"].startswith("text/html")


def test_other_files_get_a_short_cache() -> None:
    assert cache_control("favicon.png") == "public, max-age=3600"
    assert cache_control("assets/x-1.css") == ASSET_CACHE
    assert cache_control("") == SHELL_CACHE
    assert cache_control("runs") == SHELL_CACHE


def _gz_app() -> TestClient:
    a = FastAPI()
    a.add_middleware(SelectiveGZip)
    big = {"rows": [{"repo": "acme-org/web-app", "status": "success", "n": i} for i in range(500)]}

    @a.get("/api/now")
    def now() -> JSONResponse:
        return JSONResponse(big)

    @a.get("/api/tiny")
    def tiny() -> dict:
        return {"ok": True}

    return TestClient(a)


def test_big_json_is_gzipped() -> None:
    r = _gz_app().get("/api/now", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip"
    assert len(r.json()["rows"]) == 500


def test_small_responses_are_not_compressed() -> None:
    r = _gz_app().get("/api/tiny", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in r.headers


def test_real_app_compresses_api_json(auth_client: TestClient) -> None:
    assert any(m.cls is SelectiveGZip for m in app.user_middleware)
    r = auth_client.get("/api/overview", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    if len(r.content) >= 1024:
        assert r.headers.get("content-encoding") == "gzip"


def test_lane_info_parses_watch_repos_once_per_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_repos calls lane_info per repo (~380); the WATCH_REPOS parse must not repeat."""
    from types import SimpleNamespace

    from app.services import pipelines as P
    from app.watcher import rules

    calls = 0
    real = rules.parse_watch_repos

    def counting(*a, **kw):
        nonlocal calls
        calls += 1
        return real(*a, **kw)

    monkeypatch.setattr(rules, "parse_watch_repos", counting)
    P._lane_map.cache_clear()
    watch = "acme-org/web-app=deploy-app.yml;ignore=,acme-org/tracker=deploy.yml"
    s = SimpleNamespace(watch_repos=watch, repo_targets="")
    infos = [P.lane_info(s, name) for name in ["acme-org/web-app", "acme-org/TRACKER", "acme-org/other"] * 100]
    assert calls == 1
    assert infos[0]["watched"] is True and infos[0]["deploy_workflows"] == ["deploy-app.yml"]
    assert infos[1]["deploy_workflows"] == ["deploy.yml"]
    assert infos[2] == {"target": P.runkind.target("acme-org/other", []), "deploy_workflows": [], "watched": False}
    # Callers get their own lists: mutating one never leaks into the cache.
    infos[0]["deploy_workflows"].append("x")
    assert P.lane_info(s, "acme-org/web-app")["deploy_workflows"] == ["deploy-app.yml"]
    # A changed WATCH_REPOS value is parsed afresh.
    s2 = SimpleNamespace(watch_repos="acme-org/new=deploy.yml", repo_targets="")
    assert P.lane_info(s2, "acme-org/new")["watched"] is True
    assert calls == 2
    assert P.lane_repos(s2) == {"acme-org/new": ["deploy.yml"]}

"""End-to-end through FastAPI against the demo upstreams (real wire formats)."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_health_is_public(client: TestClient) -> None:
    assert client.get("/api/healthz").json() == {"status": "ok"}
    assert client.get("/api/readyz").status_code == 200


def test_api_requires_identity(client: TestClient) -> None:
    for path in ("/api/overview", "/api/pipelines/repos", "/api/status", "/api/openapi.json"):
        assert client.get(path).status_code == 401, path


def test_me(auth_client: TestClient) -> None:
    me = auth_client.get("/api/auth/me").json()
    assert me["email"] == "alice@example.com" and me["auth_mode"] == "forwarded"
    assert auth_client.get("/api/me").json()["email"] == "alice@example.com"


def test_unauthenticated_carries_sign_in_url(client: TestClient, monkeypatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "sign_in_url", "https://auth.example.com/start")
    r = client.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["detail"]["sign_in_url"] == "https://auth.example.com/start"


def test_auth_mode_none_is_the_local_operator(client: TestClient, monkeypatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "auth_mode", "none")
    me = client.get("/api/auth/me").json()
    assert me["email"] == "operator@localhost" and me["admin"] is True


def test_overview(auth_client: TestClient) -> None:
    body = auth_client.get("/api/overview").json()
    assert {lane["key"] for lane in body["lanes"]} == {"pipelines"}
    assert all(u["state"] == "demo" for u in body["upstreams"])
    assert body["activity"], "expected recent activity"


def test_pipelines_flow(auth_client: TestClient) -> None:
    repos = auth_client.get("/api/pipelines/repos").json()["repos"]
    assert repos[0]["full_name"]
    rid = repos[0]["id"]
    listing = auth_client.get(f"/api/pipelines/{rid}").json()
    assert listing["repo"]["id"] == rid
    failed = next(p for p in listing["pipelines"] if p["status"] == "failure")
    detail = auth_client.get(f"/api/pipelines/{rid}/{failed['number']}").json()["pipeline"]
    assert detail["commit_url"].endswith(detail["commit"])
    step = next(s for w in detail["workflows"] for s in w["steps"] if s["state"] == "failure")
    logs = auth_client.get(f"/api/pipelines/{rid}/{failed['number']}/logs/{step['id']}?finished=true").json()
    assert any("AssertionError" in line["text"] for line in logs["lines"])

    traces = auth_client.get("/api/traces", params={"sha": detail["commit"], "repo": detail["repo"]}).json()
    assert traces["traces"], traces
    tid = traces["traces"][0]["trace_id"]
    trace = auth_client.get(f"/api/traces/{tid}").json()["trace"]
    names = {s["name"] for s in trace["spans"]}
    assert "Ci.test: Void" in names
    assert any(s["cached"] for s in trace["spans"])
    assert any(s["status"] == "error" for s in trace["spans"])
    assert trace["resource"]["git.sha"] == detail["commit"]

    logs = auth_client.get(
        f"/api/traces/{tid}/logs", params={"start": trace["start"], "duration_ms": trace["duration_ms"]}
    ).json()
    assert logs["logs"] and all(entry["span_id"] for entry in logs["logs"])


def test_bad_trace_id(auth_client: TestClient) -> None:
    body = auth_client.get("/api/traces/not-a-trace").json()
    assert body["problem"]["reason"] == "invalid"


def test_no_secret_fields_leak(auth_client: TestClient) -> None:
    # Woodpecker's /api/agents carries agent tokens; our responses must never include them.
    for path in ("/api/overview", "/api/pipelines/queue", "/api/status"):
        assert "REDACTED" not in auth_client.get(path).text
        assert '"token"' not in auth_client.get(path).text

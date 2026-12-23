"""Shared fixtures. No database: the app is a read-only proxy over CI upstreams.

Auth runs in `forwarded` mode, so `X-Auth-Request-Email` stands in for an
authenticating reverse proxy (oauth2-proxy or similar).
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_ENV", "local")
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("ROADRUNNER_AUTH_MODE", "forwarded")
os.environ.setdefault("ROADRUNNER_DEMO_MODE", "true")
# The reviewed registry-primary population (app.watcher.primary_lanes) used by the tests.
os.environ.setdefault(
    "ROADRUNNER_STATUS_DEPLOY_HEALTH", "acme-org/Build-Matrix-Service=https://web-app.example.com/api/health"
)
os.environ.setdefault("ROADRUNNER_PRIMARY_REPOS", "acme-org/ops-console,acme-org/vendor-compare")
# The org layout the tests are written against (the shipped defaults are empty).
os.environ.setdefault("ROADRUNNER_ORG", "acme-org")
os.environ.setdefault("ROADRUNNER_EXTRA_ORGS", "acme-labs")
os.environ.setdefault("RR_API_ORGS", "acme-org,acme-apps,acme-labs,acme-research")
os.environ.setdefault("ROADRUNNER_BOT_LOGIN", "rr-woodpecker-bot")
os.environ.setdefault("ROADRUNNER_HOOK_HOST", "hooks.example.com")

from collections.abc import Generator  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

AUTH = {"X-Auth-Request-Email": "alice@example.com", "X-Auth-Request-User": "dev"}


@pytest.fixture()
def client() -> Generator[TestClient, None, None]:
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth_client(client: TestClient) -> TestClient:
    client.headers.update(AUTH)
    return client

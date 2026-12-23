"""Identity + hub dependencies. Identity comes from ``app.auth`` (ROADRUNNER_AUTH_MODE)."""

from __future__ import annotations

from fastapi import Request

from app.auth import User, resolve_user
from app.upstreams.hub import Hub


def get_current_user(request: Request) -> User:
    """The signed-in person (or the local operator in auth mode none), else 401."""
    return resolve_user(request)


def get_hub(request: Request) -> Hub:
    return request.app.state.hub

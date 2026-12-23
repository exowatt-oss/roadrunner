"""Public liveness/readiness probes (no identity, no upstream calls)."""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health")
@router.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@router.get("/readyz")
def readyz() -> dict:
    # Upstream reachability is reported per lane in the UI; the app itself is
    # ready as soon as the process is up (Postgres is optional).
    return {"status": "ready"}

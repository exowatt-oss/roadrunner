"""Dagger engine hosts for the Now page: host load, slots per engine, today's usage."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.deps import get_current_user, get_hub
from app.routers.console import _history_async
from app.schemas import EnginesOut
from app.services.engines import engines_view
from app.upstreams.hub import Hub

router = APIRouter(dependencies=[Depends(get_current_user)], tags=["engines"])
HubDep = Annotated[Hub, Depends(get_hub)]


@router.get("/engines", response_model=EnginesOut)
async def get_engines(
    hub: HubDep,
    since: Annotated[datetime | None, Query(description="Start of 'today' (the browser's local midnight)")] = None,
) -> EnginesOut:
    hist = await _history_async(hub)
    return await engines_view(hub, hist["rows"] if hist else None, since)

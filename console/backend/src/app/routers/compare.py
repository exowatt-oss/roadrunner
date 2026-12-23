"""Lane vs GitHub Actions comparison API (``GET /api/compare?window=7d|30d``).

Read-only over the analytics collector's tables; the math is in
:mod:`app.analytics.compare`. Cached for 10 minutes per window: the GitHub
Actions side only syncs every 10 minutes anyway.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta

from fastapi import APIRouter, Depends

from app.analytics import compare as cmp
from app.config import get_settings
from app.deps import get_current_user
from app.routers.analytics import _collecting_since, _maybe_store, _now, _repos

router = APIRouter(dependencies=[Depends(get_current_user)], tags=["analytics"])

TTL_S = 600.0
_CACHE: dict[str, tuple[float, cmp.CompareOut]] = {}
_LOCK = threading.Lock()


@router.get("/compare", response_model=cmp.CompareOut)
def get_compare(window: cmp.Window = "7d") -> cmp.CompareOut:
    s = get_settings()
    now = _now()
    days = cmp.WINDOWS[window]
    since = now - timedelta(days=days)
    store = _maybe_store(s)
    if store is None:
        return cmp.CompareOut(
            configured=False,
            window=window,
            days=days,
            since=since,
            until=now,
            problems=["The comparison needs the app database (DATABASE_URL) and ANALYTICS_ENABLED."],
        )
    t = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(window)
        if hit and hit[0] > t:
            return hit[1]
    repos = _repos(store)
    st = store.state()
    problems = []
    if not (s.failsafe_app_id and s.failsafe_app_key_b64.get_secret_value()):
        problems.append("GitHub Actions side needs the rr-ci-failsafe App (FAILSAFE_APP_ID + key).")
    out_repos, totals = cmp.compare(store.pipelines(since), store.gha_runs(since), repos, since, days)
    out = cmp.CompareOut(
        window=window,
        days=days,
        since=since,
        until=now,
        collecting_since=_collecting_since(store),
        problems=problems,
        gha_synced_at=st.get("gha_synced_at"),
        totals=totals,
        repos=out_repos,
    )
    with _LOCK:
        _CACHE[window] = (t + TTL_S, out)
    return out

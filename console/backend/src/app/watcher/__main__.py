"""CLI: ``python -m app.watcher tick | migrate | state | restore-lanes [FILE] [--apply]``.

``tick`` is what the app-platform scheduled task runs every minute. ``restore-lanes``
recreates lanes missing from the store from a lane-intent snapshot (default: WATCH_INTENT_PATH;
app.watcher.intent) while holding the watcher lease; without ``--apply`` it only prints the plan.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict

from app.config import get_settings
from app.main import _configure_logging
from app.watcher.store import Store
from app.watcher.tick import run_tick


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "tick"
    s = get_settings()
    _configure_logging(s.log_level)
    if cmd == "tick":
        res = run_tick(s)
        return 0 if res.ran or not res.errors else 1
    dsn = s.database_url.get_secret_value()
    if not dsn:
        print("DATABASE_URL not set", file=sys.stderr)
        return 2
    store = Store(dsn)
    if cmd == "migrate":
        store.migrate()
        return 0
    if cmd == "state":
        st = store.load()
        print(json.dumps(asdict(st), default=str, indent=1))
        return 0
    if cmd == "restore-lanes":
        return _restore_lanes(s, store, argv[2:])
    print(__doc__, file=sys.stderr)
    return 2


def _restore_lanes(s, store: Store, args: list[str]) -> int:
    import time
    import uuid
    from datetime import timedelta

    from app.watcher import intent
    from app.watcher.sources import now_utc
    from app.watcher.tick import repo_configs

    apply = "--apply" in args
    files = [a for a in args if not a.startswith("--")]
    path = files[0] if files else s.watch_intent_path
    snap = intent.read(path) if path else None
    if snap is None:
        print(f"no readable lane-intent snapshot at {path!r}", file=sys.stderr)
        return 2
    watched = {rc.repo: rc for rc in repo_configs(s, [])}
    missing = intent.missing_lanes(snap, (r["repo"] for r in store.lanes()), watched)
    print(json.dumps({"snapshot_at": snap.get("at"), "lanes": len(snap["lanes"]), "missing": missing}, indent=1))
    if not apply:
        return 0
    owner = f"restore-{uuid.uuid4().hex}"
    deadline = time.monotonic() + 600
    while not store.acquire_lease(timedelta(minutes=10), owner=owner):
        if time.monotonic() > deadline:
            print("could not acquire the watcher lease", file=sys.stderr)
            return 1
        time.sleep(0.25)  # ticks run back to back; the gap between them is short
    try:
        out = intent.restore(store, snap, watched, now_utc(), actor="cli:restore-lanes")
    finally:
        store.release_lease(owner=owner)
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

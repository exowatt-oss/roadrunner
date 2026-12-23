"""CLI: ``python -m app.analytics collect | migrate``.

``collect`` is what the app-platform scheduled task runs every minute.
"""

from __future__ import annotations

import json
import sys

from app.analytics.collect import run_collect
from app.analytics.store import AnalyticsStore
from app.config import get_settings
from app.main import _configure_logging


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "collect"
    s = get_settings()
    _configure_logging(s.log_level)
    if not s.analytics_enabled:
        print("analytics disabled (ANALYTICS_ENABLED=false)", file=sys.stderr)
        return 0
    if cmd == "collect":
        res = run_collect(s)
        print(json.dumps({"ran": res.ran, "counts": res.counts, "errors": res.errors[:20]}))
        return 0
    dsn = s.database_url.get_secret_value()
    if not dsn:
        print("DATABASE_URL not set", file=sys.stderr)
        return 2
    if cmd == "migrate":
        AnalyticsStore(dsn).migrate()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

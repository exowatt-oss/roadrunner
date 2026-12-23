"""Read-only audit: can the Woodpecker config extension read every Roadrunner repo's base config?

For each active Woodpecker repo, reads the default branch's pipeline config through the extension's
own code path (``app.wpconfig.read_base``) once per identity: the rr-ci-failsafe App, then
rr-woodpecker-bot's ``GITHUB_BOT_TOKEN``. A repo no identity can read gets a 502 on every PR
event (fail closed); a repo only the bot can read works, but names an App installation gap to fix
(org settings → GitHub Apps → rr-ci-failsafe → Repository access).

Run where the console runs, with its environment (GETs only; prints no secret):

    uv run --frozen --directory backend python scripts/wpconfig_audit.py \\
      --env-file /etc/roadrunner/console.env [owner/repo ...]

Exit status: 0 = every repo readable by the App; 1 = App gaps only (the bot covers them);
2 = some repo is unreadable by every identity.

``--guard`` also runs the PR host guard (``app.wpguard``) over each base config and prints one
``GUARD`` line per finding (a PR step that is not plain ``ci-dagger``); with findings the exit
status is at least 1. The fleet is ready for ``RR_PR_HOST_GUARD=enforce`` when it prints none.
"""

from __future__ import annotations

import argparse
import os
import sys


def _load_env(path: str) -> None:
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", default="")
    ap.add_argument("--guard", action="store_true", help="also list PR host guard findings")
    ap.add_argument("repos", nargs="*", help="limit to these owner/repo names")
    a = ap.parse_args()
    if a.env_file:
        _load_env(a.env_file)

    import httpx

    from app import wpconfig, wpguard
    from app.config import get_settings
    from app.github_reader import GitHubReader
    from app.watcher.tick import github_app

    s = get_settings()
    http = httpx.Client(timeout=15)
    readers: list[wpconfig.Reader] = []
    gapp = github_app(s)
    if gapp is not None:
        readers.append(wpconfig.Reader("app", GitHubReader(s.github_api_url, gapp._auth, http=http)))  # noqa: SLF001
    if s.github_bot_token.get_secret_value():
        readers.append(
            wpconfig.Reader(
                "bot", GitHubReader(s.github_api_url, None, http=http), s.github_bot_token.get_secret_value()
            )
        )
    if not readers:
        print("no GitHub identity configured", file=sys.stderr)
        return 2

    wp = httpx.Client(
        base_url=s.woodpecker_url.rstrip("/"),
        headers={"Authorization": f"Bearer {s.woodpecker_token.get_secret_value()}"},
        timeout=20,
    )
    repos: list[dict] = []
    for page in range(1, 50):
        got = wp.get("/api/repos", params={"perPage": 50, "page": page, "active": "true"}).raise_for_status().json()
        if not got:
            break
        repos += [r for r in got if r.get("active")]
    if a.repos:
        want = {r.lower() for r in a.repos}
        repos = [r for r in repos if r["full_name"].lower() in want]

    gaps = dead = findings = 0
    for r in sorted(repos, key=lambda r: r["full_name"].lower()):
        cells = []
        ok = {}
        base_cfg = None
        for rd in readers:
            try:
                _sha, cfg, _ = wpconfig.read_base(
                    [rd], r["full_name"], r.get("default_branch") or "main", r.get("config_file") or "", deadline_s=5
                )
                ok[rd.name] = True
                base_cfg = cfg
                cells.append(f"{rd.name}=ok({len(cfg)})")
            except wpconfig.ConfigError as e:
                ok[rd.name] = False
                cells.append(f"{rd.name}=FAIL({e})")
        if not any(ok.values()):
            dead += 1
            verdict = "UNREADABLE"
        elif not ok.get("app", True):
            gaps += 1
            verdict = "APP-GAP"
        else:
            verdict = "ok"
        print(f"{verdict}\t{r['full_name']}\t" + "\t".join(cells), flush=True)
        if a.guard and base_cfg:
            for v in wpguard.scan(base_cfg):
                findings += 1
                print(f"GUARD\t{r['full_name']}\t{v}", flush=True)
    tail = f" guard_findings={findings}" if a.guard else ""
    print(f"repos={len(repos)} app_gaps={gaps} unreadable={dead}{tail}", flush=True)
    return 2 if dead else 1 if gaps or findings else 0


if __name__ == "__main__":
    sys.exit(main())

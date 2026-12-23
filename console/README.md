# Roadrunner console

The web console for Roadrunner: a FastAPI backend and a React (Vite) single-page app that
show what your Woodpecker + Dagger CI is doing, keep deploys moving when GitHub Actions is
down, and serve the `gh rr` API and the signed Woodpecker config extension.

Licensed under the Apache License 2.0 (see `LICENSE` at the repository root).

## What it does

- Now: live runs, queue and agent capacity, failing main lines, today's activity.
- Runs, run story and waterfall: every pipeline with its steps, logs and, when Tempo and Loki
  are configured, the Dagger trace of each step.
- Repositories: per-repo history, timings and deploy outcomes.
- Failsafe (outage watcher): watches githubstatus.com and your own GitHub Actions traffic. When
  Actions is down it fails deploys over to Roadrunner, and back when it recovers. Slack alerts,
  failure drills, a backtest against real GitHub incident history.
- Roadrunner onboarding and deploy modes: make a repo Roadrunner-first, primary or CI-only, with
  durable lane intent that survives a wiped database.
- Insights: timing, GitHub Actions vs Woodpecker lanes, fleet table, engine health, and a
  cost and speed comparison against Actions.
- `gh rr` API (`/api/rr/v1/...`): status, logs, rerun and cancel for the `gh rr` CLI extension,
  authorized with the caller's own GitHub token.
- Woodpecker config extension (`/api/rr/v1/woodpecker/config`): verifies Woodpecker's ed25519
  request signature and serves pull requests the base branch's pipeline config, with an
  optional PR host guard.
- Health and identity: `/api/health`, `/api/healthz`, `/api/readyz`, `/api/me`.

## Quick start (sample data, no CI needed)

Requirements: Python 3.13 with [uv](https://docs.astral.sh/uv/), Node 22.

```sh
cd frontend && npm ci && npm run build && cd ..
cd backend && uv sync
ROADRUNNER_DEMO_MODE=true uv run uvicorn app.main:app --port 8080
```

Open http://localhost:8080. Every page shows sample data and the sidebar says so.

For frontend work, run the API on :8000 and Vite with its dev proxy:

```sh
cd backend && ROADRUNNER_DEMO_MODE=true uv run uvicorn app.main:app --port 8000 --reload
cd frontend && npm run dev   # http://localhost:5173, /api proxied to :8000
```

## Configuration

All configuration is environment variables (or `backend/.env`). `.env.example` lists every
one with a comment. The ones that matter first:

| Variable | Purpose |
| --- | --- |
| `WOODPECKER_URL`, `WOODPECKER_TOKEN` | The Woodpecker server and an admin's personal token. |
| `DATABASE_URL` | PostgreSQL. Enables history, analytics, the outage watcher and onboarding. Without it the console is a live read-only view. |
| `ROADRUNNER_AUTH_MODE` | `none` (default) or `forwarded`. See below. |
| `ROADRUNNER_DEMO_MODE` | `true` serves sample data from built-in fake upstreams. |
| `STATIC_DIR` | Directory of the built SPA. Defaults to `../frontend/dist`. |
| `PUBLIC_URL` | This console's URL, used in links it hands out. |
| `ROADRUNNER_GITHUB_TOKEN` | Token of the bot account Woodpecker clones with. |
| `ROADRUNNER_ORG`, `RR_API_ORGS` | The org Roadrunner onboards into, and the orgs `gh rr` and the config extension serve. |
| `TEMPO_URL`, `LOKI_URL` | Optional. Traces and logs for the waterfall. |
| `FAILSAFE_APP_*`, `WATCH_REPOS`, `WATCH_ACTUATE` | The outage watcher. It observes and alerts until `WATCH_ACTUATE=true`. |
| `DEPLOY_TARGET_HEALTH_URL` | Optional health URL of the deploy backend both lanes use. |
| `SLACK_*` | Alerts, by bot token and channel or by incoming webhook. |

### Sign-in

The console has no login page of its own.

- `ROADRUNNER_AUTH_MODE=none`: every request is the local operator (`operator@localhost`), an
  admin unless `ROADRUNNER_DEFAULT_ADMIN=false`. Use it only on a private network or behind
  something that already restricts access.
- `ROADRUNNER_AUTH_MODE=forwarded`: put an authenticating reverse proxy (oauth2-proxy,
  Authelia, Pomerium, Caddy forward_auth, ...) in front of the console and have it set
  `X-Auth-Request-Email` (and optionally `X-Auth-Request-User`). Requests without it get a 401
  that carries `ROADRUNNER_SIGN_IN_URL`, and the SPA sends the browser there once.
  `ROADRUNNER_ADMINS` lists the admin emails. Make sure only the proxy can reach the console,
  or anyone can set the header.

`gh rr` and the deploy-mode API also accept a GitHub token (`Authorization: Bearer`); admins
for those are `ROADRUNNER_ADMIN_LOGINS`, `ROADRUNNER_ADMIN_TEAM` or org owners.

## Background jobs

The same code runs two one-shot jobs, each once a minute (systemd timer or Kubernetes CronJob):

```sh
python -m app.watcher tick       # outage watcher: sample, decide, fail over, alert
python -m app.analytics collect  # copy pipeline history into PostgreSQL for Insights
```

Both need `DATABASE_URL`. The tables are created on first run.

## Container image

```sh
<container build tool> build -t roadrunner-console:local .
```

The `Dockerfile` builds the SPA with `node:22-slim`, installs the backend with uv on
`python:3.13-slim`, and runs `uvicorn app.main:app --host 0.0.0.0 --port 8080` as an
unprivileged user with `STATIC_DIR=/app/static`. Unknown paths fall back to `index.html`;
hashed assets are cached for a year and the shell is revalidated on every load.

Deployment recipes for a Proxmox LXC and for K3s live in `../deploy/`.

## Development

```sh
cd backend
uv run ruff check . && uv run ruff format --check .
uv run pytest -q                       # tests that need PostgreSQL skip without it
ROADRUNNER_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres uv run pytest -q

cd ../frontend
npm run typecheck && npm test && npm run build
```

The PostgreSQL tests create and drop a throwaway database per test on the server you point
them at.

`uv run python -m app.watcher.backtest --write` refreshes `backtest_results.json` from the
committed fixtures; `backend/scripts/backtest_fetch.py` refreshes the fixtures themselves.

# Roadrunner

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Roadrunner is self-hosted CI for GitHub repositories, built on Woodpecker and Dagger, with a console that shows every pipeline in one place. It can run next to GitHub Actions and take over builds and deploys when GitHub Actions is down, so a commit still ships once and only once.

## Quickstart

Both options need a GitHub OAuth App first: [docs/github-setup.md](docs/github-setup.md) takes five minutes. Put its client id and secret in `.env`.

### Option 1: Proxmox LXC

On the Proxmox VE host, as root:

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env && nano .env
./deploy/proxmox-lxc/create-lxc.sh --ip 192.0.2.50/24 --gw 192.0.2.1
```

This creates a Debian 12 container with Postgres, Woodpecker, the Dagger engine and the console. Guide: [docs/install-proxmox-lxc.md](docs/install-proxmox-lxc.md).

### Option 2: K3s

On the K3s server node:

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env && nano .env
./deploy/k3s/install.sh
```

This builds the two Roadrunner images, imports them into K3s and applies the manifests in the `roadrunner` namespace. Guide: [docs/install-k3s.md](docs/install-k3s.md).

Both installers print the console and Woodpecker URLs when they finish, and two last steps: create a Woodpecker token, then add a pipeline to a repository from [examples/](examples/).

## Repository layout

| Directory | What it holds |
| --- | --- |
| `console/` | The console: FastAPI backend and React frontend. Pipelines, analytics, the outage watcher and the API `gh rr` talks to. |
| `engine/` | Engine host pieces: Dagger engine units and config, `ci-dagger`, the webhook reconciler and the ghost sweeper. |
| `interlock/` | `roadrunner-interlock`, which runs a deploy only when GitHub Actions is not deploying the same repository. |
| `cli/` | `gh rr`, a gh extension for Roadrunner builds. |
| `deploy/` | Installers for Proxmox LXC and K3s. |

## gh rr

```bash
GOBIN=~/.local/share/gh/extensions/gh-roadrunner go install github.com/exowatt-oss/roadrunner/cli/cmd/gh-roadrunner@latest
gh alias set rr roadrunner
```

Then run `gh rr config set-api https://ci.example.com` once with your console URL. Details: [cli/README.md](cli/README.md).

## Demo mode

With `ROADRUNNER_DEMO_MODE=true` the console serves sample data from built-in fake upstreams. No Woodpecker server or GitHub credentials are needed. To try it on a laptop with Python 3.13, uv and Node 22:

```bash
cd console/frontend && npm ci && npm run build && cd ../backend && uv sync
ROADRUNNER_DEMO_MODE=true uv run uvicorn app.main:app --port 8080
```

Then open http://localhost:8080. On an installed server, set it in `.env` and rerun the installer.

## Documentation

- [GitHub setup](docs/github-setup.md): the OAuth App, and the optional interlock GitHub App.
- [Install on Proxmox LXC](docs/install-proxmox-lxc.md)
- [Install on K3s](docs/install-k3s.md)
- [Architecture](docs/architecture.md)
- [Example pipelines](examples/)

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

Created at [Exowatt](https://exowatt.com).

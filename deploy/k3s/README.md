# Roadrunner on K3s

Kustomize manifests for the `roadrunner` namespace and `install.sh`, which fills them in from `.env`. The full guide is [docs/install-k3s.md](../../docs/install-k3s.md).

## Quickstart

On the K3s server node:

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env && nano .env      # the five required lines
./deploy/k3s/install.sh
```

`install.sh` creates the namespace and `Secret/roadrunner-secrets` (generated values are kept across runs), builds and imports the two images, writes an overlay in `deploy/k3s.generated/` and applies it. Options: `--skip-build`, `--manifests-only`, `--env-file PATH`.

## Files

| File | Objects |
| --- | --- |
| `kustomization.yaml` | The base. `kubectl kustomize deploy/k3s` renders it with `example.com` hostnames. |
| `namespace.yaml` | Namespace `roadrunner` |
| `configmap.yaml` | `roadrunner-config`: shared settings and the Dagger `engine.json` |
| `postgres.yaml` | StatefulSet with a 10Gi volume, Service, and an init script for the `woodpecker` and `roadrunner` databases |
| `woodpecker-server.yaml` | Deployment, 1Gi volume, Service on 8000 (HTTP), 9000 (gRPC) and 9001 (metrics) |
| `dagger-engine.yaml` | StatefulSet with a 50Gi cache volume, ClusterIP Service on TCP 1234, NetworkPolicy |
| `woodpecker-agent.yaml` | Deployment with the Kubernetes backend, ServiceAccount, Role, RoleBinding |
| `console.yaml` | Console Deployment and Service on 8080, CronJobs for the watcher (every minute) and analytics (every 5 minutes) |
| `reconciler.yaml` | `wp-reconciler` Deployment and the `wp-ghost-sweeper` CronJob (every 5 minutes) |
| `ingress.yaml` | Traefik Ingresses for the console, Woodpecker, and the webhook host (`/api/hook` only) |

Objects that `install.sh` creates outside these files:

- `Secret/roadrunner-secrets`: generated secrets, GitHub secrets and tokens.
- `ConfigMap/roadrunner-env`: everything else from `.env`, plus derived settings such as the public Woodpecker URL.

## Sizing

The Dagger cache budget in `configmap.yaml` (40 GB) fits the 50Gi volume in `dagger-engine.yaml`. Raise both together. Each pipeline gets its own 10G workspace volume while it runs.

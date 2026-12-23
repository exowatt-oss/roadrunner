# Install on K3s

This installs Roadrunner into the `roadrunner` namespace of a K3s cluster: Postgres, the Woodpecker server, Woodpecker agents with the Kubernetes backend, one Dagger engine, the console with its CronJobs, the webhook reconciler and the ghost sweeper. Traefik, which ships with K3s, routes the hostnames.

## Requirements

- K3s 1.30 or newer, with Traefik and the default `local-path` storage class (or another storage class).
- Nodes with 4 cores and 8 GB of memory free, and 75 GB of disk for the volumes: Postgres 10 GiB, the Dagger cache 50 GiB, Woodpecker and the sweeper about 1 GiB, plus 10 GiB per running pipeline workspace.
- The Dagger engine pod runs privileged. The cluster must allow privileged pods in the namespace.
- To build images on the node: `nerdctl` (with BuildKit), `buildah` or `docker`. Or a registry and a machine that can build. See [Images](#images).
- A GitHub OAuth App. See [github-setup.md](github-setup.md).
- DNS records for the console and Woodpecker hostnames that point at the cluster's ingress.

## 1. Configure

On the K3s server node, as a user that can run `kubectl` (or root, which uses `/etc/rancher/k3s/k3s.yaml`):

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env
nano .env
```

Fill the five required lines. The K3s section of `.env` has four more:

| Key | Default | Meaning |
| --- | --- | --- |
| `IMAGE_REGISTRY` | empty | Empty: build on this node and import into K3s. Set: build, push there and pull from there. |
| `IMAGE_TAG` | `local`, or the git commit with a registry | Tag for both images |
| `CERT_MANAGER_ISSUER` | empty | A cert-manager ClusterIssuer. Set it to get TLS on every Ingress. |
| `STORAGE_CLASS` | cluster default | Storage class for every volume |

`ROADRUNNER_AGENTS` sets the number of agent replicas (default 2).

## 2. Install

```bash
./deploy/k3s/install.sh
```

The script:

1. Reads `.env` and checks that `kubectl` reaches the cluster.
2. Creates the `roadrunner` namespace.
3. Writes `Secret/roadrunner-secrets`. It generates the Postgres password, the agent secret, the gRPC secret and the Woodpecker encryption key once, and keeps them on every later run. GitHub secrets and tokens come from `.env`.
4. Writes the `roadrunner-env` ConfigMap from the rest of `.env`.
5. Builds `roadrunner-console` from `console/Dockerfile` and `roadrunner-tools` from `engine/Dockerfile.tools`, then imports them with `k3s ctr images import`.
6. Writes an overlay in `deploy/k3s.generated/` with your hostnames, images, TLS and storage class, and runs `kubectl apply -k` on it.
7. Waits for Postgres, the Woodpecker server, the Dagger engine, the console and the agents, then prints the URLs.

| Option | Meaning |
| --- | --- |
| `--env-file PATH` | Use another file instead of `.env` |
| `--skip-build` | Use images that are already imported or pushed |
| `--manifests-only` | Write and render the overlay to `deploy/k3s.generated/roadrunner.yaml` and touch nothing |

## 3. Finish

1. Open the Woodpecker URL and sign in with GitHub as `ROADRUNNER_ADMIN`.
2. In Woodpecker, open your user settings and create a Personal access token. Set `WOODPECKER_TOKEN` in `.env` and run `./deploy/k3s/install.sh --skip-build`. This starts the webhook reconciler (it also needs `ROADRUNNER_GITHUB_TOKEN`) and the ghost sweeper.
3. In Woodpecker, enable a repository. Add `.woodpecker/ci.yaml` to it, starting from [examples/ci.yaml](../examples/ci.yaml), and push.

Check the install:

```bash
kubectl -n roadrunner get pods
kubectl -n roadrunner port-forward svc/roadrunner-console 8080:8080
curl http://localhost:8080/api/health
```

## How pipelines run

Each pipeline step is a pod in the `roadrunner` namespace, created by a Woodpecker agent. Woodpecker gives every step `_EXPERIMENTAL_DAGGER_RUNNER_HOST=tcp://dagger-engine.roadrunner.svc.cluster.local:1234` and `CI_DAGGER_MODULE`, so `ci-dagger` and the `dagger` CLI in the step use the shared engine and its cache.

The examples use `image: roadrunner-tools:local`, which has `ci-dagger`, the Dagger CLI and `roadrunner-interlock`. With `IMAGE_REGISTRY` set, use the full image name instead.

The engine port has no authentication. A NetworkPolicy allows only pods in the `roadrunner` namespace to reach it.

## Images

With `IMAGE_REGISTRY` empty, the script must run on the K3s server node, and the images exist only on that node. On a multi-node cluster, either:

- set `IMAGE_REGISTRY` to a registry every node can pull from, and run the script where `nerdctl`, `buildah` or `docker` can push to it; or
- build and import the two images on every node, then run `install.sh --skip-build`.

To build somewhere else, from the repository root:

```bash
docker build -f console/Dockerfile -t roadrunner-console:local .
docker build -f engine/Dockerfile.tools -t roadrunner-tools:local .
docker save roadrunner-console:local roadrunner-tools:local | ssh root@node k3s ctr images import -
```

## External Postgres

Set `DATABASE_URL` and `WOODPECKER_DATABASE_DATASOURCE` in `.env`. They go into the Secret instead of the in-cluster addresses. The in-cluster Postgres still runs. To remove it, add a `$patch: delete` for `StatefulSet/postgres` to an overlay of your own.

## GitOps

`./deploy/k3s/install.sh --manifests-only` writes the overlay and renders it to `deploy/k3s.generated/roadrunner.yaml` without contacting the cluster. Commit the overlay to your GitOps repository, and create `Secret/roadrunner-secrets` yourself with these keys:

| Key | Value |
| --- | --- |
| `POSTGRES_PASSWORD` | random |
| `WOODPECKER_AGENT_SECRET` | random, 64 hex characters |
| `WOODPECKER_GRPC_SECRET` | random, 64 hex characters |
| `WOODPECKER_ENCRYPTION_RAW_KEY` | random, 32 hex characters |
| `GITHUB_CLIENT_SECRET` | from the OAuth App |
| `DATABASE_URL` | `postgresql://roadrunner:<password>@postgres.roadrunner.svc.cluster.local:5432/roadrunner` |
| `WOODPECKER_DATABASE_DATASOURCE` | `postgres://woodpecker:<password>@postgres.roadrunner.svc.cluster.local:5432/woodpecker?sslmode=disable` |
| `WOODPECKER_TOKEN` | optional, after the first sign-in |
| `ROADRUNNER_GITHUB_TOKEN` | optional |
| `SLACK_BOT_TOKEN` | optional |
| `FAILSAFE_APP_KEY_B64` | optional, the interlock app key, base64 |

The base manifests in `deploy/k3s/` render on their own with `kubectl kustomize deploy/k3s`, with `example.com` hostnames and the `:local` images.

## Upgrade

```bash
git pull
./deploy/k3s/install.sh
```

The Secret, the volumes and the Dagger cache are kept.

## Uninstall

```bash
kubectl delete namespace roadrunner
```

This deletes every volume, including the database.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| A rollout times out | `kubectl -n roadrunner describe pod <pod>` and `kubectl -n roadrunner logs <pod>` |
| `ErrImagePull` or `ImagePullBackOff` for `roadrunner-*` | The images are not on that node. See [Images](#images). |
| The Dagger engine is `Pending` | Privileged pods are refused, or no volume of 50 GiB could be bound. |
| Sign-in fails with a redirect error | The OAuth App callback must equal the Woodpecker URL plus `/authorize`. |
| Steps cannot reach the engine | `kubectl -n roadrunner get networkpolicy`, and the step must run in the `roadrunner` namespace. |
| The console shows no pipelines | `WOODPECKER_TOKEN` is not set yet. |

# Architecture

Roadrunner is Woodpecker CI with Dagger as the build engine, a console on top, and a few small services that keep pipelines from getting lost. It can run alone or next to GitHub Actions as a second lane.

```
                    GitHub
       push / PR webhooks  |  ^  commit statuses, OAuth sign-in
                           v  |
  +-------------------------------------------------------------+
  | Server                                                       |
  |                                                              |
  |  reverse proxy (Caddy or Traefik)                            |
  |    console host     -> roadrunner-console :8080              |
  |    woodpecker host  -> woodpecker-server  :8000              |
  |    webhook host     -> woodpecker-server  :8000 /api/hook    |
  |                                                              |
  |  woodpecker-server ----------------+                         |
  |    :8000 UI, API, webhooks         |                         |
  |    :9000 agent gRPC                v                         |
  |                               Postgres                       |
  |  roadrunner-console -------->  woodpecker, roadrunner        |
  |    UI, analytics, gh rr API        ^                         |
  |    watcher (1 min)                 |                         |
  |    analytics (5 min) --------------+                         |
  |                                                              |
  |  wp-reconciler     GitHub pushes without a pipeline -> run   |
  |  wp-ghost-sweeper  workflows of dead agents -> finalize      |
  +-------------------------------|------------------------------+
                                  | gRPC :9000
  +-------------------------------v------------------------------+
  | Engine                                                       |
  |                                                              |
  |  woodpecker-agent x N                                        |
  |    step: ci-dagger <function> --src=. ...                    |
  |              |                                               |
  |              v                                               |
  |  Dagger engine (cache on local disk)                         |
  |    runs the ci-dagger module: lint, test, build, publish     |
  |                                                              |
  |  roadrunner-interlock   deploys only when GitHub Actions     |
  |                         is not deploying the same repo       |
  +--------------------------------------------------------------+
```

## Pieces

| Piece | Where | What it does |
| --- | --- | --- |
| Woodpecker server | `woodpeckerci/woodpecker-server` v3.20.1 | Receives webhooks, schedules pipelines, serves its UI and API, writes commit statuses `ci/woodpecker/<event>/<workflow>`. |
| Woodpecker agents | v3.20.1 | Run pipeline steps. Local backend on Proxmox LXC, Kubernetes backend on K3s. |
| Dagger engine | `registry.dagger.io/engine` v0.21.10 | Runs every build in containers with a shared cache. |
| `ci-dagger` | [engine/ci-dagger](../engine/ci-dagger) | The command a step runs. It calls a function of the [ci-dagger](https://github.com/exowatt-oss/ci-dagger) Dagger module on the local engine. |
| Console | [console/](../console) | Pipelines, logs and analytics for every repository in one place. Serves the API that `gh rr` uses. |
| Outage watcher | console, every minute | Watches GitHub Actions and Roadrunner health. Switches deploys between them with the `ci_failsafe_deploy` secret. |
| `wp-reconciler` | [engine/wp-reconciler](../engine/wp-reconciler) | Compares GitHub with Woodpecker and starts pipelines for pushes whose webhook never arrived. |
| `wp-ghost-sweeper` | [engine/wp-ghost-sweeper](../engine/wp-ghost-sweeper) | Finalizes workflows still marked running after their agent died. |
| `roadrunner-interlock` | [interlock/](../interlock) | Wraps a deploy command. Runs it only when GitHub Actions is not deploying, and records each deploy as a commit status. |
| `gh rr` | [cli/](../cli) | gh extension: status, logs, rerun and cancel for Roadrunner pipelines. |

## Two topologies

| | Proxmox LXC | K3s |
| --- | --- | --- |
| Server and engine | One container (`all-in-one`), or a server LXC plus engine VMs | Pods in the `roadrunner` namespace |
| Steps run as | Processes on the engine host (local backend) | Pods (Kubernetes backend) |
| Engine address | Unix socket `/run/dagger-engine/buildkitd.sock` | `tcp://dagger-engine.roadrunner.svc.cluster.local:1234` |
| Proxy | Caddy (`--with-caddy`) or your own | Traefik Ingress |
| Secrets | `/etc/roadrunner/secrets.env` | `Secret/roadrunner-secrets` |

## A push, end to end

1. GitHub sends a push webhook to the Woodpecker server (or the webhook host).
2. Woodpecker reads `.woodpecker/*.yaml` from the commit and queues the workflows.
3. An agent takes a workflow. Each step runs `ci-dagger`, which runs a ci-dagger function on the Dagger engine. Unchanged layers come from the cache.
4. Woodpecker writes a commit status per workflow. The console shows the pipeline with its logs and timing.
5. If the webhook was lost, `wp-reconciler` sees the push on GitHub within minutes and starts the pipeline.
6. On main, a deploy workflow runs `roadrunner-interlock`. It deploys only if no GitHub Actions deploy of the repository is queued or running and nobody deployed this commit or a newer one. It records the result as the `ci/failsafe-deploy` status.

## Next to GitHub Actions

A repository can keep its GitHub Actions workflows. Roadrunner runs the same checks as a second lane. The outage watcher samples GitHub's status and the repository's runs every minute. When GitHub Actions stops working, it turns on `ci_failsafe_deploy` for the repository so Roadrunner deploys. When GitHub Actions recovers, it turns it off again. The interlock makes sure the two lanes never deploy the same commit, and a newer deploy is never rolled back by an older one.

With `gh rr mode` or the console, an admin can also pin a repository to one lane.

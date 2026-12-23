# Roadrunner engine host

Runtime pieces for a Roadrunner engine host: the Dagger engines Woodpecker steps run
on, the `ci-dagger` entry point, and the reliability services that keep pipelines
from getting lost.

| Path | What it is |
| --- | --- |
| `ci-dagger` | Entry point for Woodpecker steps: runs a Dagger CI module on the local engine. |
| `ci-deploy-lock` | Cross-host deploy lock (ssh + flock), client and server in one script. |
| `ci-disk-prune` | Frees disk when usage crosses a threshold. |
| `render-engine-config` | Writes the engine.json an engine unit mounts, adding an optional registry mirror. |
| `wp-reconciler` | Gives every GitHub push and PR update a Woodpecker pipeline, even when its webhook was lost. Python 3 stdlib only. |
| `wp-ghost-sweeper/` | Finalizes workflows left running after their agent died (Go). |
| `config/` | Dagger engine configs and a sysctl drop-in. |
| `systemd/` | Unit templates. |
| `Dockerfile.tools` | Image with all of the above. Build from the repo root. |

## Layout on a host

- Repo checkout at `/opt/roadrunner`, compiled binaries in `/opt/roadrunner/bin`.
- Settings in `/etc/roadrunner/roadrunner.env`, secrets in `/etc/roadrunner/secrets.env` (mode 0600).
- A `roadrunner` system user and a `dagger` group for the engine sockets.
- `install -d -m 0555 /var/lib/roadrunner/ci-dagger-cwd` (root-owned, empty; see ci-dagger).

```sh
install -m 0644 engine/systemd/*.service engine/systemd/*.timer /etc/systemd/system/
install -m 0644 engine/config/90-ci-tcp-retries.conf /etc/sysctl.d/
cd engine/wp-ghost-sweeper && go build -o /opt/roadrunner/bin/wp-ghost-sweeper .
systemctl daemon-reload
systemctl enable --now dagger-engine woodpecker-agent@1 woodpecker-agent@2 ci-disk-prune.timer
```

## Settings

### ci-dagger

| Variable | Default | Meaning |
| --- | --- | --- |
| `CI_DAGGER_MODULE` | `github.com/exowatt-oss/ci-dagger@v0.18.0` | Module source. A leading `vX.Y.Z` argument replaces the version. |
| `CI_DAGGER_MIRROR` | unset | Bare git mirror of the module; resolves tags locally instead of from the forge. |
| `CI_DAGGER_MODROOT` | `/var/cache/roadrunner/ci-dagger` | Where mirrored tags are exported. |
| `_EXPERIMENTAL_DAGGER_RUNNER_HOST` | `unix:///run/dagger-engine/buildkitd.sock` | Engine to use. |
| `DAGGER_PR_ENGINE_SOCKET` | unset | Engine for `pull_request*` events. Fails closed when the socket is missing. |
| `CI_DAGGER_PR_SECRET_MAP` | unset | `rw=ro` path pairs swapped in the arguments of PR runs. |
| `ROADRUNNER_ALLOW_DAGGER_CLOUD` | `0` | `1` keeps `DAGGER_CLOUD_TOKEN`. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | OTLP trace export; off when unset. |
| `CI_DEPLOY_LOCK_HOST` | unset | Lock host for deploy calls (`--lock-held=true` or `CI_DEPLOY_LOCK_NAME`). |
| `CI_NPM_REGISTRY`, `CI_PYPI_INDEX` | unset | Passed as `--npm-registry` / `--pypi-index` to functions that take them. |
| `CI_DAGGER_NEUTRAL_CWD` | `/var/lib/roadrunner/ci-dagger-cwd` | Root-owned empty directory dagger runs from. |
| `CI_DAGGER_NORMALIZE_MTIME` | unset | `1` pins file mtimes outside a Woodpecker workspace too. |
| `CI_DAGGER_ENV_FILE` | `/etc/roadrunner/roadrunner.env` | Host defaults (CI_, DAGGER_, OTEL_, ROADRUNNER_ keys only). |

### ci-deploy-lock

`CI_DEPLOY_LOCK_HOST`, `CI_DEPLOY_LOCK_USER` (`roadrunner`), `CI_DEPLOY_LOCK_DIR`
(`/run/roadrunner-locks`), `CI_DEPLOY_LOCK_TIMEOUT` (`600`), `CI_DEPLOY_LOCK_MAX_HOLD`
(`7200`), `CI_DEPLOY_LOCK_SSH_KEY`, `CI_DEPLOY_LOCK_KNOWN_HOSTS`, `CI_DEPLOY_LOCK_PORT`.
On the lock host, the lock user's `authorized_keys` entry forces the server side:

```
restrict,command="/opt/roadrunner/engine/ci-deploy-lock serve" ssh-ed25519 AAAA... engine-1
```

### ci-disk-prune

`PRUNE_THRESHOLD_PCT` (`80`), `PRUNE_PATH` (`/`), `PRUNE_ALWAYS`, `WOODPECKER_WORK_DIR`
(`/var/lib/roadrunner/work`), `WORK_MAX_AGE_MIN` (`1440`), `DAGGER_ENGINE_SOCKETS`,
`JOURNAL_MAX_SIZE` (`2G`).

### Engines

`DAGGER_ENGINE_IMAGE` (`registry.dagger.io/engine:v0.21.10`), `DAGGER_ENGINE_IMAGE_ID`,
`DAGGER_ENGINE_CONFIG`, `DAGGER_ENGINE_STATE_DIR`, `DAGGER_ENGINE_EXTRA_ARGS`,
`DAGGER_PR_ENGINE_CONFIG`, `DAGGER_PR_ENGINE_STATE_DIR`, `DAGGER_PR_ENGINE_EXTRA_ARGS`,
`DAGGER_SOCKET_GROUP` (`dagger`), `CONTAINER_CLI` (`docker` or `nerdctl`).
Registry mirror, only when set: `CI_REGISTRY_MIRROR` (`{registry}` is replaced per
registry), `CI_REGISTRY_MIRROR_REGISTRIES` (`docker.io`), `CI_REGISTRY_MIRROR_HTTP`,
`CI_REGISTRY_MIRROR_INSECURE`, `CI_REGISTRY_MIRROR_CA`. `config/engine.mirror.example.json`
shows the resulting shape. Dagger rejects unknown keys in engine.json, so the configs
hold only keys Dagger documents.

### wp-reconciler

| Variable | Default | Meaning |
| --- | --- | --- |
| `WOODPECKER_URL` | `http://127.0.0.1:8000` | Woodpecker server. |
| `WOODPECKER_TOKEN` / `_FILE` | required | Woodpecker API token (admin lists every repo). |
| `GITHUB_TOKEN` / `_FILE` | | GitHub token; or `GITHUB_APP_ID` + `GITHUB_APP_KEY_FILE` (+ `GITHUB_APP_INSTALLATION_IDS`). |
| `GITHUB_API_URL` | `https://api.github.com` | GitHub API base. |
| `WOODPECKER_PUBLIC_WEBHOOK_URL` | unset | URL GitHub delivers to; picks the Woodpecker webhook. Unset: any `/api/hook` webhook. |
| `GITHUB_WEBHOOK_SECRET` / `_FILE` | unset | Signs injected payloads (`X-Hub-Signature-256`). |
| `RECONCILER_ROLE` | `primary` | `primary` or `secondary`. |
| `RECONCILER_TICK_S` | `60` | Seconds per tick. |
| `RECONCILER_STATE_DIR` | `/var/lib/roadrunner/reconciler` | State and metrics. |
| `RECONCILER_EXTRA_REPOS` | unset | `owner/name` list to watch beyond what the token lists. |
| `RECONCILER_PEER_METRICS_URL` | unset | Secondary only: the primary's metrics, for its heartbeat. |
| `RECONCILER_DIRECT_INJECT` | `1` | `0` skips direct injection. |

Ladder and limits: `RECONCILER_REDELIVER_AFTER`, `_DIRECT_AFTER`, `_MANUAL_AFTER`,
`_SECONDARY_DELAY`, `_SWEEP_INTERVAL`, `_MAX_ACTIONS_PER_TICK`, `_TICK_BUDGET`,
`_TEXTFILE_DIR`, `_DRY_RUN` (all prefixed `RECONCILER_`).

### wp-ghost-sweeper

`WOODPECKER_URL`, `WOODPECKER_GRPC_ADDR` (`127.0.0.1:9000`), `WOODPECKER_METRICS_URL`,
`WOODPECKER_TOKEN`, `WOODPECKER_AGENT_SECRET`, `WOODPECKER_DATABASE_DATASOURCE` (or the
`*_FILE` paths under `/etc/roadrunner`), `LOG_DIR`, `STATE_DIR`, `TEXTFILE_DIR`,
`DRY_RUN`, `MAX_PER_RUN`, `DB_FALLBACK` and the guard-rail seconds `MIN_AGE`,
`LOG_QUIET`, `CONFIRM_GAP`, `RESTART_SLACK`, `TIMEOUT_GRACE`.

## License

Apache-2.0. See `LICENSE` at the repository root.

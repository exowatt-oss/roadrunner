# Install on Proxmox LXC

This installs all of Roadrunner in one Debian 12 container on a Proxmox VE host: Postgres, the Woodpecker server and agents, the Dagger engine, the console, the webhook reconciler and the ghost sweeper. It takes about 15 minutes, most of it downloads and builds.

The same installer works in a VM or on a plain Debian 12/13 or Ubuntu 24.04 host. See [Without create-lxc.sh](#without-create-lxcsh).

## Requirements

- Proxmox VE 8 or newer, and root on the host.
- For the container: 4 cores, 8 GB of memory, 64 GB of disk. The Dagger cache uses most of the disk.
- Outbound internet from the container (Debian packages, GitHub releases, container images).
- A GitHub OAuth App. See [github-setup.md](github-setup.md).
- For HTTPS with `--with-caddy`: DNS records for the console and Woodpecker hostnames that point at the container, and ports 80 and 443 reachable from the internet. Otherwise put your own reverse proxy in front.

## 1. Configure

On the Proxmox host:

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env
nano .env
```

Fill the five required lines: `ROADRUNNER_HOST`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_ORG` and `ROADRUNNER_ADMIN`. Everything else is optional and documented in the file.

## 2. Create the container

```bash
./deploy/proxmox-lxc/create-lxc.sh --ip 192.0.2.50/24 --gw 192.0.2.1 --with-caddy
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--ctid` | next free id | Container id |
| `--hostname` | `roadrunner` | Container hostname |
| `--storage` | `local-lvm` | Storage for the root disk |
| `--template-storage` | `local` | Storage that holds templates |
| `--template` | newest `debian-12-standard` | Template file name |
| `--bridge` | `vmbr0` | Network bridge |
| `--ip` | `dhcp` | IPv4 address in CIDR form, or `dhcp` |
| `--gw` | none | Gateway, with a static `--ip` |
| `--cores` | 4 | CPU cores |
| `--memory` | 8192 | Memory in MB |
| `--disk` | 64 | Root disk in GB |
| `--role` | `all-in-one` | `all-in-one`, `server` or `engine` |
| `--agents` | 2 | Woodpecker agents |
| `--with-caddy` | off | Caddy with automatic TLS |
| `--privileged` | off | Privileged container |
| `--update` | off | Reinstall into an existing `--ctid` |

The script:

1. Downloads the Debian 12 template with `pveam` if it is missing.
2. Runs `pct create` with `--features nesting=1,keyctl=1,fuse=1` and starts the container.
3. Copies the repository to `/opt/roadrunner` and `.env` to `/etc/roadrunner/roadrunner.env`.
4. Runs `deploy/proxmox-lxc/install.sh` inside the container.

`install.sh` installs Postgres, Woodpecker v3.20.1, Docker, the Dagger engine v0.21.10, Go, Node 22 and uv. It builds the console and the Go tools, writes the systemd units and starts everything. Generated secrets go to `/etc/roadrunner/secrets.env`.

At the end it runs a self-check and prints the URLs.

## 3. Finish

1. Open the Woodpecker URL and sign in with GitHub as `ROADRUNNER_ADMIN`.
2. In Woodpecker, open your user settings and create a Personal access token. Put it in the container:

   ```bash
   pct enter <ctid>
   nano /etc/roadrunner/secrets.env      # WOODPECKER_TOKEN=...
   /opt/roadrunner/deploy/proxmox-lxc/install.sh
   ```

   The rerun starts the webhook reconciler and the ghost sweeper, which wait for this token.
3. In Woodpecker, enable a repository. Add `.woodpecker/ci.yaml` to it, starting from [examples/ci.yaml](../examples/ci.yaml), and push.
4. Open the console. The pipeline shows up within a minute.

## Without a reverse proxy

Without `--with-caddy` and without a proxy of your own, the console listens on port 8080 and Woodpecker on port 8000 of the container. Set `ROADRUNNER_HOST=192.0.2.50` (or a hostname that resolves to it) and leave `WOODPECKER_HOST` empty. Woodpecker is then at `http://192.0.2.50:8000`; use `http://192.0.2.50:8000/authorize` as the OAuth callback. GitHub must still reach Woodpecker for webhooks. On a private network, use `WEBHOOK_HOST` on a proxy that is reachable from the internet, or rely on the webhook reconciler, which polls GitHub every few minutes.

## Your own reverse proxy

Point the console hostname at port 8080, the Woodpecker hostname at port 8000, and the optional webhook hostname at port 8000 for `POST /api/hook` only. [deploy/proxmox-lxc/Caddyfile.tmpl](../deploy/proxmox-lxc/Caddyfile.tmpl) shows the rules. Woodpecker streams logs over server-sent events, so turn off response buffering for it.

## Split topology

For production, run the control plane in a small LXC and the builds on one or more VMs. See [deploy/proxmox-lxc/README.md](../deploy/proxmox-lxc/README.md#split-topology-server-lxc-and-engine-vm).

## Without create-lxc.sh

In any Debian 12/13 or Ubuntu 24.04 container, VM or host with systemd:

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env && nano .env
sudo ./deploy/proxmox-lxc/install.sh --with-caddy
```

An LXC needs `nesting=1,keyctl=1,fuse=1`. `install.sh` checks overlay mounts and cgroups before it installs the engine.

## Upgrade

On the Proxmox host:

```bash
cd roadrunner && git pull
./deploy/proxmox-lxc/create-lxc.sh --ctid <ctid> --update
```

Inside a VM or host, `git pull` and rerun `install.sh`. Every run keeps the secrets in `/etc/roadrunner/secrets.env` and the Dagger cache.

## Files and services

| Path | Contents |
| --- | --- |
| `/opt/roadrunner` | The repository, the built console and `bin/` with the Go tools |
| `/etc/roadrunner/roadrunner.env` | Your `.env` |
| `/etc/roadrunner/secrets.env` | Generated secrets and `WOODPECKER_TOKEN` (mode 0600) |
| `/etc/roadrunner/runtime.env` | Derived settings, rewritten on every run |
| `/etc/woodpecker/` | Woodpecker server settings |
| `/var/lib/roadrunner/dagger-engine` | Dagger engine cache |

| Unit | Role |
| --- | --- |
| `postgresql` | Databases `woodpecker` and `roadrunner` |
| `woodpecker-server` | UI and API on :8000, agent gRPC on :9000 |
| `woodpecker-agent@N` | Agents with the local backend |
| `dagger-engine`, `dagger-engine-pr` | Dagger engines for trusted and pull request builds |
| `roadrunner-console` | Console on :8080 |
| `roadrunner-watcher.timer`, `roadrunner-analytics.timer` | Outage watcher and analytics |
| `wp-reconciler` | Webhook reconciler |
| `wp-ghost-sweeper.timer`, `ci-disk-prune.timer` | Cleanup |
| `caddy` | With `--with-caddy` |

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `overlay mount test failed` | Nesting is off. On the host: `pct set <ctid> --features nesting=1,keyctl=1,fuse=1 && pct reboot <ctid>` |
| The Dagger engine does not start | `journalctl -u dagger-engine -n 100`. In an unprivileged container, try `--privileged` or a VM. |
| Sign-in fails with a redirect error | The OAuth App callback must equal the Woodpecker URL plus `/authorize`. |
| Pushes do not start pipelines | Repository settings in GitHub, Webhooks, Recent deliveries. GitHub must reach the webhook URL. |
| Caddy has no certificate | DNS must point at the container and ports 80 and 443 must be open. `journalctl -u caddy`. |
| The console shows no pipelines | `WOODPECKER_TOKEN` is missing from `/etc/roadrunner/secrets.env`. |

Logs for every unit: `journalctl -u <unit> -n 100`.

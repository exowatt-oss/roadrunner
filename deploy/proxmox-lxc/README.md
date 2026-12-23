# Roadrunner on Proxmox LXC

Two scripts:

- `create-lxc.sh` runs on the Proxmox VE host. It creates a Debian 12 container with nesting on, copies the repository into it and runs `install.sh` inside.
- `install.sh` runs inside any Debian 12/13 or Ubuntu 24.04 LXC, VM or host. It is safe to run again.

The full guide, with upgrades, backups and troubleshooting, is [docs/install-proxmox-lxc.md](../../docs/install-proxmox-lxc.md).

## Single-LXC quickstart

On the Proxmox host, as root:

```bash
git clone https://github.com/exowatt-oss/roadrunner.git && cd roadrunner
cp .env.example .env && nano .env      # the five required lines
./deploy/proxmox-lxc/create-lxc.sh --ip 192.0.2.50/24 --gw 192.0.2.1
```

Leave out `--ip` and `--gw` to use DHCP. Add `--with-caddy` for automatic TLS when the hostnames in `.env` resolve to the container and ports 80 and 443 reach it.

When it finishes it prints the console URL, the Woodpecker URL and two last steps:

1. Sign in to Woodpecker, create a personal access token and put it in `/etc/roadrunner/secrets.env` as `WOODPECKER_TOKEN=...`. Rerun `install.sh`.
2. Enable a repository in Woodpecker and add a `.woodpecker/ci.yaml` (start from [examples/ci.yaml](../../examples/ci.yaml)).

The default container has 4 cores, 8 GB of memory and a 64 GB disk. The Dagger cache lives on that disk, so give it more if you build large images.

## Split topology: server LXC and engine VM

For production, keep the control plane and the builds apart:

| Machine | Role | Runs |
| --- | --- | --- |
| LXC, 2 cores, 4 GB | `server` | Postgres, Woodpecker server, console, reconciler, ghost sweeper, Caddy |
| VM, 8+ cores, 16+ GB | `engine` | Dagger engine, Woodpecker agents, ci-dagger, interlock |

```bash
# Proxmox host: the server LXC
./deploy/proxmox-lxc/create-lxc.sh --role server --hostname rr-server --cores 2 --memory 4096 --disk 32 --with-caddy

# Engine VM (Debian 12 or Ubuntu 24.04), from a clone of the repository
sudo mkdir -p /etc/roadrunner
ssh root@192.0.2.50 grep ^WOODPECKER_AGENT_SECRET= /etc/roadrunner/secrets.env | sudo tee /etc/roadrunner/secrets.env
echo "WOODPECKER_SERVER=192.0.2.50:9000" >> .env
sudo ./deploy/proxmox-lxc/install.sh --role engine --agents 4
```

Here 192.0.2.50 is the server LXC. The engine needs only `WOODPECKER_SERVER` and the `WOODPECKER_AGENT_SECRET` line from the server's `secrets.env`. Port 9000 on the server must be reachable from the engine. Add more engines the same way.

## LXC nesting

The Dagger engine runs as a privileged container inside the LXC, so the LXC needs:

```
features: nesting=1,keyctl=1,fuse=1
```

`create-lxc.sh` sets this. For an existing container:

```bash
pct set <ctid> --features nesting=1,keyctl=1,fuse=1
pct reboot <ctid>
```

`install.sh` tests overlay mounts and cgroup access before it installs the engine and stops with this hint when they fail. If Docker still fails in an unprivileged container, recreate it with `--privileged` or use a VM for the engine.

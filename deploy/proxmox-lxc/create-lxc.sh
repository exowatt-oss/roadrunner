#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Create a Roadrunner LXC on a Proxmox VE host and install Roadrunner in it.
# Run it as root on the Proxmox host, from a clone of the repository:
#
#   cp .env.example .env && nano .env
#   ./deploy/proxmox-lxc/create-lxc.sh [options]
#
#   --ctid N            container id (default: next free id)
#   --hostname NAME     container hostname (default roadrunner)
#   --storage NAME      storage for the root disk (default local-lvm)
#   --template-storage  storage that holds templates (default local)
#   --template NAME     template file (default: newest debian-12-standard)
#   --bridge NAME       network bridge (default vmbr0)
#   --ip CIDR|dhcp      IPv4 address, e.g. 192.0.2.50/24 (default dhcp)
#   --gw ADDRESS        IPv4 gateway (with a static --ip)
#   --cores N           CPU cores (default 4)
#   --memory MB         memory in MB (default 8192)
#   --disk GB           root disk in GB (default 64)
#   --role ROLE         all-in-one (default), server or engine
#   --agents N          Woodpecker agents (engine roles, default 2)
#   --with-caddy        Caddy with automatic TLS in the container
#   --privileged        privileged container (only if Docker fails in an unprivileged one)
#   --update            reuse an existing --ctid: copy the repository again and rerun install.sh
set -euo pipefail

CTID=""
CT_HOSTNAME=roadrunner
STORAGE=local-lvm
TEMPLATE_STORAGE=local
TEMPLATE=""
BRIDGE=vmbr0
IP=dhcp
GW=""
CORES=4
MEMORY=8192
DISK=64
ROLE=all-in-one
AGENTS=""
WITH_CADDY=0
PRIVILEGED=0
UPDATE=0

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$REPO_DIR/.env"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }
usage() { sed -n '4,26p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  opt="$1"
  case "$opt" in
    --with-caddy) WITH_CADDY=1; shift; continue ;;
    --privileged) PRIVILEGED=1; shift; continue ;;
    --update) UPDATE=1; shift; continue ;;
    -h|--help) usage 0 ;;
  esac
  [[ $# -ge 2 ]] || die "$opt needs a value"
  case "$opt" in
    --ctid) CTID="$2" ;;
    --hostname) CT_HOSTNAME="$2" ;;
    --storage) STORAGE="$2" ;;
    --template-storage) TEMPLATE_STORAGE="$2" ;;
    --template) TEMPLATE="$2" ;;
    --bridge) BRIDGE="$2" ;;
    --ip) IP="$2" ;;
    --gw) GW="$2" ;;
    --cores) CORES="$2" ;;
    --memory) MEMORY="$2" ;;
    --disk) DISK="$2" ;;
    --role) ROLE="$2" ;;
    --agents) AGENTS="$2" ;;
    *) echo "unknown option: $opt" >&2; usage 2 ;;
  esac
  shift 2
done

[[ $EUID -eq 0 ]] || die "run as root on the Proxmox VE host"
command -v pct >/dev/null || die "pct not found; run this on a Proxmox VE host"
[[ -f "$ENV_FILE" ]] || die "no .env found. Run: cp .env.example .env, edit it, then run this again."
case "$ROLE" in all-in-one|server|engine) ;; *) die "--role must be all-in-one, server or engine" ;; esac

ct() { pct exec "$CTID" "--" "$@"; }

if [[ -z "$CTID" ]]; then
  [[ $UPDATE -eq 0 ]] || die "--update needs --ctid"
  CTID="$(pvesh get /cluster/nextid)"
fi

if pct status "$CTID" >/dev/null 2>&1; then
  [[ $UPDATE -eq 1 ]] || die "container $CTID already exists. Pass --update to reinstall into it, or pick another --ctid."
  log "updating container $CTID"
  pct status "$CTID" | grep -q running || pct start "$CTID"
else
  [[ $UPDATE -eq 0 ]] || die "container $CTID does not exist"

  # ---- Template ----
  if [[ -z "$TEMPLATE" ]]; then
    log "looking up the newest Debian 12 template"
    pveam update >/dev/null 2>&1 || true
    TEMPLATE="$(pveam available --section system | awk '$2 ~ /^debian-12-standard_/ {print $2}' | sort -V | tail -n 1)"
    [[ -n "$TEMPLATE" ]] || die "no debian-12-standard template found; pass --template"
  fi
  if ! pveam list "$TEMPLATE_STORAGE" | awk '{print $1}' | grep -q "/$TEMPLATE$"; then
    log "downloading $TEMPLATE"
    pveam download "$TEMPLATE_STORAGE" "$TEMPLATE"
  fi

  # ---- Container ----
  net="name=eth0,bridge=$BRIDGE,ip=$IP"
  if [[ -n "$GW" ]]; then net="$net,gw=$GW"; fi
  if [[ $PRIVILEGED -eq 1 ]]; then
    features="nesting=1,fuse=1"
    unprivileged=0
  else
    features="nesting=1,keyctl=1,fuse=1"
    unprivileged=1
  fi
  log "creating container $CTID ($CT_HOSTNAME, $CORES cores, ${MEMORY} MB, ${DISK} GB)"
  pct create "$CTID" "$TEMPLATE_STORAGE:vztmpl/$TEMPLATE" \
    --hostname "$CT_HOSTNAME" \
    --cores "$CORES" \
    --memory "$MEMORY" \
    --swap 1024 \
    --rootfs "$STORAGE:$DISK" \
    --net0 "$net" \
    --features "$features" \
    --unprivileged "$unprivileged" \
    --ostype debian \
    --onboot 1
  pct start "$CTID"
fi

# ---- Network ----
log "waiting for the network"
for i in $(seq 1 60); do
  ct sh -c 'getent hosts deb.debian.org >/dev/null' && break
  if [[ $i -eq 60 ]]; then die "container $CTID has no network after 60 s; check --bridge, --ip and --gw"; fi
  sleep 1
done

# ---- Repository and configuration ----
log "copying the repository into /opt/roadrunner"
bundle="$(mktemp --suffix=.tar.gz)"
trap 'rm -f "$bundle"' EXIT
tar -C "$REPO_DIR" \
  --exclude=./.env --exclude=node_modules --exclude=.venv --exclude=./deploy/k3s.generated \
  -czf "$bundle" .
pct push "$CTID" "$bundle" /root/roadrunner.tar.gz
ct sh -c 'mkdir -p /opt/roadrunner && tar -xzf /root/roadrunner.tar.gz -C /opt/roadrunner && rm -f /root/roadrunner.tar.gz'
ct mkdir -p /etc/roadrunner
pct push "$CTID" "$ENV_FILE" /etc/roadrunner/roadrunner.env --perms 0600

# The interlock app key path in .env is a path on this host: copy the key in and repoint it.
key_file="$(sed -n 's/^ROADRUNNER_INTERLOCK_APP_KEY_FILE=//p' "$ENV_FILE" | tail -n 1 | tr -d '"')"
if [[ -n "$key_file" ]]; then
  [[ -r "$key_file" ]] || die "cannot read ROADRUNNER_INTERLOCK_APP_KEY_FILE=$key_file on this host"
  pct push "$CTID" "$key_file" /etc/roadrunner/interlock-app.pem --perms 0600
  ct sed -i 's#^ROADRUNNER_INTERLOCK_APP_KEY_FILE=.*#ROADRUNNER_INTERLOCK_APP_KEY_FILE=/etc/roadrunner/interlock-app.pem#' /etc/roadrunner/roadrunner.env
fi

# ---- Install ----
args=(--role "$ROLE")
if [[ $WITH_CADDY -eq 1 ]]; then args+=(--with-caddy); fi
if [[ -n "$AGENTS" ]]; then args+=(--agents "$AGENTS"); fi
log "running install.sh ${args[*]} in container $CTID"
ct bash /opt/roadrunner/deploy/proxmox-lxc/install.sh "${args[@]}"

ip_addr="$(ct hostname -I | awk '{print $1}')"
echo
echo "Container $CTID is ready at $ip_addr."
echo "Shell:       pct enter $CTID"
echo "Update:      git pull && $0 --ctid $CTID --update"
if [[ "$ROLE" != engine ]]; then
  echo "The URLs and the two remaining steps are printed above."
  echo "Paste the Woodpecker token with: pct enter $CTID, then nano /etc/roadrunner/secrets.env"
fi

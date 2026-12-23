#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Roadrunner installer for a Proxmox LXC, a VM or a plain Linux host.
# Supported: Debian 12, Debian 13, Ubuntu 24.04 (amd64 or arm64), with systemd.
#
#   sudo ./deploy/proxmox-lxc/install.sh [options]
#
#   --role all-in-one   server and engine on this machine (default)
#   --role server       Woodpecker server, Postgres, console, reconciler, ghost sweeper
#   --role engine       Dagger engine, Woodpecker agents, ci-dagger, interlock
#   --with-caddy        Caddy in front: automatic TLS and the webhook-only host
#   --env-file PATH     configuration to install (default: .env next to the repo)
#   --agents N          Woodpecker agents on an engine (default 2)
#
# Safe to run again. A rerun upgrades in place and keeps every generated secret.
#
# Files it owns:
#   /opt/roadrunner                     the repository
#   /etc/roadrunner/roadrunner.env      your .env
#   /etc/roadrunner/secrets.env         generated secrets plus WOODPECKER_TOKEN (0600)
#   /etc/roadrunner/runtime.env         derived settings, rewritten on every run (0600)
#   /etc/woodpecker/*.env               Woodpecker server and agent settings
set -euo pipefail

ROLE=all-in-one
WITH_CADDY=0
ENV_SRC=""
AGENTS=""

INSTALL_DIR=/opt/roadrunner
ETC=/etc/roadrunner
ENV_FILE=$ETC/roadrunner.env
SECRETS_FILE=$ETC/secrets.env
RUNTIME_FILE=$ETC/runtime.env
TOOLS=/opt/roadrunner-tools
CACHE=/var/cache/roadrunner
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

usage() { sed -n '4,16p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role) ROLE="${2:?--role needs a value}"; shift 2 ;;
    --role=*) ROLE="${1#*=}"; shift ;;
    --with-caddy) WITH_CADDY=1; shift ;;
    --env-file) ENV_SRC="${2:?--env-file needs a path}"; shift 2 ;;
    --env-file=*) ENV_SRC="${1#*=}"; shift ;;
    --agents) AGENTS="${2:?--agents needs a number}"; shift 2 ;;
    --agents=*) AGENTS="${1#*=}"; shift ;;
    -h|--help) usage 0 ;;
    *) warn "unknown option: $1"; usage 2 ;;
  esac
done

case "$ROLE" in
  all-in-one|server|engine) ;;
  *) die "--role must be all-in-one, server or engine (got: $ROLE)" ;;
esac
is_server() { [[ "$ROLE" == all-in-one || "$ROLE" == server ]]; }
is_engine() { [[ "$ROLE" == all-in-one || "$ROLE" == engine ]]; }

# ---- Preflight ----------------------------------------------------------------------

[[ $EUID -eq 0 ]] || die "run as root (sudo $0 $*)"
command -v systemctl >/dev/null || die "systemd is required"
[[ -r /etc/os-release ]] || die "cannot read /etc/os-release"
# shellcheck disable=SC1091
. /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
  debian:12|debian:13|ubuntu:24.04) ;;
  debian:*|ubuntu:*) warn "untested release ${PRETTY_NAME:-$ID}; continuing" ;;
  *) die "unsupported OS ${PRETTY_NAME:-unknown}; use Debian 12/13 or Ubuntu 24.04" ;;
esac
case "$(uname -m)" in
  x86_64) ARCH=amd64; NODE_ARCH=x64 ;;
  aarch64|arm64) ARCH=arm64; NODE_ARCH=arm64 ;;
  *) die "unsupported CPU $(uname -m); use amd64 or arm64" ;;
esac
export DEBIAN_FRONTEND=noninteractive

# ---- Configuration ------------------------------------------------------------------

install -d -m 0755 "$ETC"
if [[ -n "$ENV_SRC" ]]; then
  [[ -r "$ENV_SRC" ]] || die "cannot read $ENV_SRC"
  if [[ "$(readlink -f "$ENV_SRC")" != "$(readlink -f "$ENV_FILE")" ]]; then
    install -m 0600 "$ENV_SRC" "$ENV_FILE"
  fi
elif [[ ! -f "$ENV_FILE" && -f "$REPO_DIR/.env" ]]; then
  install -m 0600 "$REPO_DIR/.env" "$ENV_FILE"
fi
[[ -f "$ENV_FILE" ]] || die "no configuration found. Run: cp .env.example .env, edit it, then run this again (or pass --env-file)."
chmod 0600 "$ENV_FILE"
touch "$SECRETS_FILE"
chmod 0600 "$SECRETS_FILE"

load_config() {
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  # shellcheck disable=SC1090
  . "$SECRETS_FILE"
  set +a
  if [[ -z "${ROADRUNNER_HOST:-}" ]]; then
    ROADRUNNER_HOST="$(hostname -I | awk '{print $1}')"
    HOST_FALLBACK=1
  fi
}
HOST_FALLBACK=0
load_config

WOODPECKER_VERSION="${WOODPECKER_VERSION:-3.20.1}"
WOODPECKER_VERSION="${WOODPECKER_VERSION#v}"
DAGGER_ENGINE_IMAGE="${DAGGER_ENGINE_IMAGE:-registry.dagger.io/engine:v0.21.10}"
DAGGER_VERSION="${DAGGER_ENGINE_IMAGE##*:v}"
CI_DAGGER_MODULE="${CI_DAGGER_MODULE:-github.com/exowatt-oss/ci-dagger@v0.18.0}"
AGENTS="${AGENTS:-${ROADRUNNER_AGENTS:-2}}"
[[ "$AGENTS" =~ ^[1-9][0-9]*$ ]] || die "--agents must be a positive number (got: $AGENTS)"

if is_server; then
  if [[ $HOST_FALLBACK -eq 1 ]]; then warn "ROADRUNNER_HOST is empty; using this machine's address $ROADRUNNER_HOST"; fi
  missing=()
  for v in GITHUB_CLIENT_ID GITHUB_CLIENT_SECRET GITHUB_ORG ROADRUNNER_ADMIN; do
    [[ -n "${!v:-}" ]] || missing+=("$v")
  done
  [[ ${#missing[@]} -eq 0 ]] || die "set these in $ENV_FILE: ${missing[*]} (see docs/github-setup.md)"
fi

# Caddy stays on for later runs once it was asked for.
if [[ $WITH_CADDY -eq 1 ]]; then
  touch "$ETC/.with-caddy"
elif [[ -f "$ETC/.with-caddy" ]]; then
  WITH_CADDY=1
fi

# ---- Helpers ------------------------------------------------------------------------

get_kv() { sed -n "s/^$2=//p" "$1" 2>/dev/null | tail -n 1; }
set_kv() {
  local file=$1 key=$2 value=$3
  if grep -q "^$key=" "$file"; then
    sed -i "s|^$key=.*|$key=$value|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >>"$file"
  fi
}
# A random secret, generated once and kept on every later run.
ensure_secret() {
  local key=$1 bytes=$2
  if [[ -z "$(get_kv "$SECRETS_FILE" "$key")" ]]; then
    set_kv "$SECRETS_FILE" "$key" "$(openssl rand -hex "$bytes")"
    log "generated $key"
  fi
}
as_postgres() { runuser -u postgres "--" "$@"; }
apt_install() {
  local need=()
  for p in "$@"; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
  if [[ ${#need[@]} -eq 0 ]]; then return 0; fi
  if [[ ! -f /var/lib/apt/periodic/roadrunner-updated ]] || find /var/lib/apt/periodic/roadrunner-updated -mmin +60 | grep -q .; then
    apt-get update -q
    install -d /var/lib/apt/periodic
    touch /var/lib/apt/periodic/roadrunner-updated
  fi
  apt-get install -y -q --no-install-recommends "${need[@]}"
}
unit_exists() { [[ -f "$INSTALL_DIR/engine/systemd/$1" ]]; }
enable_unit() {
  local unit=$1
  if systemctl cat "$unit" >/dev/null 2>&1; then
    systemctl enable "$unit" >/dev/null 2>&1 || true
    systemctl restart "$unit" || warn "$unit did not start; see: journalctl -u $unit"
  else
    warn "unit $unit not found; skipped"
  fi
}

# ---- Base packages and repository ---------------------------------------------------

log "installing base packages"
apt_install ca-certificates curl git jq rsync openssl python3 xz-utils tar gzip procps iproute2

if [[ "$REPO_DIR" != "$INSTALL_DIR" ]]; then
  log "copying the repository to $INSTALL_DIR"
  install -d -m 0755 "$INSTALL_DIR"
  rsync -a --delete \
    --exclude .env --exclude /bin/ --exclude 'node_modules/' --exclude '.venv/' --exclude 'deploy/k3s.generated/' \
    "$REPO_DIR/" "$INSTALL_DIR/"
fi
chmod 0755 "$INSTALL_DIR"
install -d -m 0755 "$TOOLS" "$CACHE" "$INSTALL_DIR/bin"

getent group dagger >/dev/null || groupadd --system dagger
getent group woodpecker >/dev/null || groupadd --system woodpecker
getent passwd woodpecker >/dev/null || useradd --system --gid woodpecker --home-dir /var/lib/woodpecker --shell /usr/sbin/nologin woodpecker
getent passwd roadrunner >/dev/null || useradd --system --user-group --home-dir /var/lib/roadrunner --shell /usr/sbin/nologin roadrunner
usermod -aG dagger roadrunner
install -d -m 0755 -o roadrunner -g roadrunner /var/lib/roadrunner
install -d -m 0750 -o woodpecker -g woodpecker /var/lib/woodpecker

# ---- Secrets ------------------------------------------------------------------------

if is_server; then
  ensure_secret POSTGRES_PASSWORD 24
  ensure_secret WOODPECKER_AGENT_SECRET 32
  ensure_secret WOODPECKER_GRPC_SECRET 32
  ensure_secret WOODPECKER_ENCRYPTION_RAW_KEY 16
fi
if ! grep -q 'WOODPECKER_TOKEN' "$SECRETS_FILE"; then
  {
    echo "# Woodpecker personal access token for the console, reconciler and ghost sweeper."
    echo "# Woodpecker UI: your avatar, then Personal access token. Paste it below without the #."
    echo "# WOODPECKER_TOKEN="
  } >>"$SECRETS_FILE"
fi
load_config
if is_engine && [[ -z "${WOODPECKER_AGENT_SECRET:-}" ]]; then
  die "WOODPECKER_AGENT_SECRET is missing. Copy that line from the server's /etc/roadrunner/secrets.env into $SECRETS_FILE first."
fi

# ---- Derived settings -----------------------------------------------------------------

if is_server; then
  if [[ $WITH_CADDY -eq 1 ]]; then
    WP_HOST="${WOODPECKER_HOST:-woodpecker.$ROADRUNNER_HOST}"
    CONSOLE_URL="https://$ROADRUNNER_HOST"
    WP_PUBLIC_URL="${WOODPECKER_PUBLIC_URL:-https://$WP_HOST}"
  else
    WP_HOST="${WOODPECKER_HOST:-}"
    CONSOLE_URL="http://$ROADRUNNER_HOST:8080"
    if [[ -n "${WOODPECKER_PUBLIC_URL:-}" ]]; then
      WP_PUBLIC_URL="$WOODPECKER_PUBLIC_URL"
    elif [[ -n "$WP_HOST" ]]; then
      WP_PUBLIC_URL="https://$WP_HOST"
    else
      WP_PUBLIC_URL="http://$ROADRUNNER_HOST:8000"
    fi
  fi
  WP_DSN="${WOODPECKER_DATABASE_DATASOURCE:-postgres://woodpecker:${POSTGRES_PASSWORD}@127.0.0.1:5432/woodpecker?sslmode=disable}"
  RR_DSN="${DATABASE_URL:-postgresql://roadrunner:${POSTGRES_PASSWORD}@127.0.0.1:5432/roadrunner}"
  HOOK_HOST="${WEBHOOK_HOST:-${WP_PUBLIC_URL#*://}}"
  HOOK_HOST="${HOOK_HOST%%/*}"

  umask 077
  {
    echo "# Written by deploy/proxmox-lxc/install.sh on every run. Edit roadrunner.env instead."
    echo "DATABASE_URL=$RR_DSN"
    echo "WOODPECKER_DATABASE_DATASOURCE=$WP_DSN"
    echo "WOODPECKER_URL=http://127.0.0.1:8000"
    echo "WOODPECKER_PUBLIC_URL=$WP_PUBLIC_URL"
    echo "ROADRUNNER_ORG=$GITHUB_ORG"
    echo "RR_API_ORGS=$GITHUB_ORG"
    echo "ROADRUNNER_ADMIN_LOGINS=$ROADRUNNER_ADMIN"
    echo "ROADRUNNER_HOOK_HOST=$HOOK_HOST"
    if [[ -n "${ROADRUNNER_GITHUB_TOKEN:-}" ]]; then echo "GITHUB_TOKEN=$ROADRUNNER_GITHUB_TOKEN"; fi
    if [[ -n "${ROADRUNNER_INTERLOCK_APP_ID:-}" ]]; then
      echo "FAILSAFE_APP_ID=$ROADRUNNER_INTERLOCK_APP_ID"
      if [[ -r "${ROADRUNNER_INTERLOCK_APP_KEY_FILE:-}" ]]; then
        echo "FAILSAFE_APP_KEY_B64=$(base64 -w0 <"$ROADRUNNER_INTERLOCK_APP_KEY_FILE")"
      fi
    fi
    if [[ -n "${SLACK_BOT_TOKEN:-}" && -n "${SLACK_ALERT_CHANNEL:-}" ]]; then
      echo "SLACK_ENABLED=true"
      echo "SLACK_DRY_RUN=false"
    fi
    echo "TEXTFILE_DIR=/var/lib/roadrunner/textfile"
    if [[ $WITH_CADDY -eq 1 ]]; then
      echo "ROADRUNNER_CONSOLE_HOST=127.0.0.1"
    else
      echo "ROADRUNNER_CONSOLE_HOST=0.0.0.0"
    fi
  } >"$RUNTIME_FILE"
  umask 022
  install -d -m 0755 /var/lib/roadrunner/textfile
fi

# ---- Server: Postgres ---------------------------------------------------------------

install_postgres() {
  if [[ -n "${DATABASE_URL:-}" && -n "${WOODPECKER_DATABASE_DATASOURCE:-}" ]]; then
    log "external Postgres configured; skipping the local install"
    return
  fi
  log "installing PostgreSQL"
  apt_install postgresql
  systemctl enable --now postgresql >/dev/null
  for i in $(seq 1 30); do as_postgres pg_isready -q && break; sleep 1; done
  local db
  for db in woodpecker roadrunner; do
    as_postgres psql -q -v ON_ERROR_STOP=1 <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$db') THEN
    CREATE ROLE $db LOGIN;
  END IF;
END \$\$;
ALTER ROLE $db WITH LOGIN PASSWORD '$POSTGRES_PASSWORD';
SELECT 'CREATE DATABASE $db OWNER $db' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '$db')\gexec
SQL
  done
}

# ---- Woodpecker binaries -------------------------------------------------------------

install_woodpecker() {
  local part=$1 bin=/usr/local/bin/woodpecker-$1
  if [[ -x "$bin" ]] && "$bin" --version 2>/dev/null | grep -q "$WOODPECKER_VERSION"; then
    return
  fi
  log "installing Woodpecker $part $WOODPECKER_VERSION"
  local base="https://github.com/woodpecker-ci/woodpecker/releases/download/v$WOODPECKER_VERSION"
  local tmp
  tmp="$(mktemp -d)"
  if [[ "$ARCH" == amd64 ]]; then
    curl -fsSL -o "$tmp/wp.deb" "$base/woodpecker-${part}_${WOODPECKER_VERSION}_amd64.deb"
    dpkg -i "$tmp/wp.deb" >/dev/null
  else
    curl -fsSL "$base/woodpecker-${part}_linux_${ARCH}.tar.gz" | tar -xz -C "$tmp"
    install -m 0755 "$tmp/woodpecker-$part" "$bin"
  fi
  rm -rf "$tmp"
}

configure_woodpecker_server() {
  local open="${WOODPECKER_OPEN:-true}" orgs=""
  # A personal account is no organization: then only the admin may sign in.
  if [[ "$GITHUB_ORG" == "$ROADRUNNER_ADMIN" ]]; then
    open="${WOODPECKER_OPEN:-false}"
  else
    orgs="$GITHUB_ORG"
  fi
  install -d -m 0755 /etc/woodpecker
  install -d -m 0750 -o woodpecker -g woodpecker /var/lib/woodpecker/logs
  umask 077
  {
    echo "# Written by deploy/proxmox-lxc/install.sh. Edit /etc/roadrunner/roadrunner.env and rerun it."
    echo "WOODPECKER_HOST=$WP_PUBLIC_URL"
    echo "WOODPECKER_SERVER_ADDR=:8000"
    echo "WOODPECKER_GRPC_ADDR=:9000"
    echo "WOODPECKER_METRICS_SERVER_ADDR=127.0.0.1:9001"
    echo "WOODPECKER_GITHUB=true"
    echo "WOODPECKER_GITHUB_CLIENT=$GITHUB_CLIENT_ID"
    echo "WOODPECKER_GITHUB_SECRET=$GITHUB_CLIENT_SECRET"
    echo "WOODPECKER_ADMIN=$ROADRUNNER_ADMIN"
    echo "WOODPECKER_OPEN=$open"
    if [[ -n "$orgs" ]]; then echo "WOODPECKER_ORGS=$orgs"; fi
    echo "WOODPECKER_DATABASE_DRIVER=postgres"
    echo "WOODPECKER_DATABASE_DATASOURCE=$WP_DSN"
    echo "WOODPECKER_AGENT_SECRET=$WOODPECKER_AGENT_SECRET"
    echo "WOODPECKER_GRPC_SECRET=$WOODPECKER_GRPC_SECRET"
    echo "WOODPECKER_ENCRYPTION_KEY=$WOODPECKER_ENCRYPTION_RAW_KEY"
    echo "WOODPECKER_LOG_STORE=file"
    echo "WOODPECKER_LOG_STORE_FILE_PATH=/var/lib/woodpecker/logs"
    echo "WOODPECKER_ENVIRONMENT=CI_DAGGER_MODULE:$CI_DAGGER_MODULE"
    if [[ -n "${WEBHOOK_HOST:-}" ]]; then echo "WOODPECKER_EXPERT_WEBHOOK_HOST=https://$WEBHOOK_HOST"; fi
  } >/etc/woodpecker/woodpecker-server.env
  umask 022
  chown root:woodpecker /etc/woodpecker/woodpecker-server.env
  chmod 0640 /etc/woodpecker/woodpecker-server.env
}

# ---- Toolchains (only what the build needs) -------------------------------------------

ensure_go() {
  export PATH="/usr/local/go/bin:$PATH" GOTOOLCHAIN=auto GOPATH="$CACHE/go" GOCACHE="$CACHE/go-build" CGO_ENABLED=0
  command -v go >/dev/null && return
  log "installing Go"
  local ver
  ver="$(curl -fsSL 'https://go.dev/VERSION?m=text' | head -n 1)"
  curl -fsSL "https://go.dev/dl/${ver}.linux-${ARCH}.tar.gz" | tar -xz -C /usr/local
}

ensure_node() {
  if command -v node >/dev/null && [[ "$(node -p 'process.versions.node.split(".")[0]')" -ge 20 ]]; then
    return
  fi
  log "installing Node.js 22"
  local base=https://nodejs.org/dist/latest-v22.x file
  file="$(curl -fsSL "$base/SHASUMS256.txt" | awk -v s="linux-${NODE_ARCH}.tar.xz" '$2 ~ s"$" {print $2; exit}')"
  [[ -n "$file" ]] || die "could not find a Node.js 22 build for linux-$NODE_ARCH"
  rm -rf "$TOOLS/node" && install -d "$TOOLS/node"
  curl -fsSL "$base/$file" | tar -xJ -C "$TOOLS/node" --strip-components=1
  ln -sf "$TOOLS/node/bin/node" /usr/local/bin/node
  ln -sf "$TOOLS/node/bin/npm" /usr/local/bin/npm
  ln -sf "$TOOLS/node/bin/npx" /usr/local/bin/npx
}

ensure_uv() {
  export UV_PYTHON_INSTALL_DIR="$TOOLS/python" UV_CACHE_DIR="$CACHE/uv"
  command -v uv >/dev/null && return
  log "installing uv"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 INSTALLER_NO_MODIFY_PATH=1 sh >/dev/null
}

build_interlock() {
  ensure_go
  log "building roadrunner-interlock"
  (cd "$INSTALL_DIR/interlock" && go build -trimpath -o "$INSTALL_DIR/bin/roadrunner-interlock" ./cmd/roadrunner-interlock)
  ln -sf "$INSTALL_DIR/bin/roadrunner-interlock" /usr/local/bin/roadrunner-interlock
}

# ---- Server: console, reconciler, ghost sweeper ----------------------------------------

install_console() {
  ensure_uv
  ensure_node
  log "building the console frontend"
  (
    cd "$INSTALL_DIR/console/frontend"
    if [[ -f package-lock.json ]]; then
      npm ci --no-audit --no-fund --loglevel=error
    else
      npm install --no-audit --no-fund --loglevel=error
    fi
    npm run build --silent
  )
  log "installing the console backend (Python 3.13)"
  (cd "$INSTALL_DIR/console/backend" && { uv sync --frozen --no-dev --python 3.13 || uv sync --no-dev --python 3.13; })
  chmod -R a+rX "$TOOLS/python" "$INSTALL_DIR/console" 2>/dev/null || true
}

install_server_tools() {
  ensure_go
  log "building wp-ghost-sweeper"
  (cd "$INSTALL_DIR/engine/wp-ghost-sweeper" && go build -trimpath -o "$INSTALL_DIR/bin/wp-ghost-sweeper" .)
  ln -sf "$INSTALL_DIR/bin/wp-ghost-sweeper" /usr/local/bin/wp-ghost-sweeper
  ln -sf "$INSTALL_DIR/engine/wp-reconciler" /usr/local/bin/wp-reconciler
}

# Every Roadrunner unit reads the same three files, in this order.
write_dropins() {
  local unit dir
  for unit in "$@"; do
    dir="/etc/systemd/system/$unit.d"
    install -d "$dir"
    cat >"$dir/10-roadrunner-env.conf" <<EOF
# Written by deploy/proxmox-lxc/install.sh.
[Service]
EnvironmentFile=-$ENV_FILE
EnvironmentFile=-$SECRETS_FILE
EnvironmentFile=-$RUNTIME_FILE
Environment=RECONCILER_CONFIG=$ENV_FILE $SECRETS_FILE $RUNTIME_FILE
EOF
  done
}

install_units() {
  local f
  for f in "$INSTALL_DIR"/engine/systemd/*.service "$INSTALL_DIR"/engine/systemd/*.timer; do
    [[ -e "$f" ]] || continue
    install -m 0644 "$f" "/etc/systemd/system/$(basename "$f")"
  done
}

# ---- Engine: container runtime, Dagger, agents -------------------------------------------

check_nesting() {
  local virt
  virt="$(systemd-detect-virt -c 2>/dev/null || true)"
  [[ "$virt" == lxc ]] || return 0
  log "LXC detected; checking nesting"
  local problems=() t
  t="$(mktemp -d)"
  mkdir -p "$t/l" "$t/u" "$t/w" "$t/m"
  if mount -t overlay overlay -o "lowerdir=$t/l,upperdir=$t/u,workdir=$t/w" "$t/m" 2>/dev/null; then
    umount "$t/m"
  else
    problems+=("overlay mounts are refused")
  fi
  rm -rf "$t"
  grep -q ' /sys/fs/cgroup .*rw' /proc/self/mounts || problems+=("/sys/fs/cgroup is read-only")
  [[ -e /dev/fuse ]] || warn "/dev/fuse is missing. Not required, but add fuse=1 to the container features if image builds need it."
  if [[ ${#problems[@]} -gt 0 ]]; then
    cat >&2 <<EOF

This LXC cannot run the Dagger engine: ${problems[*]}.
On the Proxmox host, enable nesting and restart the container:

    pct set <ctid> --features nesting=1,keyctl=1,fuse=1
    pct reboot <ctid>

Then run this installer again. A VM works too and avoids LXC limits entirely.
EOF
    exit 1
  fi
}

install_engine() {
  check_nesting
  log "installing the container runtime and Dagger $DAGGER_VERSION"
  apt_install docker.io
  systemctl enable --now docker >/dev/null
  if ! command -v dagger >/dev/null || ! dagger version 2>/dev/null | grep -q "v$DAGGER_VERSION"; then
    curl -fsSL https://dl.dagger.io/dagger/install.sh | DAGGER_VERSION="$DAGGER_VERSION" BIN_DIR=/usr/local/bin sh >/dev/null
  fi

  local tool
  for tool in ci-dagger ci-deploy-lock ci-disk-prune render-engine-config; do
    if [[ -e "$INSTALL_DIR/engine/$tool" ]]; then ln -sf "$INSTALL_DIR/engine/$tool" "/usr/local/bin/$tool"; fi
  done
  if [[ -f "$INSTALL_DIR/engine/config/90-ci-tcp-retries.conf" ]]; then
    install -m 0644 "$INSTALL_DIR/engine/config/90-ci-tcp-retries.conf" /etc/sysctl.d/90-ci-tcp-retries.conf
    sysctl -q -p /etc/sysctl.d/90-ci-tcp-retries.conf 2>/dev/null || warn "could not apply tcp_retries2 here; set it on the host"
  fi
  install -d -m 0750 -o roadrunner -g roadrunner /var/lib/roadrunner/work
  install -d -m 0555 /var/lib/roadrunner/ci-dagger-cwd

  install_woodpecker agent
  # The packaged single-agent unit is replaced by woodpecker-agent@N.
  systemctl disable --now woodpecker-agent.service >/dev/null 2>&1 || true

  local server="${WOODPECKER_SERVER:-127.0.0.1:9000}" pr_socket="" i
  unit_exists dagger-engine-pr.service && pr_socket=/run/dagger-engine-pr/buildkitd.sock
  umask 077
  # woodpecker-agent@N reads roadrunner.env, secrets.env (WOODPECKER_AGENT_SECRET), then this file.
  for i in $(seq 1 "$AGENTS"); do
    {
      echo "# Written by deploy/proxmox-lxc/install.sh."
      echo "WOODPECKER_SERVER=$server"
      echo "WOODPECKER_GRPC_SECURE=false"
      echo "WOODPECKER_MAX_WORKFLOWS=2"
      echo "WOODPECKER_HEALTHCHECK_ADDR=127.0.0.1:$((3000 + i))"
      echo "_EXPERIMENTAL_DAGGER_RUNNER_HOST=unix:///run/dagger-engine/buildkitd.sock"
      if [[ -n "$pr_socket" ]]; then echo "DAGGER_PR_ENGINE_SOCKET=$pr_socket"; fi
      echo "CI_DAGGER_MODULE=$CI_DAGGER_MODULE"
      echo "DO_NOT_TRACK=1"
      if [[ -n "${OTEL_EXPORTER_OTLP_ENDPOINT:-}" ]]; then echo "OTEL_EXPORTER_OTLP_ENDPOINT=$OTEL_EXPORTER_OTLP_ENDPOINT"; fi
    } >"$ETC/agent-$i.env"
  done
  umask 022
  # Agents above the requested count are stopped.
  local unit n
  for unit in $(systemctl list-units --all --plain --no-legend 'woodpecker-agent@*.service' | awk '{print $1}'); do
    n="${unit#woodpecker-agent@}"; n="${n%.service}"
    if [[ "$n" =~ ^[0-9]+$ && "$n" -gt "$AGENTS" ]]; then
      systemctl disable --now "$unit" >/dev/null 2>&1 || true
    fi
  done
}

# ---- Caddy ----------------------------------------------------------------------------

install_caddy() {
  log "installing Caddy"
  apt_install caddy
  local tmpl="$INSTALL_DIR/deploy/proxmox-lxc/Caddyfile.tmpl" out
  out="$(sed -e "s|@ROADRUNNER_HOST@|$ROADRUNNER_HOST|g" \
             -e "s|@WOODPECKER_HOST@|$WP_HOST|g" \
             -e "s|@WEBHOOK_HOST@|${WEBHOOK_HOST:-}|g" "$tmpl")"
  if [[ -z "${WEBHOOK_HOST:-}" ]]; then
    out="$(printf '%s\n' "$out" | sed '/^# BEGIN webhook/,/^# END webhook/d')"
  fi
  printf '%s\n' "$out" >/etc/caddy/Caddyfile
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || die "the rendered /etc/caddy/Caddyfile is invalid"
  systemctl enable caddy >/dev/null 2>&1 || true
  systemctl reload caddy 2>/dev/null || systemctl restart caddy
}

# ---- Run ------------------------------------------------------------------------------

install_units
if is_server; then
  install_postgres
  install_woodpecker server
  configure_woodpecker_server
  install_console
  install_server_tools
fi
if is_engine; then
  install_engine
fi
build_interlock

write_dropins roadrunner-console.service roadrunner-watcher.service roadrunner-analytics.service \
  wp-reconciler.service wp-ghost-sweeper.service
systemctl daemon-reload

if is_server; then
  log "starting server services"
  enable_unit woodpecker-server.service
  enable_unit roadrunner-console.service
  for t in roadrunner-watcher.timer roadrunner-analytics.timer; do enable_unit "$t"; done
  if [[ -n "${WOODPECKER_TOKEN:-}" ]]; then
    enable_unit wp-ghost-sweeper.timer
  else
    log "wp-ghost-sweeper waits for WOODPECKER_TOKEN"
  fi
  if [[ -n "${WOODPECKER_TOKEN:-}" && -n "${GITHUB_TOKEN:-${ROADRUNNER_GITHUB_TOKEN:-}}" ]]; then
    enable_unit wp-reconciler.service
  else
    log "wp-reconciler waits for WOODPECKER_TOKEN and ROADRUNNER_GITHUB_TOKEN"
  fi
  if [[ $WITH_CADDY -eq 1 ]]; then install_caddy; fi
fi
if is_engine; then
  log "starting engine services"
  enable_unit dagger-engine.service
  unit_exists dagger-engine-pr.service && enable_unit dagger-engine-pr.service
  enable_unit ci-disk-prune.timer
  for i in $(seq 1 "$AGENTS"); do enable_unit "woodpecker-agent@$i.service"; done
fi

# ---- Self-check -------------------------------------------------------------------------

log "self-check"
ok=0 bad=0
check() {
  local name=$1; shift
  if "$@" >/dev/null 2>&1; then
    printf '  \033[32mok\033[0m    %s\n' "$name"; ok=$((ok + 1))
  else
    printf '  \033[31mFAIL\033[0m  %s\n' "$name"; bad=$((bad + 1))
  fi
}
retry() { local i; for i in $(seq 1 30); do "$@" && return 0; sleep 2; done; return 1; }
if is_server; then
  check "woodpecker-server" retry curl -fsS http://127.0.0.1:8000/healthz
  check "roadrunner-console /api/health" retry curl -fsS http://127.0.0.1:8080/api/health
fi
if is_engine; then
  check "dagger-engine" retry test -S /run/dagger-engine/buildkitd.sock
  check "woodpecker-agent@1" retry systemctl is-active --quiet woodpecker-agent@1.service
fi

echo
if is_server; then
  echo "Console:     $CONSOLE_URL"
  echo "Woodpecker:  $WP_PUBLIC_URL"
  if [[ -n "${WEBHOOK_HOST:-}" ]]; then echo "Webhooks:    https://$WEBHOOK_HOST/api/hook"; fi
  echo
  echo "Next:"
  echo "  1. Sign in to Woodpecker, copy your Personal access token into WOODPECKER_TOKEN in $SECRETS_FILE, then rerun this installer."
  echo "  2. Enable a repository in Woodpecker and add .woodpecker/ci.yaml from $INSTALL_DIR/examples/ci.yaml."
fi
if [[ "$ROLE" == engine ]]; then
  echo "Engine ready with $AGENTS agents connected to ${WOODPECKER_SERVER:-127.0.0.1:9000}."
fi
if [[ $bad -gt 0 ]]; then
  echo
  warn "$bad check(s) failed. Logs: journalctl -u <unit> -n 100"
  exit 1
fi

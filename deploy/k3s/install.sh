#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Install or upgrade Roadrunner on K3s from a clone of the repository:
#
#   cp .env.example .env && $EDITOR .env
#   ./deploy/k3s/install.sh [options]
#
#   --env-file PATH     configuration (default: .env at the repository root)
#   --skip-build        use images that are already imported or pushed
#   --manifests-only    write the overlay to deploy/k3s.generated and render it, touch nothing
#
# Images: with IMAGE_REGISTRY empty, it builds roadrunner-console:local and
# roadrunner-tools:local with nerdctl, buildah or docker and imports them into K3s
# (run it on the K3s server node). With IMAGE_REGISTRY set, it builds and pushes there.
#
# Safe to run again. Generated secrets in Secret/roadrunner-secrets are kept.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
GEN_DIR="$REPO_DIR/deploy/k3s.generated"
ENV_FILE="$REPO_DIR/.env"
NS=roadrunner
SKIP_BUILD=0
MANIFESTS_ONLY=0

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }
usage() { sed -n '4,17p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) ENV_FILE="${2:?--env-file needs a path}"; shift 2 ;;
    --env-file=*) ENV_FILE="${1#*=}"; shift ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    --manifests-only) MANIFESTS_ONLY=1; SKIP_BUILD=1; shift ;;
    -h|--help) usage 0 ;;
    *) warn "unknown option: $1"; usage 2 ;;
  esac
done

# ---- kubectl --------------------------------------------------------------------------

if command -v kubectl >/dev/null; then
  KUBECTL=(kubectl)
elif command -v k3s >/dev/null; then
  KUBECTL=(k3s kubectl)
else
  die "kubectl not found. Install it, or run this on the K3s server node."
fi
k() { "${KUBECTL[@]}" "$@"; }

if [[ $MANIFESTS_ONLY -eq 0 ]]; then
  k version --request-timeout=10s >/dev/null 2>&1 \
    || die "cannot reach the cluster with ${KUBECTL[*]}. Check KUBECONFIG (K3s: /etc/rancher/k3s/k3s.yaml)."
fi

# ---- Configuration --------------------------------------------------------------------

[[ -f "$ENV_FILE" ]] || die "no $ENV_FILE. Run: cp .env.example .env, edit it, then run this again."
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

missing=()
for v in ROADRUNNER_HOST GITHUB_CLIENT_ID GITHUB_CLIENT_SECRET GITHUB_ORG ROADRUNNER_ADMIN; do
  [[ -n "${!v:-}" ]] || missing+=("$v")
done
[[ ${#missing[@]} -eq 0 ]] || die "set these in $ENV_FILE: ${missing[*]} (see docs/github-setup.md)"

CI_DAGGER_MODULE="${CI_DAGGER_MODULE:-github.com/exowatt-oss/ci-dagger@v0.18.0}"
DAGGER_VERSION="${DAGGER_ENGINE_IMAGE:-registry.dagger.io/engine:v0.21.10}"
DAGGER_VERSION="${DAGGER_VERSION##*:v}"
WP_HOST="${WOODPECKER_HOST:-woodpecker.$ROADRUNNER_HOST}"
if [[ -n "${CERT_MANAGER_ISSUER:-}" ]]; then SCHEME="${PUBLIC_SCHEME:-https}"; else SCHEME="${PUBLIC_SCHEME:-http}"; fi
CONSOLE_URL="$SCHEME://$ROADRUNNER_HOST"
WP_PUBLIC_URL="$SCHEME://$WP_HOST"
HOOK_HOST="${WEBHOOK_HOST:-$WP_HOST}"
RUNNER_HOST="tcp://dagger-engine.$NS.svc.cluster.local:1234"

TAG="${IMAGE_TAG:-}"
if [[ -z "$TAG" ]]; then
  if [[ -n "${IMAGE_REGISTRY:-}" ]]; then
    TAG="$(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo latest)"
  else
    TAG=local
  fi
fi
if [[ -n "${IMAGE_REGISTRY:-}" ]]; then
  CONSOLE_IMAGE="${IMAGE_REGISTRY%/}/roadrunner-console:$TAG"
  TOOLS_IMAGE="${IMAGE_REGISTRY%/}/roadrunner-tools:$TAG"
else
  CONSOLE_IMAGE="roadrunner-console:$TAG"
  TOOLS_IMAGE="roadrunner-tools:$TAG"
fi

WORK="$(mktemp -d)"
chmod 0700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

# Keys that hold secrets go to Secret/roadrunner-secrets, never to a ConfigMap.
is_secret_key() {
  case "$1" in
    *SECRET*|*TOKEN*|*PASSWORD*|*_KEY|*_KEY_B64|DATABASE_URL|*DATASOURCE) return 0 ;;
    *) return 1 ;;
  esac
}

# ---- Secret ---------------------------------------------------------------------------

# One file per key under $WORK/secret (works with the bash 3 that macOS ships).
SDIR="$WORK/secret"
mkdir -p "$SDIR"
sget() { if [[ -f "$SDIR/$1" ]]; then cat "$SDIR/$1"; fi; }
sset() { printf '%s' "$2" >"$SDIR/$1"; }

if [[ $MANIFESTS_ONLY -eq 0 ]]; then
  log "reading Secret/roadrunner-secrets"
  k get namespace "$NS" >/dev/null 2>&1 || k create namespace "$NS" >/dev/null
  if k -n "$NS" get secret roadrunner-secrets >/dev/null 2>&1; then
    while IFS='=' read -r key b64; do
      [[ -n "$key" ]] || continue
      printf '%s' "$b64" | base64 --decode >"$SDIR/$key"
    done < <(k -n "$NS" get secret roadrunner-secrets \
      -o go-template='{{range $k, $v := .data}}{{$k}}={{$v}}{{"\n"}}{{end}}')
  fi

  keep_or_generate() {
    local key=$1 bytes=$2
    if [[ -z "$(sget "$key")" ]]; then
      sset "$key" "$(openssl rand -hex "$bytes")"
      log "generated $key"
    fi
  }
  keep_or_generate POSTGRES_PASSWORD 24
  keep_or_generate WOODPECKER_AGENT_SECRET 32
  keep_or_generate WOODPECKER_GRPC_SECRET 32
  keep_or_generate WOODPECKER_ENCRYPTION_RAW_KEY 16

  # Values from .env win; an empty .env value keeps what the Secret already has.
  for key in GITHUB_CLIENT_SECRET ROADRUNNER_GITHUB_TOKEN WOODPECKER_TOKEN SLACK_BOT_TOKEN; do
    if [[ -n "${!key:-}" ]]; then sset "$key" "${!key}"; fi
  done
  if [[ -n "${ROADRUNNER_INTERLOCK_APP_KEY_FILE:-}" ]]; then
    [[ -r "$ROADRUNNER_INTERLOCK_APP_KEY_FILE" ]] || die "cannot read ROADRUNNER_INTERLOCK_APP_KEY_FILE=$ROADRUNNER_INTERLOCK_APP_KEY_FILE"
    sset FAILSAFE_APP_KEY_B64 "$(base64 <"$ROADRUNNER_INTERLOCK_APP_KEY_FILE" | tr -d '\n')"
  fi
  pw="$(sget POSTGRES_PASSWORD)"
  sset DATABASE_URL "${DATABASE_URL:-postgresql://roadrunner:$pw@postgres.$NS.svc.cluster.local:5432/roadrunner}"
  sset WOODPECKER_DATABASE_DATASOURCE "${WOODPECKER_DATABASE_DATASOURCE:-postgres://woodpecker:$pw@postgres.$NS.svc.cluster.local:5432/woodpecker?sslmode=disable}"

  : >"$WORK/secrets.env"
  for f in "$SDIR"/*; do
    if [[ -s "$f" ]]; then printf '%s=%s\n' "$(basename "$f")" "$(cat "$f")" >>"$WORK/secrets.env"; fi
  done
  k -n "$NS" create secret generic roadrunner-secrets --from-env-file="$WORK/secrets.env" \
    --dry-run=client -o yaml | k apply -f - >/dev/null
  log "Secret/roadrunner-secrets is up to date"
  if command -v sha256sum >/dev/null; then
    SECRETS_SUM="$(sha256sum <"$WORK/secrets.env" | cut -c1-16)"
  else
    SECRETS_SUM="$(shasum -a 256 <"$WORK/secrets.env" | cut -c1-16)"
  fi
else
  SECRETS_SUM=manual
fi

# ---- ConfigMap from .env ----------------------------------------------------------------

open="${WOODPECKER_OPEN:-true}" orgs="$GITHUB_ORG"
# A personal account is no organization: then only the admin may sign in.
if [[ "$GITHUB_ORG" == "$ROADRUNNER_ADMIN" ]]; then open="${WOODPECKER_OPEN:-false}"; orgs=""; fi

mkdir -p "$GEN_DIR"
{
  echo "# Written by deploy/k3s/install.sh from .env. Secrets are not in this file."
  while IFS= read -r key; do
    case "$key" in
      WOODPECKER_HOST|WOODPECKER_SERVER|ROADRUNNER_AGENTS|IMAGE_*|CERT_MANAGER_ISSUER|STORAGE_CLASS|PUBLIC_SCHEME) continue ;;
    esac
    is_secret_key "$key" && continue
    if [[ -n "${!key:-}" ]]; then printf '%s=%s\n' "$key" "${!key}"; fi
  done < <(sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' "$ENV_FILE" | sort -u)
  echo "WOODPECKER_HOST=$WP_PUBLIC_URL"
  echo "WOODPECKER_PUBLIC_URL=$WP_PUBLIC_URL"
  echo "WOODPECKER_GITHUB_CLIENT=$GITHUB_CLIENT_ID"
  echo "WOODPECKER_ADMIN=$ROADRUNNER_ADMIN"
  echo "WOODPECKER_OPEN=$open"
  if [[ -n "$orgs" ]]; then echo "WOODPECKER_ORGS=$orgs"; fi
  if [[ -n "${WEBHOOK_HOST:-}" ]]; then echo "WOODPECKER_EXPERT_WEBHOOK_HOST=$SCHEME://$WEBHOOK_HOST"; fi
  echo "WOODPECKER_ENVIRONMENT=_EXPERIMENTAL_DAGGER_RUNNER_HOST:$RUNNER_HOST,CI_DAGGER_MODULE:$CI_DAGGER_MODULE"
  echo "ROADRUNNER_ORG=$GITHUB_ORG"
  echo "RR_API_ORGS=$GITHUB_ORG"
  echo "ROADRUNNER_ADMIN_LOGINS=$ROADRUNNER_ADMIN"
  echo "ROADRUNNER_HOOK_HOST=$HOOK_HOST"
  echo "ROADRUNNER_CONSOLE_HOST=0.0.0.0"
  echo "ROADRUNNER_CONSOLE_PORT=8080"
  if [[ -n "${ROADRUNNER_INTERLOCK_APP_ID:-}" ]]; then echo "FAILSAFE_APP_ID=$ROADRUNNER_INTERLOCK_APP_ID"; fi
  if [[ -n "${SLACK_BOT_TOKEN:-}" && -n "${SLACK_ALERT_CHANNEL:-}" ]]; then
    echo "SLACK_ENABLED=true"
    echo "SLACK_DRY_RUN=false"
  fi
} >"$GEN_DIR/roadrunner-env.env"

# ---- Images -----------------------------------------------------------------------------

# build_image DOCKERFILE IMAGE [TARBALL]: build from the repository root, then save to TARBALL if given.
build_image() {
  local dockerfile=$1 image=$2 out=${3:-}
  case "$BUILDER" in
    nerdctl) nerdctl build -f "$dockerfile" -t "$image" "$REPO_DIR" ;;
    buildah) buildah bud -f "$dockerfile" -t "$image" "$REPO_DIR" ;;
    docker) docker build -f "$dockerfile" -t "$image" "$REPO_DIR" ;;
  esac
  [[ -n "$out" ]] || return 0
  case "$BUILDER" in
    nerdctl) nerdctl save -o "$out" "$image" ;;
    buildah) buildah push "$image" "docker-archive:$out:$image" ;;
    docker) docker save -o "$out" "$image" ;;
  esac
}
push_image() {
  case "$BUILDER" in
    nerdctl) nerdctl push "$1" ;;
    buildah) buildah push "$1" ;;
    docker) docker push "$1" ;;
  esac
}
import_image() {
  if [[ $EUID -eq 0 ]]; then k3s ctr images import "$1"; else sudo k3s ctr images import "$1"; fi
}

if [[ $SKIP_BUILD -eq 0 ]]; then
  BUILDER=""
  for b in nerdctl buildah docker; do
    if command -v "$b" >/dev/null; then BUILDER=$b; break; fi
  done
  [[ -n "$BUILDER" ]] || die "no image builder found. Install nerdctl, buildah or docker, or build elsewhere and pass --skip-build."
  if [[ -n "${IMAGE_REGISTRY:-}" ]]; then
    log "building and pushing $CONSOLE_IMAGE and $TOOLS_IMAGE with $BUILDER"
    build_image "$REPO_DIR/console/Dockerfile" "$CONSOLE_IMAGE"
    build_image "$REPO_DIR/engine/Dockerfile.tools" "$TOOLS_IMAGE"
    push_image "$CONSOLE_IMAGE"
    push_image "$TOOLS_IMAGE"
  else
    command -v k3s >/dev/null || die "importing local images needs the k3s binary. Run this on the K3s server node, or set IMAGE_REGISTRY."
    log "building $CONSOLE_IMAGE and $TOOLS_IMAGE with $BUILDER"
    build_image "$REPO_DIR/console/Dockerfile" "$CONSOLE_IMAGE" "$WORK/console.tar"
    build_image "$REPO_DIR/engine/Dockerfile.tools" "$TOOLS_IMAGE" "$WORK/tools.tar"
    log "importing images into K3s"
    import_image "$WORK/console.tar"
    import_image "$WORK/tools.tar"
  fi
fi

# ---- Overlay ----------------------------------------------------------------------------

log "writing $GEN_DIR/kustomization.yaml"
tls_patch() {
  local name=$1 host=$2
  [[ -n "${CERT_MANAGER_ISSUER:-}" ]] || return 0
  cat <<EOF
  - target: {kind: Ingress, name: $name}
    patch: |-
      - op: add
        path: /metadata/annotations
        value:
          cert-manager.io/cluster-issuer: "$CERT_MANAGER_ISSUER"
      - op: add
        path: /spec/tls
        value:
          - hosts: ["$host"]
            secretName: $name-tls
EOF
}
host_patch() {
  cat <<EOF
  - target: {kind: Ingress, name: $1}
    patch: |-
      - op: replace
        path: /spec/rules/0/host
        value: "$2"
EOF
}
storage_patch() {
  [[ -n "${STORAGE_CLASS:-}" ]] || return 0
  local kind name path
  while read -r kind name path; do
    cat <<EOF
  - target: {kind: $kind, name: $name}
    patch: |-
      - op: add
        path: $path
        value: "$STORAGE_CLASS"
EOF
  done <<'LIST'
PersistentVolumeClaim woodpecker-server-data /spec/storageClassName
PersistentVolumeClaim ghost-sweeper-state /spec/storageClassName
StatefulSet postgres /spec/volumeClaimTemplates/0/spec/storageClassName
StatefulSet dagger-engine /spec/volumeClaimTemplates/0/spec/storageClassName
LIST
  cat <<EOF
  - target: {kind: Deployment, name: woodpecker-agent}
    patch: |-
      - op: add
        path: /spec/template/spec/containers/0/env/-
        value: {name: WOODPECKER_BACKEND_K8S_STORAGE_CLASS, value: "$STORAGE_CLASS"}
EOF
}

{
  echo "# Written by deploy/k3s/install.sh. Rerun the installer instead of editing this file."
  echo "apiVersion: kustomize.config.k8s.io/v1beta1"
  echo "kind: Kustomization"
  echo "resources:"
  echo "  - ../k3s"
  echo "configMapGenerator:"
  echo "  - name: roadrunner-env"
  echo "    namespace: $NS"
  echo "    envs:"
  echo "      - roadrunner-env.env"
  echo "images:"
  echo "  - name: roadrunner-console"
  echo "    newName: ${CONSOLE_IMAGE%:*}"
  echo "    newTag: \"${CONSOLE_IMAGE##*:}\""
  echo "  - name: roadrunner-tools"
  echo "    newName: ${TOOLS_IMAGE%:*}"
  echo "    newTag: \"${TOOLS_IMAGE##*:}\""
  echo "replicas:"
  echo "  - name: woodpecker-agent"
  echo "    count: ${ROADRUNNER_AGENTS:-2}"
  echo "  - name: wp-reconciler"
  if [[ -n "$(sget WOODPECKER_TOKEN)" && -n "$(sget ROADRUNNER_GITHUB_TOKEN)" ]] || [[ $MANIFESTS_ONLY -eq 1 ]]; then
    echo "    count: 1"
  else
    echo "    count: 0"
  fi
  echo "patches:"
  host_patch roadrunner-console "$ROADRUNNER_HOST"
  host_patch woodpecker "$WP_HOST"
  tls_patch roadrunner-console "$ROADRUNNER_HOST"
  tls_patch woodpecker "$WP_HOST"
  if [[ -n "${WEBHOOK_HOST:-}" ]]; then
    host_patch woodpecker-webhook "$WEBHOOK_HOST"
    tls_patch woodpecker-webhook "$WEBHOOK_HOST"
  else
    cat <<EOF
  - patch: |-
      \$patch: delete
      apiVersion: networking.k8s.io/v1
      kind: Ingress
      metadata:
        name: woodpecker-webhook
EOF
  fi
  if [[ -z "$(sget WOODPECKER_TOKEN)" && $MANIFESTS_ONLY -eq 0 ]]; then
    cat <<EOF
  - target: {kind: CronJob, name: wp-ghost-sweeper}
    patch: |-
      - op: add
        path: /spec/suspend
        value: true
EOF
  fi
  cat <<EOF
  - target: {kind: Deployment}
    patch: |-
      - op: add
        path: /spec/template/metadata/annotations
        value:
          roadrunner/secrets-checksum: "$SECRETS_SUM"
EOF
  if [[ -n "${DAGGER_ENGINE_IMAGE:-}" ]]; then
    cat <<EOF
  - target: {kind: StatefulSet, name: dagger-engine}
    patch: |-
      - op: replace
        path: /spec/template/spec/containers/0/image
        value: "$DAGGER_ENGINE_IMAGE"
EOF
  fi
  if [[ -n "${WOODPECKER_VERSION:-}" ]]; then
    local_v="v${WOODPECKER_VERSION#v}"
    cat <<EOF
  - target: {kind: Deployment, name: woodpecker-server}
    patch: |-
      - op: replace
        path: /spec/template/spec/containers/0/image
        value: "woodpeckerci/woodpecker-server:$local_v"
  - target: {kind: Deployment, name: woodpecker-agent}
    patch: |-
      - op: replace
        path: /spec/template/spec/containers/0/image
        value: "woodpeckerci/woodpecker-agent:$local_v"
EOF
  fi
  storage_patch
} >"$GEN_DIR/kustomization.yaml"

if [[ $MANIFESTS_ONLY -eq 1 ]]; then
  k kustomize "$GEN_DIR" >"$GEN_DIR/roadrunner.yaml"
  log "rendered $GEN_DIR/roadrunner.yaml"
  echo "Create Secret/roadrunner-secrets yourself (keys: docs/install-k3s.md), then apply it with your GitOps tool."
  exit 0
fi

# ---- Apply ------------------------------------------------------------------------------

log "applying manifests"
k apply -k "$GEN_DIR" >/dev/null

log "waiting for rollouts"
for r in statefulset/postgres deployment/woodpecker-server statefulset/dagger-engine deployment/roadrunner-console deployment/woodpecker-agent; do
  k -n "$NS" rollout status "$r" --timeout=10m || die "$r did not become ready. Check: kubectl -n $NS describe $r"
done

echo
echo "Console:     $CONSOLE_URL"
echo "Woodpecker:  $WP_PUBLIC_URL"
if [[ -n "${WEBHOOK_HOST:-}" ]]; then echo "Webhooks:    $SCHEME://$WEBHOOK_HOST/api/hook"; fi
echo "OAuth callback for your GitHub OAuth App: $WP_PUBLIC_URL/authorize"
echo
echo "Verify:"
echo "  kubectl -n $NS get pods"
echo "  kubectl -n $NS port-forward svc/roadrunner-console 8080:8080   # then open http://localhost:8080/api/health"
echo
if [[ -z "$(sget WOODPECKER_TOKEN)" ]]; then
  echo "Next:"
  echo "  1. Sign in to Woodpecker, create a Personal access token, set WOODPECKER_TOKEN in .env and run this again."
  echo "  2. Enable a repository in Woodpecker and add .woodpecker/ci.yaml from examples/ci.yaml."
fi

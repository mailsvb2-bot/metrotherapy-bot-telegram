#!/usr/bin/env bash
set -Eeuo pipefail

REPO_URL="${REPO_URL:-https://github.com/mailsvb2-bot/metrotherapy-bot-telegram}"
RUNNER_NAME="${RUNNER_NAME:-metrotherapy-ci-01}"
RUNNER_LABELS="${RUNNER_LABELS:-metrotherapy-ci,metrotherapy-prod-147-45-146-112}"
EXPECTED_PUBLIC_IPV4="${EXPECTED_PUBLIC_IPV4:-147.45.146.112}"
RUNNER_VERSION="${RUNNER_VERSION:-2.337.0}"
RUNNER_SHA256="${RUNNER_SHA256:-70920811a4f8ad4328818682bca5c6469c1c942fab52448868071d0063816613}"
RUNNER_USER="${RUNNER_USER:-metrotherapy-runner}"
RUNNER_HOME="${RUNNER_HOME:-/var/lib/metrotherapy-runner}"
RUNNER_DIR="${RUNNER_DIR:-/opt/github-runner/actions-runner}"
IDENTITY_FILE="${IDENTITY_FILE:-/etc/metrotherapy/ci-runner-identity.env}"
SERVICE_NAME="${SERVICE_NAME:-actions.runner.mailsvb2-bot-metrotherapy-bot-telegram.metrotherapy-ci-01.service}"

fail() {
  echo "CI_RUNNER_INSTALL_FAILED $*" >&2
  exit 1
}

[ "$(id -u)" -eq 0 ] || fail "run as root"
for cmd in curl tar sha256sum systemctl useradd runuser ip awk grep install; do
  command -v "$cmd" >/dev/null 2>&1 || fail "missing command=$cmd"
done

case "$EXPECTED_PUBLIC_IPV4" in
  ''|*[!0-9.]*) fail "invalid EXPECTED_PUBLIC_IPV4=$EXPECTED_PUBLIC_IPV4" ;;
esac

local_ipv4s="$(ip -4 -o addr show scope global 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' || true)"
public_ipv4=""
if ! printf '%s\n' "$local_ipv4s" | grep -Fxq "$EXPECTED_PUBLIC_IPV4"; then
  public_ipv4="$(curl -4 -fsS --max-time 10 https://api.ipify.org || true)"
  [ "$public_ipv4" = "$EXPECTED_PUBLIC_IPV4" ] || {
    fail "wrong host expected_ipv4=$EXPECTED_PUBLIC_IPV4 local_ipv4s=${local_ipv4s//$'\n'/,} public_ipv4=${public_ipv4:-unknown}"
  }
fi

if [ -z "${GITHUB_RUNNER_TOKEN:-}" ]; then
  if [ -t 0 ]; then
    read -r -s -p "GitHub runner registration token: " GITHUB_RUNNER_TOKEN
    echo
    export GITHUB_RUNNER_TOKEN
  else
    fail "GITHUB_RUNNER_TOKEN is required"
  fi
fi
[ -n "$GITHUB_RUNNER_TOKEN" ] || fail "empty GITHUB_RUNNER_TOKEN"

if ! id -u "$RUNNER_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "$RUNNER_HOME" --shell /bin/bash "$RUNNER_USER"
fi

if [ -e "$RUNNER_DIR/.runner" ]; then
  if [ "${ALLOW_RECONFIGURE:-0}" != "1" ]; then
    fail "runner already configured at $RUNNER_DIR; set ALLOW_RECONFIGURE=1 only after auditing it"
  fi
  (
    cd "$RUNNER_DIR"
    ./svc.sh stop || true
    ./svc.sh uninstall || true
  )
  rm -rf "$RUNNER_DIR"
fi

mkdir -p "$RUNNER_DIR"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
archive="$tmp/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz"
url="https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz"

echo "Downloading GitHub Actions runner v$RUNNER_VERSION"
curl -fL --retry 3 --connect-timeout 15 "$url" -o "$archive"
actual_sha="$(sha256sum "$archive" | awk '{print $1}')"
[ "$actual_sha" = "$RUNNER_SHA256" ] || fail "runner checksum mismatch expected=$RUNNER_SHA256 actual=$actual_sha"

tar -xzf "$archive" -C "$RUNNER_DIR"
chown -R "$RUNNER_USER:$RUNNER_USER" "$RUNNER_DIR" "$RUNNER_HOME"

if [ -x "$RUNNER_DIR/bin/installdependencies.sh" ]; then
  "$RUNNER_DIR/bin/installdependencies.sh"
fi

runuser -u "$RUNNER_USER" -- env \
  GITHUB_RUNNER_TOKEN="$GITHUB_RUNNER_TOKEN" \
  REPO_URL="$REPO_URL" \
  RUNNER_NAME="$RUNNER_NAME" \
  RUNNER_LABELS="$RUNNER_LABELS" \
  RUNNER_DIR="$RUNNER_DIR" \
  bash -lc '
    set -Eeuo pipefail
    cd "$RUNNER_DIR"
    ./config.sh --unattended --replace \
      --url "$REPO_URL" \
      --token "$GITHUB_RUNNER_TOKEN" \
      --name "$RUNNER_NAME" \
      --labels "$RUNNER_LABELS" \
      --work "_work"
  '
unset GITHUB_RUNNER_TOKEN

(
  cd "$RUNNER_DIR"
  ./svc.sh install "$RUNNER_USER"
  ./svc.sh start
)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="$SERVICE_NAME" "$SCRIPT_DIR/install_ci_runner_resource_guard.sh"

install -d -m 0755 "$(dirname "$IDENTITY_FILE")"
cat >"$IDENTITY_FILE" <<EOF_ID
METROTHERAPY_RUNNER_HOST_ID=prod-147-45-146-112
EXPECTED_PUBLIC_IPV4=$EXPECTED_PUBLIC_IPV4
RUNNER_NAME=$RUNNER_NAME
RUNNER_LABELS=$RUNNER_LABELS
SERVICE_NAME=$SERVICE_NAME
REPO_URL=$REPO_URL
EOF_ID
chmod 0644 "$IDENTITY_FILE"

systemctl is-active --quiet "$SERVICE_NAME" || fail "service is not active: $SERVICE_NAME"

echo "CI_RUNNER_INSTALL_OK host_id=prod-147-45-146-112 ipv4=$EXPECTED_PUBLIC_IPV4 runner=$RUNNER_NAME service=$SERVICE_NAME"

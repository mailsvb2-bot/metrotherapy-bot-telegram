#!/usr/bin/env bash
set -Eeuo pipefail

IDENTITY_FILE="${IDENTITY_FILE:-/etc/metrotherapy/ci-runner-identity.env}"
EXPECTED_HOST_ID="${EXPECTED_HOST_ID:-prod-147-45-146-112}"
EXPECTED_PUBLIC_IPV4="${EXPECTED_PUBLIC_IPV4:-147.45.146.112}"
EXPECTED_RUNNER_NAME="${EXPECTED_RUNNER_NAME:-metrotherapy-ci-01}"
REQUIRED_LABEL="${REQUIRED_LABEL:-metrotherapy-prod-147-45-146-112}"

fail() {
  echo "CI_RUNNER_IDENTITY_FAILED $*" >&2
  exit 1
}

[ -f "$IDENTITY_FILE" ] || fail "identity file missing: $IDENTITY_FILE"
# shellcheck disable=SC1090
. "$IDENTITY_FILE"

[ "${METROTHERAPY_RUNNER_HOST_ID:-}" = "$EXPECTED_HOST_ID" ] || fail "host_id=${METROTHERAPY_RUNNER_HOST_ID:-missing}"
[ "${EXPECTED_PUBLIC_IPV4:-}" = "147.45.146.112" ] || fail "identity ipv4=${EXPECTED_PUBLIC_IPV4:-missing}"
[ "${RUNNER_NAME:-}" = "$EXPECTED_RUNNER_NAME" ] || fail "runner_name=${RUNNER_NAME:-missing}"
case ",${RUNNER_LABELS:-}," in
  *",$REQUIRED_LABEL,"*) ;;
  *) fail "required label missing: $REQUIRED_LABEL" ;;
esac
[ -n "${SERVICE_NAME:-}" ] || fail "service name missing"

systemctl is-active --quiet "$SERVICE_NAME" || fail "service inactive: $SERVICE_NAME"

echo "CI_RUNNER_IDENTITY_OK host_id=$EXPECTED_HOST_ID ipv4=147.45.146.112 runner=$EXPECTED_RUNNER_NAME"

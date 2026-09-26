#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_DIR="${1:-${APP_DIR:-/root/metrotherapy}}"
TIMEOUT_BIN="${TIMEOUT_BIN:-/usr/bin/timeout}"
GIT_NETWORK_TIMEOUT_SECONDS="${GIT_NETWORK_TIMEOUT_SECONDS:-180}"

case "$GIT_NETWORK_TIMEOUT_SECONDS" in
  ''|*[!0-9]*)
    echo "REMOTE_TOPOLOGY_FAILED invalid timeout" >&2
    exit 2
    ;;
esac
[ "$GIT_NETWORK_TIMEOUT_SECONDS" -gt 0 ] || exit 2
[ -x "$TIMEOUT_BIN" ] || { echo "REMOTE_TOPOLOGY_FAILED timeout utility missing" >&2; exit 3; }

main_ref="$($TIMEOUT_BIN --signal=TERM --kill-after=10s "$GIT_NETWORK_TIMEOUT_SECONDS" \
  git -C "$SOURCE_DIR" ls-remote --heads origin refs/heads/main)"
main_count="$(printf '%s\n' "$main_ref" | sed '/^$/d' | wc -l | tr -d ' ')"
main_sha="$(printf '%s\n' "$main_ref" | awk 'NR == 1 {print $1}')"
main_name="$(printf '%s\n' "$main_ref" | awk 'NR == 1 {print $2}')"

case "$main_sha" in
  ''|*[!0-9a-f]*)
    echo "REMOTE_TOPOLOGY_FAILED invalid origin/main sha" >&2
    exit 4
    ;;
esac
if [ "$main_count" != "1" ] || [ "${#main_sha}" -ne 40 ] || [ "$main_name" != "refs/heads/main" ]; then
  echo "REMOTE_TOPOLOGY_FAILED expected=origin/main count=$main_count ref=$main_name" >&2
  exit 4
fi

echo "REMOTE_TOPOLOGY_OK origin_main=$main_sha"

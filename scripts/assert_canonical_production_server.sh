#!/usr/bin/env bash
set -Eeuo pipefail

EXPECTED_IPV4="147.45.146.112"

fail() {
  echo "CANONICAL_SERVER_CHECK_FAILED $*" >&2
  exit 1
}

command -v ip >/dev/null 2>&1 || fail "missing ip command"

found="$(
  ip -4 -o addr show scope global 2>/dev/null \
    | awk '{split($4,a,"/"); print a[1]}' \
    | grep -Fx "$EXPECTED_IPV4" \
    || true
)"

if [ "$found" != "$EXPECTED_IPV4" ]; then
  actual="$(ip -4 -o addr show scope global 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' | paste -sd, - || true)"
  fail "Metrotherapy production is allowed only on IPv4=$EXPECTED_IPV4 actual=${actual:-none}"
fi

echo "CANONICAL_SERVER_CHECK_OK project=Metrotherapy ipv4=$EXPECTED_IPV4"

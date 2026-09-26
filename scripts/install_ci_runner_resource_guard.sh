#!/usr/bin/env bash
set -Eeuo pipefail

SERVICE_NAME="${SERVICE_NAME:-actions.runner.mailsvb2-bot-metrotherapy-bot-telegram.metrotherapy-ci-01.service}"
CPU_WEIGHT="${CI_RUNNER_CPU_WEIGHT:-20}"
IO_WEIGHT="${CI_RUNNER_IO_WEIGHT:-20}"
SYSTEMCTL="${SYSTEMCTL:-/usr/bin/systemctl}"

validate_weight() {
  local name="$1"
  local value="$2"
  case "$value" in
    ''|*[!0-9]*)
      echo "CI_RUNNER_RESOURCE_GUARD_FAILED invalid ${name}=${value}" >&2
      exit 2
      ;;
  esac
  if [ "$value" -lt 1 ] || [ "$value" -gt 10000 ]; then
    echo "CI_RUNNER_RESOURCE_GUARD_FAILED out_of_range ${name}=${value}" >&2
    exit 3
  fi
}

validate_weight "CPUWeight" "$CPU_WEIGHT"
validate_weight "IOWeight" "$IO_WEIGHT"

"$SYSTEMCTL" set-property "$SERVICE_NAME"   "CPUWeight=$CPU_WEIGHT"   "IOWeight=$IO_WEIGHT"

actual_cpu="$("$SYSTEMCTL" show "$SERVICE_NAME" -p CPUWeight --value)"
actual_io="$("$SYSTEMCTL" show "$SERVICE_NAME" -p IOWeight --value)"

if [ "$actual_cpu" != "$CPU_WEIGHT" ] || [ "$actual_io" != "$IO_WEIGHT" ]; then
  echo "CI_RUNNER_RESOURCE_GUARD_FAILED verify cpu=$actual_cpu io=$actual_io" >&2
  exit 4
fi

echo "CI_RUNNER_RESOURCE_GUARD_OK service=$SERVICE_NAME cpu_weight=$actual_cpu io_weight=$actual_io"

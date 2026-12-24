#!/usr/bin/env bash
# Keep isolated synthetic databases and pytest files inside the runner-owned
# temporary directory. The Actions runner owns its lifecycle across jobs.
set -euo pipefail
umask 077

: "${RUNNER_TEMP:?RUNNER_TEMP required}" "${GITHUB_ENV:?GITHUB_ENV required}"
: "${GITHUB_RUN_ID:?GITHUB_RUN_ID required}" "${GITHUB_RUN_ATTEMPT:?GITHUB_RUN_ATTEMPT required}" "${GITHUB_JOB:?GITHUB_JOB required}"
if [[ $RUNNER_TEMP != /* || ! -d $RUNNER_TEMP ||
      $RUNNER_TEMP == *$'\n'* || $RUNNER_TEMP == *$'\r'* ||
      ! $GITHUB_RUN_ID =~ ^[0-9]+$ || ! $GITHUB_RUN_ATTEMPT =~ ^[0-9]+$ ||
      ! $GITHUB_JOB =~ ^[a-zA-Z0-9_-]+$ ||
      $GITHUB_ENV != /* || ! -f $GITHUB_ENV ]]; then
    echo "CI job temporary storage context invalid" >&2
    exit 2
fi
root="$(mktemp -d -- "$RUNNER_TEMP/metrotherapy-ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT-$GITHUB_JOB-XXXXXXXX")"
mkdir -m 700 -- "$root/pytest" "$root/data"
printf 'TMPDIR=%s\nMETRO_DATA_DIR=%s\n' "$root/pytest" "$root/data" >> "$GITHUB_ENV"
echo "CI job synthetic storage bound to runner lifecycle"

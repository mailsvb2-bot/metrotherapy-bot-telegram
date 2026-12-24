#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CANONICAL_SERVER_GUARD="$SOURCE_DIR/scripts/assert_canonical_production_server.sh"
ENV_FILE="${METROTHERAPY_ENV_FILE:-/etc/metrotherapy/metrotherapy.env}"
BOOTSTRAPPED_SHA="${DEPLOY_BOOTSTRAPPED_SHA:-}"
BOOTSTRAP_PID="${DEPLOY_BOOTSTRAP_PID:-}"
RECOVERY_SCRIPT="$SOURCE_DIR/scripts/repair_contaminated_current_release.sh"
CANDIDATE_PREPARER="$SOURCE_DIR/scripts/prepare_immutable_candidate.sh"
WRITE_GUARD_SCRIPT="$SOURCE_DIR/scripts/install_runtime_write_guard.sh"
PAYMENT_GUARD_MIGRATOR="$SOURCE_DIR/scripts/migrate_payment_guard_env.py"
SYSTEM_PYTHON="${SYSTEM_PYTHON:-/usr/bin/python3}"
RUNTIME_ROOT="${METRO_RUNTIME_ROOT:-/var/lib/metrotherapy/runtime}"
CURRENT_LINK="${METRO_CURRENT_RELEASE_LINK:-$RUNTIME_ROOT/current}"
STATE_ROOT="${METRO_WRITABLE_ROOT:-$(dirname "$RUNTIME_ROOT")/state}"
SERVICE_NAME="${SERVICE_NAME:-metrotherapy.service}"
LOCK_FILE="${LOCK_FILE:-$SOURCE_DIR/data/deploy/metrotherapy_deploy.lock}"
FLOCK_BIN="${FLOCK_BIN:-/usr/bin/flock}"
LOCK_WAIT_SECONDS="${DEPLOY_LOCK_WAIT_SECONDS:-900}"
DEPLOY_LOCK_HELD="${DEPLOY_LOCK_HELD:-0}"
MANUAL_RELEASE=0
if [ "$#" -ne 0 ]; then
  if [ "$#" -eq 1 ] && [ "$1" = "--manual-release" ] &&
      [ "$(id -u)" -eq 0 ] && [ -t 0 ] && [ -z "${DEPLOY_TRIGGER_SHA:-}" ] &&
      [ "$SOURCE_DIR" = "/root/metrotherapy" ] &&
      [ "$LOCK_FILE" = "$SOURCE_DIR/data/deploy/metrotherapy_deploy.lock" ]; then
    MANUAL_RELEASE=1
  else
    echo "IMMUTABLE_DEPLOY_FAILED invalid manual operator invocation" >&2
    exit 25
  fi
fi

# DEPLOY_BOOTSTRAPPED_SHA is an internal one-exec sentinel, not operator
# configuration. Accept it only when it is bound to this exact process. `exec`
# preserves the PID, while stale service/worker environment values necessarily
# carry a different (or missing) PID and are ignored on the first invocation.
if [ "$BOOTSTRAP_PID" != "$$" ]; then
  BOOTSTRAPPED_SHA=""
fi

if [ ! -f "$CANONICAL_SERVER_GUARD" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED canonical server guard is missing: $CANONICAL_SERVER_GUARD" >&2
  exit 12
fi
bash "$CANONICAL_SERVER_GUARD"

if [ ! -f "$ENV_FILE" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED production env file is missing: $ENV_FILE" >&2
  exit 2
fi
if [ ! -f "$RECOVERY_SCRIPT" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED current-release recovery script is missing: $RECOVERY_SCRIPT" >&2
  exit 5
fi
if [ ! -f "$CANDIDATE_PREPARER" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED candidate preparation script is missing: $CANDIDATE_PREPARER" >&2
  exit 6
fi
if [ ! -f "$WRITE_GUARD_SCRIPT" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED runtime write guard is missing: $WRITE_GUARD_SCRIPT" >&2
  exit 7
fi
if [ ! -f "$PAYMENT_GUARD_MIGRATOR" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED payment guard env migrator is missing: $PAYMENT_GUARD_MIGRATOR" >&2
  exit 10
fi
if [ ! -x "$SYSTEM_PYTHON" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED system Python is unavailable: $SYSTEM_PYTHON" >&2
  exit 11
fi
if [ ! -x "$FLOCK_BIN" ]; then
  echo "IMMUTABLE_DEPLOY_FAILED flock is unavailable: $FLOCK_BIN" >&2
  exit 8
fi
case "$LOCK_WAIT_SECONDS" in
  ''|*[!0-9]*)
    echo "IMMUTABLE_DEPLOY_FAILED DEPLOY_LOCK_WAIT_SECONDS must be a non-negative integer" >&2
    exit 9
    ;;
esac

mkdir -p \
  "$STATE_ROOT/python-cache" \
  "$STATE_ROOT/xdg-cache" \
  "$STATE_ROOT/matplotlib" \
  "$STATE_ROOT/tmp"
export METRO_WRITABLE_ROOT="$STATE_ROOT"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPYCACHEPREFIX="$STATE_ROOT/python-cache"
export XDG_CACHE_HOME="$STATE_ROOT/xdg-cache"
export MPLCONFIGDIR="$STATE_ROOT/matplotlib"
export TMPDIR="$STATE_ROOT/tmp"
export GIT_TERMINAL_PROMPT=0

acquire_deploy_lock() {
  local parent_lock=""
  local canonical_lock=""

  if [ "$DEPLOY_LOCK_HELD" = "1" ]; then
    return 0
  fi

  mkdir -p "$(dirname "$LOCK_FILE")"
  touch "$LOCK_FILE"
  canonical_lock="$(readlink -f "$LOCK_FILE")"
  parent_lock="$(readlink -f "/proc/$PPID/fd/9" 2>/dev/null || true)"

  # run_deploy_worker.sh already owns FD 9. Its synchronous child inherits the
  # protection through the parent lifetime and must not deadlock by reopening it.
  if [ -n "$parent_lock" ] && [ "$parent_lock" = "$canonical_lock" ]; then
    export DEPLOY_LOCK_HELD=1
    echo "=== deploy lock inherited from worker parent=$PPID ==="
    return 0
  fi

  exec 8<>"$LOCK_FILE"
  echo "=== deploy waiting for entrypoint lock timeout=${LOCK_WAIT_SECONDS}s ==="
  if ! "$FLOCK_BIN" -w "$LOCK_WAIT_SECONDS" 8; then
    echo "IMMUTABLE_DEPLOY_FAILED deploy lock wait timed out after ${LOCK_WAIT_SECONDS}s" >&2
    return 1
  fi
  export DEPLOY_LOCK_HELD=1
  echo "=== deploy entrypoint lock acquired pid=$$ ==="
}

same_git_tree() {
  local left_commit="${1:-}"
  local right_commit="${2:-}"
  local left_tree=""
  local right_tree=""

  [ -n "$left_commit" ] && [ -n "$right_commit" ] || return 1
  left_tree="$(git -C "$SOURCE_DIR" rev-parse "$left_commit^{tree}" 2>/dev/null || true)"
  right_tree="$(git -C "$SOURCE_DIR" rev-parse "$right_commit^{tree}" 2>/dev/null || true)"
  [ -n "$left_tree" ] && [ "$left_tree" = "$right_tree" ]
}

# Admission is read-only and precedes environment, runtime or immutable
# recovery changes. The inner deployment repeats its exact-SHA live gate
# before switching. A blocked candidate must not trigger repair, downgrade
# or restart of a currently serving unrelated release.
require_candidate_admission_before_recovery() (
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
  local candidate current_path current_sha code
  candidate="$("$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/e2e_release_gate.py" \
    --sha "$AFTER_SHA" --resolve-source-dir "$SOURCE_DIR")" || return "$?"
  current_path="$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)"
  current_sha="$(basename "$current_path")"
  if [ "$candidate" = "$current_sha" ] &&
      "$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/immutable_release.py" is-finalized \
        --current-link "$CURRENT_LINK" --expected-sha "$candidate" \
        --proof-file "${DEPLOYMENT_PROOF_FILE:-${DEPLOY_STATE_DIR:-/var/lib/metrotherapy/deploy-state}/deployment-proof.json}" \
        --deployed-sha-file "${DEPLOYED_SHA_FILE:-${DEPLOY_STATE_DIR:-/var/lib/metrotherapy/deploy-state}/deployed_sha}"; then
    return 0
  fi
  if /usr/bin/timeout --signal=TERM --kill-after=30s 120 \
      "$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/e2e_release_gate.py" --sha "$candidate"; then
    return 0
  else
    code="$?"
  fi
  echo "IMMUTABLE_DEPLOY_FAILED command=mandatory live messenger and device evidence for $candidate code=$code" >&2
  return "$code"
)

restore_runtime_after_failure() {
  local recovered_release=""
  if ! bash "$RECOVERY_SCRIPT" repair "$SOURCE_DIR"; then
    echo "IMMUTABLE_DEPLOY_RECOVERY_FAILED current release repair failed" >&2
    return 1
  fi
  recovered_release="$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)"
  [ -n "$recovered_release" ] && [ -d "$recovered_release" ] || {
    echo "IMMUTABLE_DEPLOY_RECOVERY_FAILED current release is unresolved after repair" >&2
    return 1
  }
  if ! bash "$WRITE_GUARD_SCRIPT" for-release "$recovered_release"; then
    echo "IMMUTABLE_DEPLOY_RECOVERY_FAILED compatible runtime guard selection failed" >&2
    return 1
  fi
  /usr/bin/systemctl restart "$SERVICE_NAME"
}

acquire_deploy_lock
bash "$SOURCE_DIR/scripts/check_remote_main_topology.sh" "$SOURCE_DIR"

git -C "$SOURCE_DIR" checkout main
BEFORE_SHA="$(git -C "$SOURCE_DIR" rev-parse HEAD)"
git -C "$SOURCE_DIR" fetch --prune origin main
git -C "$SOURCE_DIR" merge --ff-only origin/main
AFTER_SHA="$(git -C "$SOURCE_DIR" rev-parse HEAD)"

if [ "$BEFORE_SHA" != "$AFTER_SHA" ]; then
  if [ "$BOOTSTRAPPED_SHA" = "$AFTER_SHA" ]; then
    echo "IMMUTABLE_DEPLOY_FAILED deploy wrapper self-reexec loop at $AFTER_SHA" >&2
    exit 3
  fi
  echo "=== deploy wrapper updated old=$BEFORE_SHA new=$AFTER_SHA; re-exec updated wrapper ==="
  exec env \
    DEPLOY_BOOTSTRAPPED_SHA="$AFTER_SHA" \
    DEPLOY_BOOTSTRAP_PID="$$" \
    DEPLOY_LOCK_HELD=1 \
    METROTHERAPY_ENV_FILE="$ENV_FILE" \
    METRO_RUNTIME_ROOT="$RUNTIME_ROOT" \
    METRO_CURRENT_RELEASE_LINK="$CURRENT_LINK" \
    METRO_WRITABLE_ROOT="$STATE_ROOT" \
    SYSTEM_PYTHON="$SYSTEM_PYTHON" \
    bash "$SOURCE_DIR/deploy.sh" "$@"
fi

if [ -n "$BOOTSTRAPPED_SHA" ] && [ "$BOOTSTRAPPED_SHA" != "$AFTER_SHA" ]; then
  if same_git_tree "$BOOTSTRAPPED_SHA" "$AFTER_SHA"; then
    echo "=== deploy wrapper accepted tree-identical main advance expected=$BOOTSTRAPPED_SHA actual=$AFTER_SHA ==="
  else
    echo "IMMUTABLE_DEPLOY_FAILED bootstrap SHA mismatch expected=$BOOTSTRAPPED_SHA actual=$AFTER_SHA" >&2
    exit 4
  fi
fi

echo "=== deploy pre-immutable stage=candidate_admission ==="
MANUAL_RECEIPT=""
if [ "$MANUAL_RELEASE" -eq 1 ]; then
  MANUAL_RECEIPT="$(
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
    candidate="$("$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/e2e_release_gate.py" --sha "$AFTER_SHA" --resolve-source-dir "$SOURCE_DIR")"
    if "$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/immutable_release.py" is-finalized \
        --current-link "$CURRENT_LINK" --expected-sha "$candidate" \
        --proof-file "${DEPLOYMENT_PROOF_FILE:-${DEPLOY_STATE_DIR:-/var/lib/metrotherapy/deploy-state}/deployment-proof.json}" \
        --deployed-sha-file "${DEPLOYED_SHA_FILE:-${DEPLOY_STATE_DIR:-/var/lib/metrotherapy/deploy-state}/deployed_sha}"; then
      echo "OWNER_APPROVED_MANUAL_RELEASE_BLOCKED reason=already_finalized" >&2
      exit 25
    fi
    /usr/bin/timeout --signal=TERM --kill-after=30s 120 "$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/e2e_release_gate.py" \
      --sha "$candidate" --expected-main-tip "$AFTER_SHA" --manual-consume \
      --manual-source-dir "$SOURCE_DIR" --manual-operator-pid "$$"
  )"
  [[ "$MANUAL_RECEIPT" =~ ^[0-9a-f]{32}$ ]] || exit 25
else
  require_candidate_admission_before_recovery
fi

# Repair mandatory non-secret payment flags before candidate validation. The
# migrator is atomic, keeps an on-host backup, preserves unrelated env content,
# and fails closed on ambiguous duplicate assignments.
echo "=== deploy pre-immutable stage=payment_guard ==="
"$SYSTEM_PYTHON" "$PAYMENT_GUARD_MIGRATOR" --env-file "$ENV_FILE"

echo "=== deploy pre-immutable stage=runtime_write_guard ==="
bash "$WRITE_GUARD_SCRIPT" enforce
echo "=== deploy pre-immutable stage=current_release_recovery ==="
bash "$RECOVERY_SCRIPT" repair "$SOURCE_DIR"
echo "=== deploy pre-immutable stage=candidate_prepare ==="
bash "$CANDIDATE_PREPARER" "$SOURCE_DIR"
echo "=== deploy pre-immutable stage=immutable_deploy ==="
run_immutable_deploy() {
  if [ "$MANUAL_RELEASE" -eq 1 ]; then
    bash "$SOURCE_DIR/scripts/immutable_deploy.sh" --manual-release-receipt "$MANUAL_RECEIPT" "$$" "$AFTER_SHA"
  else
    bash "$SOURCE_DIR/scripts/immutable_deploy.sh" "$@"
  fi
}
if run_immutable_deploy "$@"; then
  bash "$RECOVERY_SCRIPT" cleanup "$SOURCE_DIR"
else
  code="$?"
  restore_runtime_after_failure || true
  exit "$code"
fi

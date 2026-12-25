#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="${APP_DIR:-/root/metrotherapy}"
INNER_WORKER="${DEPLOY_INNER_WORKER:-$APP_DIR/scripts/run_deploy_worker.sh}"
LIVE_PROOF_RUNNER="${LIVE_PROOF_RUNNER:-$APP_DIR/scripts/production_live_proofs.py}"
YOOKASSA_REFUND_DRILL="${YOOKASSA_REFUND_DRILL:-$APP_DIR/scripts/yookassa_refund_drill_guard.py}"
CURRENT_RELEASE_LINK="${METRO_CURRENT_RELEASE_LINK:-/var/lib/metrotherapy/runtime/current}"
YOOKASSA_REFUND_PYTHON="${YOOKASSA_REFUND_PYTHON:-$CURRENT_RELEASE_LINK/.venv/bin/python}"
YOOKASSA_GUARD_STATUS_FILE="${YOOKASSA_GUARD_STATUS_FILE:-/var/lib/metrotherapy/deploy-state/yookassa_refund_guard.status}"
LOG_FILE="${LOG_FILE:-/var/log/metrotherapy_deploy.log}"
TRIGGER_SHA="${DEPLOY_TRIGGER_SHA:-}"
TRIGGER_MESSAGE=""

if [ -n "$TRIGGER_SHA" ]; then
  git -C "$APP_DIR" fetch origin main >/dev/null 2>&1 || true
  TRIGGER_MESSAGE="$(git -C "$APP_DIR" show -s --format=%B "$TRIGGER_SHA" 2>/dev/null || true)"
fi
case "$TRIGGER_MESSAGE" in
  *"[ops-live-proof-result]"*|*"_ops-live-proof-result_"*|*"[deploy-failure-result]"*|*"[deploy-success-result]"*|*"[max-trust-install-result]"*|*"[stars-provider-audit-result]"*|*"[max-provider-audit-result]"*|*"[vk-provider-audit-result]"*)
    printf '=== observed audit result trigger skipped=%s: %s ===\n' "$TRIGGER_SHA" "$(date -Is)" >> "$LOG_FILE"
    exit 0
    ;;
esac

classify_production_gate_substage() {
  local substage="unknown"
  local line=""
  while IFS= read -r line; do
    case "$line" in
      "==> handler DB boundary audit") substage="handler_db_boundary" ;;
      "==> handler exception boundary audit") substage="handler_exception_boundary" ;;
      "==> runtime contract") substage="runtime_contract" ;;
      "==> prod validator") substage="prod_validator" ;;
      "==> smoke") substage="smoke" ;;
      "==> storage legacy audit") substage="storage_legacy_audit" ;;
      "==> disaster recovery status") substage="disaster_recovery_status" ;;
      "==> scheduler job probe") substage="scheduler_job_probe" ;;
      "==> auto-audio dry-run probe") substage="auto_audio_dry_run_probe" ;;
      "==> payment entitlement probe") substage="payment_entitlement_probe" ;;
      "==> user journey E2E probe") substage="user_journey_e2e_probe" ;;
      "==> Telegram live smoke") substage="telegram_live_smoke" ;;
      "==> postgres release backup") substage="postgres_release_backup" ;;
      "==> postgres restore drill") substage="postgres_restore_drill" ;;
      "==> health") substage="health" ;;
      "==> ready") substage="ready" ;;
      "==> postgres job concurrency") substage="postgres_job_concurrency" ;;
      "==> postgres messenger outbox concurrency") substage="postgres_messenger_outbox_concurrency" ;;
      "==> auto-audio load dry-run") substage="auto_audio_load_dry_run" ;;
    esac
  done
  printf '%s\n' "$substage"
}

classify_auto_audio_load_reason() {
  local segment="$1"
  local reason="unknown"
  if grep -Fq 'AUTO_AUDIO_LOAD_DRY_RUN_FAILED' <<<"$segment"; then
    if grep -Fq 'load_timeout pending=' <<<"$segment"; then
      reason="load_timeout"
    elif grep -Fq 'error_code=' <<<"$segment"; then
      reason="worker_failure"
    else
      reason="probe_failed"
    fi
  fi
  printf '%s\n' "$reason"
}

classify_restore_drill_reason() {
  local segment="$1"
  local reason="unknown"
  if printf '%s\n' "$segment" | grep -Fq 'No Postgres backups found in '; then
    reason="no_backup"
  elif printf '%s\n' "$segment" | grep -Eq 'METRO_RESTORE_DRILL_DATABASE_URL is required|Restore drill target database name is empty'; then
    reason="target_config"
  elif printf '%s\n' "$segment" | grep -Eq 'Restore drill target equals DATABASE_URL|Restore drill target database name matches production database'; then
    reason="target_matches_production"
  elif printf '%s\n' "$segment" | grep -Fq 'Restore drill target database name is forbidden:'; then
    reason="target_forbidden"
  elif printf '%s\n' "$segment" | grep -Fq 'Restore drill target database name must clearly be non-production'; then
    reason="target_name_invalid"
  elif printf '%s\n' "$segment" | grep -Fq 'RESTORE_DRILL_FAILED restored database violates runtime/privacy contract'; then
    reason="runtime_privacy_contract"
  elif printf '%s\n' "$segment" | grep -Fq 'RESTORE_DRILL_FAILED missing tables:'; then
    reason="missing_tables"
  elif printf '%s\n' "$segment" | grep -Eq 'pg_restore: error:|psql: error:|could not connect to server|connection to server .* failed'; then
    reason="restore_command_failed"
  elif printf '%s\n' "$segment" | grep -Eq 'required executable not found:|No such file or directory.*(psql|pg_restore|gzip)'; then
    reason="restore_tool_missing"
  elif printf '%s\n' "$segment" | grep -Fq 'Backup file not found:'; then
    reason="backup_missing"
  elif printf '%s\n' "$segment" | grep -Fq 'Unsupported backup format:'; then
    reason="backup_format"
  fi
  printf '%s\n' "$reason"
}

read_cached_yookassa_result() {
  local line=""
  [ -f "$YOOKASSA_GUARD_STATUS_FILE" ] || return 1
  IFS= read -r line < "$YOOKASSA_GUARD_STATUS_FILE" || return 1
  [ -n "$line" ] || return 1
  [ "${#line}" -le 900 ] || return 1
  case "$line" in
    "[ops-live-proof-result] trigger=${TRIGGER_SHA:0:12} status=blocked yookassa_refund=blocked reason="*) ;;
    "[ops-live-proof-result] trigger=${TRIGGER_SHA:0:12} status=blocked yookassa_refund=blocked credential_source=test reason="*) ;;
    "[ops-live-proof-result] trigger=${TRIGGER_SHA:0:12} status=blocked yookassa_refund=blocked credential_source=production reason="*) ;;
    "[ops-live-proof-result] trigger=${TRIGGER_SHA:0:12} status=blocked yookassa_refund=blocked credential_source=unknown reason="*) ;;
    "[ops-live-proof-result] trigger=${TRIGGER_SHA:0:12} status=ok "*) ;;
    *) return 1 ;;
  esac
  if ! printf '%s' "$line" | grep -Eq '^[][A-Za-z0-9_.:=,/ -]+$'; then
    return 1
  fi
  printf '%s\n' "$line"
}

publish_deploy_failure_result() {
  local inner_code="$1"
  local stage="unknown"
  local gate_substage="not_applicable"
  local gate_reason="not_applicable"
  local bounded_code="$inner_code"
  local segment=""
  local matched=""
  local parent_sha=""
  local tree_sha=""
  local result_sha=""
  local message=""
  local attempt=""

  if [ -f "$LOG_FILE" ] && [ -n "$TRIGGER_SHA" ]; then
    segment="$(awk -v needle="=== deploy trigger sha: $TRIGGER_SHA ===" '
      /^=== deploy trigger sha: [0-9a-f]+ ===$/ { found=($0 == needle); count=0 }
      found { lines[count++ % 800]=$0 }
      END {
        if (found)
          for (i=(count > 800 ? count - 800 : 0); i < count; i++) print lines[i % 800]
      }
    ' "$LOG_FILE")"
  fi

  matched="$(printf '%s\n' "$segment" | grep -E '^IMMUTABLE_DEPLOY_FAILED command=mandatory live messenger and device evidence for [0-9a-f]{40} code=[0-9]+$' | tail -1 || true)"
  if [ -n "$matched" ]; then
    stage="messenger_gate_blocked"
    gate_substage="unknown"
    gate_reason="unknown"
    local live_marker=""
    live_marker="$(printf '%s\n' "$segment" | sed -nE 's/^MANDATORY_LIVE_E2E_BLOCKED reason=(no_exact_sha_live_run|no_exact_sha_quality_run|workflow_pending|workflow_cancelled|workflow_not_green):(live-messenger-e2e|mobile-device-live-e2e|ci|release-gate|critical-static|user-scenario-matrix)\.yml$/\1 \2/p; s/^MANDATORY_LIVE_E2E_BLOCKED reason=(quality_job_not_green|real_job_not_green|missing_or_duplicate_real_job):(live-messenger-e2e|mobile-device-live-e2e|ci|release-gate|critical-static|user-scenario-matrix)\.yml:[^[:cntrl:]]{1,160}$/\1 \2/p' | tail -1)"
    if [ -n "$live_marker" ]; then
      gate_reason="${live_marker%% *}"
      gate_substage="${live_marker##* }"
    fi
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=mandatory production backup, restore and readiness gate code='; then
    stage="production_gate_failed"
    gate_substage="$(printf '%s\n' "$segment" | classify_production_gate_substage)"
    if [ "$gate_substage" = "postgres_restore_drill" ]; then
      gate_reason="$(classify_restore_drill_reason "$segment")"
    elif [ "$gate_substage" = "auto_audio_load_dry_run" ]; then
      gate_reason="$(classify_auto_audio_load_reason "$segment")"
    fi
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=mandatory production backup, restore and readiness gate code=' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=candidate strict validator and expand migrations code='; then
    stage="candidate_validator_failed"
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=candidate strict validator and expand migrations code=' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=previous release compatibility on expanded schema code='; then
    stage="schema_compat_failed"
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=previous release compatibility on expanded schema code=' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=build immutable release '; then
    stage="release_build_failed"
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=build immutable release ' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=restart metrotherapy service code='; then
    stage="runtime_restart_failed"
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=restart metrotherapy service code=' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=migrate authoritative privacy export environment code='; then
    stage="env_migration_failed"
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=migrate authoritative privacy export environment code=' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED command=validate production runtime contract after env migration code='; then
    stage="runtime_contract_failed"
    matched="$(printf '%s\n' "$segment" | grep -F 'IMMUTABLE_DEPLOY_FAILED command=validate production runtime contract after env migration code=' | tail -1)"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED health timeout:'; then
    stage="health_failed"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED dirty source worktree'; then
    stage="dirty_source_failed"
  elif printf '%s\n' "$segment" | grep -Fq 'REMOTE_TOPOLOGY_FAILED'; then
    stage="remote_topology_failed"
  elif printf '%s\n' "$segment" | grep -Fq 'PAYMENT_GUARD_ENV_MIGRATION_FAILED:'; then
    stage="payment_guard_env_failed"
  elif printf '%s\n' "$segment" | grep -Fq 'RUNTIME_WRITE_GUARD_FAILED'; then
    stage="runtime_write_guard_failed"
  elif printf '%s\n' "$segment" | grep -Fq 'CURRENT_RELEASE_RECOVERY_FAILED'; then
    stage="current_release_recovery_failed"
  elif printf '%s\n' "$segment" | grep -Eq 'IMMUTABLE_DEPLOY_FAILED (candidate preparation|candidate path|candidate target|refusing to remove referenced invalid candidate|invalid candidate removal)'; then
    stage="candidate_preparation_failed"
  elif printf '%s\n' "$segment" | grep -Fq 'IMMUTABLE_DEPLOY_FAILED bootstrap SHA mismatch'; then
    stage="bootstrap_guard_failed"
  fi

  if [ "$stage" = "unknown" ]; then
    last_preimmutable_stage="$(printf '%s\n' "$segment" | sed -n 's/^=== deploy pre-immutable stage=\([a-z_][a-z_]*\) ===$/\1/p' | tail -1)"
    case "$last_preimmutable_stage" in
      payment_guard) stage="payment_guard_failed" ;;
      runtime_write_guard) stage="runtime_write_guard_failed" ;;
      current_release_recovery) stage="current_release_recovery_failed" ;;
      candidate_prepare) stage="candidate_preparation_failed" ;;
      immutable_deploy) stage="immutable_deploy_failed" ;;
    esac
  fi

  if [ -n "$matched" ]; then
    case "$matched" in
      *' code='*)
        bounded_code="${matched##* code=}"
        bounded_code="${bounded_code%%[^0-9]*}"
        ;;
    esac
  fi
  case "$bounded_code" in ''|*[!0-9]*) bounded_code="$inner_code" ;; esac
  case "$inner_code" in ''|*[!0-9]*) inner_code="1" ;; esac

  if [ "$stage" = "production_gate_failed" ] || [ "$stage" = "messenger_gate_blocked" ]; then
    message="[deploy-failure-result] trigger=${TRIGGER_SHA:0:12} status=error stage=$stage gate_substage=$gate_substage gate_reason=$gate_reason code=$bounded_code worker_code=$inner_code"
  else
    message="[deploy-failure-result] trigger=${TRIGGER_SHA:0:12} status=error stage=$stage code=$bounded_code worker_code=$inner_code"
  fi

  # Preserve the local status even if the GitHub audit push cannot be published.
  if [ "$stage" = "messenger_gate_blocked" ]; then
    printf '=== %s ===\n' "$message" >> "$LOG_FILE"
  fi

  for attempt in 1 2 3; do
    git -C "$APP_DIR" fetch origin main >/dev/null 2>&1 || true
    parent_sha="$(git -C "$APP_DIR" rev-parse origin/main 2>/dev/null || true)"
    tree_sha="$(git -C "$APP_DIR" rev-parse "$parent_sha^{tree}" 2>/dev/null || true)"
    if [ -z "$parent_sha" ] || [ -z "$tree_sha" ]; then sleep "$attempt"; continue; fi
    result_sha="$(printf '%s\n' "$message" | git -C "$APP_DIR" -c user.name="Metrotherapy Deploy Failure Audit" -c user.email="deploy-failure-audit@metrotherapy.local" commit-tree "$tree_sha" -p "$parent_sha" -F - 2>/dev/null || true)"
    if [ -n "$result_sha" ] && git -C "$APP_DIR" push origin "$result_sha:refs/heads/main" >/dev/null 2>&1; then
      if [ "$stage" != "messenger_gate_blocked" ]; then
        printf '=== %s ===\n' "$message" >> "$LOG_FILE"
      fi
      return 0
    fi
    sleep "$attempt"
  done
  printf 'ERROR: unable to publish secret-safe deploy failure evidence trigger=%s stage=%s code=%s\n' "$TRIGGER_SHA" "$stage" "$bounded_code" >> "$LOG_FILE"
  return 0
}

publish_deploy_success_result() {
  local parent_sha=""
  local tree_sha=""
  local result_sha=""
  local message=""
  local attempt=""

  [ -n "$TRIGGER_SHA" ] || return 0
  message="[deploy-success-result] trigger=${TRIGGER_SHA:0:12} status=ok stage=worker_completed code=0"

  for attempt in 1 2 3; do
    git -C "$APP_DIR" fetch origin main >/dev/null 2>&1 || true
    parent_sha="$(git -C "$APP_DIR" rev-parse origin/main 2>/dev/null || true)"
    if [ "$parent_sha" != "$TRIGGER_SHA" ]; then
      printf '=== deploy success evidence skipped main advanced trigger=%s current=%s: %s ===\n' \
        "$TRIGGER_SHA" "$parent_sha" "$(date -Is)" >> "$LOG_FILE"
      return 0
    fi
    tree_sha="$(git -C "$APP_DIR" rev-parse "$TRIGGER_SHA^{tree}" 2>/dev/null || true)"
    if [ -z "$tree_sha" ]; then
      sleep "$attempt"
      continue
    fi
    result_sha="$(printf '%s\n' "$message" | git -C "$APP_DIR" \
      -c user.name="Metrotherapy Deploy Success Audit" \
      -c user.email="deploy-success-audit@metrotherapy.local" \
      commit-tree "$tree_sha" -p "$TRIGGER_SHA" -F - 2>/dev/null || true)"
    if [ -n "$result_sha" ] && git -C "$APP_DIR" push origin "$result_sha:refs/heads/main" >/dev/null 2>&1; then
      printf '=== %s ===\n' "$message" >> "$LOG_FILE"
      return 0
    fi
    sleep "$attempt"
  done

  printf 'ERROR: unable to publish secret-safe deploy success evidence trigger=%s\n' \
    "$TRIGGER_SHA" >> "$LOG_FILE"
  return 44
}

publish_post_deploy_failure_result() {
  local audit="$1"
  local audit_code="$2"
  local parent_sha=""
  local tree_sha=""
  local result_sha=""
  local latest_message=""
  local message=""
  local cached_message=""
  local attempt=""

  case "$audit" in live_proof|yookassa_refund) ;; *) audit="unknown" ;; esac
  case "$audit_code" in ''|*[!0-9]*) audit_code="1" ;; esac

  git -C "$APP_DIR" fetch origin main >/dev/null 2>&1 || true
  latest_message="$(git -C "$APP_DIR" show -s --format=%B origin/main 2>/dev/null || true)"
  case "$latest_message" in
    *"[ops-live-proof-result]"*"trigger=${TRIGGER_SHA:0:12}"*) return 0 ;;
  esac

  if [ "$audit" = "yookassa_refund" ]; then
    cached_message="$(read_cached_yookassa_result 2>/dev/null || true)"
  fi
  if [ -n "$cached_message" ]; then
    message="$cached_message"
  else
    message="[ops-live-proof-result] trigger=${TRIGGER_SHA:0:12} status=error audit=$audit code=$audit_code"
  fi

  for attempt in 1 2 3; do
    git -C "$APP_DIR" fetch origin main >/dev/null 2>&1 || true
    parent_sha="$(git -C "$APP_DIR" rev-parse origin/main 2>/dev/null || true)"
    tree_sha="$(git -C "$APP_DIR" rev-parse "$parent_sha^{tree}" 2>/dev/null || true)"
    if [ -z "$parent_sha" ] || [ -z "$tree_sha" ]; then sleep "$attempt"; continue; fi
    result_sha="$(printf '%s\n' "$message" | git -C "$APP_DIR" -c user.name="Metrotherapy Post Deploy Audit" -c user.email="post-deploy-audit@metrotherapy.local" commit-tree "$tree_sha" -p "$parent_sha" -F - 2>/dev/null || true)"
    if [ -n "$result_sha" ] && git -C "$APP_DIR" push origin "$result_sha:refs/heads/main" >/dev/null 2>&1; then
      printf '=== %s ===\n' "$message" >> "$LOG_FILE"
      return 0
    fi
    sleep "$attempt"
  done
  printf 'ERROR: unable to publish secret-safe post-deploy audit failure trigger=%s audit=%s code=%s\n' "$TRIGGER_SHA" "$audit" "$audit_code" >> "$LOG_FILE"
  return 0
}

run_post_deploy_audit() {
  local audit="$1"
  local runner="$2"
  local missing_code="$3"
  local audit_code="0"
  local python_bin="/usr/bin/python3"

  if [ ! -f "$runner" ]; then
    printf 'ERROR: post-deploy audit runner is missing audit=%s\n' "$audit" >> "$LOG_FILE"
    publish_post_deploy_failure_result "$audit" "$missing_code"
    return "$missing_code"
  fi

  if [ "$audit" = "yookassa_refund" ]; then
    python_bin="$YOOKASSA_REFUND_PYTHON"
    if [ ! -x "$python_bin" ]; then
      printf 'ERROR: deployed refund-drill Python is unavailable\n' >> "$LOG_FILE"
      publish_post_deploy_failure_result "$audit" 43
      return 43
    fi
    rm -f "$YOOKASSA_GUARD_STATUS_FILE"
    export YOOKASSA_GUARD_STATUS_FILE
  fi

  set +e
  "$python_bin" "$runner" >> "$LOG_FILE" 2>&1
  audit_code="$?"
  set -e
  if [ "$audit_code" -ne 0 ]; then
    publish_post_deploy_failure_result "$audit" "$audit_code"
    return "$audit_code"
  fi
  return 0
}

set +e
/usr/bin/bash "$INNER_WORKER"
INNER_CODE="$?"
set -e
if [ "$INNER_CODE" -ne 0 ]; then
  publish_deploy_failure_result "$INNER_CODE"
  exit "$INNER_CODE"
fi

case "$TRIGGER_MESSAGE" in
  *"[vk-confirmation-sync-request]"*|*"[rollback-live-proof-request]"*) run_post_deploy_audit "live_proof" "$LIVE_PROOF_RUNNER" 41 ;;
esac
case "$TRIGGER_MESSAGE" in
  *"[yookassa-refund-live-proof-request]"*) run_post_deploy_audit "yookassa_refund" "$YOOKASSA_REFUND_DRILL" 42 ;;
esac

publish_deploy_success_result
printf '=== deploy worker completed trigger=%s: %s ===\n' "$TRIGGER_SHA" "$(date -Is)" >> "$LOG_FILE"

#!/usr/bin/env bash
set -Eeuo pipefail

RELEASE_DIR="${1:-}"
ENV_FILE="${METROTHERAPY_ENV_FILE:-/etc/metrotherapy/metrotherapy.env}"
RUNTIME_ROOT="${METRO_RUNTIME_ROOT:-/var/lib/metrotherapy/runtime}"
STATE_ROOT="${METRO_WRITABLE_ROOT:-$(dirname "$RUNTIME_ROOT")/state}"

if [ -z "$RELEASE_DIR" ] || [ ! -d "$RELEASE_DIR" ]; then
  echo "RELEASE_RUNTIME_COMPATIBILITY_FAILED release directory is unavailable" >&2
  exit 2
fi
RELEASE_DIR="$(readlink -f "$RELEASE_DIR")"
if [ ! -x "$RELEASE_DIR/.venv/bin/python" ]; then
  echo "RELEASE_RUNTIME_COMPATIBILITY_FAILED release Python is unavailable: $RELEASE_DIR" >&2
  exit 3
fi
if [ ! -f "$ENV_FILE" ] || [ -L "$ENV_FILE" ]; then
  echo "RELEASE_RUNTIME_COMPATIBILITY_FAILED authoritative env file is unavailable or unsafe: $ENV_FILE" >&2
  exit 4
fi

mkdir -p \
  "$STATE_ROOT/python-cache" \
  "$STATE_ROOT/xdg-cache" \
  "$STATE_ROOT/matplotlib" \
  "$STATE_ROOT/tmp" \
  "$STATE_ROOT/data" \
  "$STATE_ROOT/logs"

(
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a

  # Never import modules through a production-env or inherited PYTHONPATH.
  # Use only the exact immutable release being checked.
  unset PYTHONPATH
  export LOAD_DOTENV=0
  export VALIDATOR_RELEASE_MODE=1 VALIDATOR_STRICT=1 VALIDATOR_GUARDRAILS_STRICT=1
  export PYTHONDONTWRITEBYTECODE=1
  export PYTHONPYCACHEPREFIX="$STATE_ROOT/python-cache"
  export XDG_CACHE_HOME="$STATE_ROOT/xdg-cache"
  export MPLCONFIGDIR="$STATE_ROOT/matplotlib"
  export TMPDIR="$STATE_ROOT/tmp"
  export METRO_WRITABLE_ROOT="$STATE_ROOT"
  export METRO_DATA_DIR="$STATE_ROOT/data"
  export METRO_LOGS_DIR="$STATE_ROOT/logs"

  cd "$RELEASE_DIR"
  "$RELEASE_DIR/.venv/bin/python" - <<'PY'
from pathlib import Path
import main  # noqa: F401 - prove the real entrypoint before data migration
from core.startup_checks import run_startup_checks
from services.schema import init_db
from services.validator import validate_prod_guardrails, validate_all
from services.db.schema.readiness import schema_readiness

# Match the startup sequence before any scheduled/messenger runtime is started.
validate_prod_guardrails(strict=True)
run_startup_checks(Path.cwd())
init_db()
validate_all(strict=True)
ok, error = schema_readiness()
if not ok:
    raise RuntimeError(f"release runtime schema readiness failed: {error}")
print("RELEASE_RUNTIME_COMPATIBILITY_OK")
PY
)

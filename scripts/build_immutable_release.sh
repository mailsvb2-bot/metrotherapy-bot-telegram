#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_DIR="${SOURCE_DIR:-/root/metrotherapy}"
RUNTIME_ROOT="${RUNTIME_ROOT:-/var/lib/metrotherapy/runtime}"
RELEASES_DIR="${RELEASES_DIR:-$RUNTIME_ROOT/releases}"
SYSTEM_PYTHON="${SYSTEM_PYTHON:-/usr/bin/python3}"
AUDIO_SOURCE_DIR="${AUDIO_SOURCE_DIR:-$SOURCE_DIR/audio}"
LEGACY_SHARED_AUDIO_DIR="${LEGACY_SHARED_AUDIO_DIR:-${SHARED_AUDIO_DIR:-$(dirname "$RUNTIME_ROOT")/audio}}"
AUDIO_RELEASES_DIR="${AUDIO_RELEASES_DIR:-$(dirname "$RUNTIME_ROOT")/audio-releases}"
AUDIO_OWNER="${AUDIO_OWNER:-root}"
APP_GROUP="${APP_GROUP:-metrotherapy}"
REQUIRE_VERSIONED_AUDIO="${REQUIRE_VERSIONED_AUDIO:-1}"
SHA="${1:-${RELEASE_SHA:-}}"
BUILD_MODE="${2:-candidate}"
if [ "$BUILD_MODE" != "candidate" ] && [ "$BUILD_MODE" != "--historical-recovery" ]; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED unknown build mode" >&2
  exit 2
fi


is_valid_sha() {
  case "${1:-}" in
    ''|*[!0-9a-f]*) return 1 ;;
  esac
  [ "${#1}" -eq 40 ]
}

if ! is_valid_sha "$SHA"; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED invalid SHA" >&2
  exit 2
fi
if [ ! -x "$SYSTEM_PYTHON" ]; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED Python is unavailable: $SYSTEM_PYTHON" >&2
  exit 3
fi
if ! git -C "$SOURCE_DIR" cat-file -e "$SHA^{commit}" 2>/dev/null; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED commit is unavailable: $SHA" >&2
  exit 4
fi

mkdir -p "$RELEASES_DIR"
FINAL_DIR="$RELEASES_DIR/$SHA"
MANAGER="$SOURCE_DIR/scripts/immutable_release.py"
AUDIO_MANAGER="$SOURCE_DIR/services/audio_asset_integrity.py"

# Import the actual archived runtime with exactly its production venv before
# sealing or reusing a new candidate. Development-only dependencies cannot
# conceal an undeclared package. Legacy recovery may predate this probe.
check_archived_runtime_imports() {
  local release_dir="$1"
  local probe="$release_dir/scripts/check_runtime_imports.py"
  if [ "$BUILD_MODE" = "--historical-recovery" ] && [ ! -e "$probe" ]; then
    echo "IMMUTABLE_RELEASE_HISTORICAL_IMPORT_CONTRACT sha=$SHA"
    return 0
  fi
  if [ ! -f "$probe" ] || [ -L "$probe" ]; then
    echo "BUILD_IMMUTABLE_RELEASE_FAILED runtime import probe missing or unsafe" >&2
    return 13
  fi
  PIP_DISABLE_PIP_VERSION_CHECK=1 "$release_dir/.venv/bin/python" -B -m pip check
  "$release_dir/.venv/bin/python" -B "$probe"
}

if [ ! -f "$AUDIO_MANAGER" ]; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED audio integrity manager is missing: $AUDIO_MANAGER" >&2
  exit 5
fi

if [ -f "$FINAL_DIR/.release.json" ]; then
  "$SYSTEM_PYTHON" "$MANAGER" validate "$FINAL_DIR" >/dev/null
  if [ "$REQUIRE_VERSIONED_AUDIO" = "1" ]; then
    "$SYSTEM_PYTHON" "$AUDIO_MANAGER" validate-release "$FINAL_DIR" --require-versioned >/dev/null
  else
    "$SYSTEM_PYTHON" "$AUDIO_MANAGER" validate-release "$FINAL_DIR" >/dev/null
  fi
  check_archived_runtime_imports "$FINAL_DIR"
  echo "IMMUTABLE_RELEASE_REUSED sha=$SHA path=$FINAL_DIR"
  exit 0
fi
if [ -e "$FINAL_DIR" ]; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED incomplete release already exists: $FINAL_DIR" >&2
  exit 6
fi

BUILD_DIR="$(mktemp -d "$RELEASES_DIR/.build-${SHA}.XXXXXX")"
AUDIO_BUILD_DIR=""
cleanup() {
  rm -rf "$BUILD_DIR"
  if [ -n "$AUDIO_BUILD_DIR" ]; then
    rm -rf "$AUDIO_BUILD_DIR"
  fi
}
trap cleanup EXIT TERM INT HUP
chmod 0755 "$BUILD_DIR"

# The source snapshot is detached from the mutable production worktree.
git -C "$SOURCE_DIR" archive --format=tar "$SHA" | tar -xf - -C "$BUILD_DIR"

# Resolve the authoritative media source. Legacy shared storage is accepted only
# as an input for migration; every new release points to an immutable versioned
# asset directory named by its actual content digest.
if [ ! -d "$AUDIO_SOURCE_DIR" ] && [ -d "$LEGACY_SHARED_AUDIO_DIR" ]; then
  AUDIO_SOURCE_DIR="$LEGACY_SHARED_AUDIO_DIR"
fi

AUDIO_ASSET_DIR=""
AUDIO_ASSET_SHA256=""
AUDIO_ASSET_FILE_COUNT=0
if [ -d "$AUDIO_SOURCE_DIR" ]; then
  mkdir -p "$AUDIO_RELEASES_DIR"
  chmod 0750 "$AUDIO_RELEASES_DIR"
  AUDIO_BUILD_DIR="$(mktemp -d "$AUDIO_RELEASES_DIR/.build-audio.XXXXXX")"
  chmod 0750 "$AUDIO_BUILD_DIR"

  # Staging begins empty on every build, so deleted or renamed tracks can never
  # survive from an older asset set. Nested symlinks and special files are
  # rejected by the integrity manager before publication.
  cp -a "$AUDIO_SOURCE_DIR/." "$AUDIO_BUILD_DIR/"
  find "$AUDIO_BUILD_DIR" -type d -exec chmod 0750 {} +
  find "$AUDIO_BUILD_DIR" -type f -exec chmod 0640 {} +

  # Reuse the canonical runtime validators BEFORE sealing a candidate.
  # A content digest proves byte identity, not that numbered audio is playable
  # or free of duplicate/out-of-range anchors. The staging tree is immutable
  # only after this check succeeds. Validate against the archived candidate code.
  PYTHONPATH="$BUILD_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    AUDIO_DIR="$AUDIO_BUILD_DIR/full" \
    DEMO_DIR="$AUDIO_BUILD_DIR/demo" \
    "$SYSTEM_PYTHON" -c \
    'from services.validators.audio import validate_demo_audio, validate_full_audio; validate_demo_audio(strict=True, allow_skip=False); validate_full_audio(strict=True, allow_skip=False)' \
    || { echo "BUILD_IMMUTABLE_RELEASE_FAILED audio catalog validation" >&2; exit 7; }

  AUDIO_ASSET_JSON="$("$SYSTEM_PYTHON" "$AUDIO_MANAGER" seal "$AUDIO_BUILD_DIR")"
  AUDIO_ASSET_SHA256="$(printf '%s' "$AUDIO_ASSET_JSON" | "$SYSTEM_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["asset_sha256"])')"
  AUDIO_ASSET_FILE_COUNT="$(printf '%s' "$AUDIO_ASSET_JSON" | "$SYSTEM_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["file_count"])')"
  AUDIO_ASSET_DIR="$AUDIO_RELEASES_DIR/$AUDIO_ASSET_SHA256"

  if [ -d "$AUDIO_ASSET_DIR" ]; then
    "$SYSTEM_PYTHON" "$AUDIO_MANAGER" validate-dir "$AUDIO_ASSET_DIR" \
      --expected-sha256 "$AUDIO_ASSET_SHA256" >/dev/null
    rm -rf "$AUDIO_BUILD_DIR"
    AUDIO_BUILD_DIR=""
  elif [ -e "$AUDIO_ASSET_DIR" ]; then
    echo "BUILD_IMMUTABLE_RELEASE_FAILED audio asset target is not a directory: $AUDIO_ASSET_DIR" >&2
    exit 7
  else
    mv "$AUDIO_BUILD_DIR" "$AUDIO_ASSET_DIR"
    AUDIO_BUILD_DIR=""
    chown -R "$AUDIO_OWNER:$APP_GROUP" "$AUDIO_ASSET_DIR"
  fi

  rm -rf "$BUILD_DIR/audio"
  ln -s "$AUDIO_ASSET_DIR" "$BUILD_DIR/audio"
  "$SYSTEM_PYTHON" "$AUDIO_MANAGER" write-release-pointer \
    --release-dir "$BUILD_DIR" \
    --asset-dir "$AUDIO_ASSET_DIR" >/dev/null
elif [ "$REQUIRE_VERSIONED_AUDIO" = "1" ]; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED audio source is unavailable: $AUDIO_SOURCE_DIR" >&2
  exit 8
fi

"$SYSTEM_PYTHON" -m venv "$BUILD_DIR/.venv"
RELEASE_PYTHON="$BUILD_DIR/.venv/bin/python"
RELEASE_PIP="$BUILD_DIR/.venv/bin/pip"
PIP_VERSION="$($RELEASE_PYTHON -m pip --version | awk '{print $2}')"

PY_MINOR="$($RELEASE_PYTHON -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
case "$PY_MINOR" in
  3.12) LOCK_FILE="requirements.txt" ;;
  3.13) LOCK_FILE="requirements-py313.txt" ;;
  *)
    echo "BUILD_IMMUTABLE_RELEASE_FAILED unsupported Python: $PY_MINOR" >&2
    exit 9
    ;;
esac
if [ ! -f "$BUILD_DIR/$LOCK_FILE" ]; then
  echo "BUILD_IMMUTABLE_RELEASE_FAILED dependency lock is missing: $LOCK_FILE" >&2
  exit 10
fi

"$RELEASE_PIP" install --no-compile --require-hashes -r "$BUILD_DIR/$LOCK_FILE"
check_archived_runtime_imports "$BUILD_DIR"
# A clean rebuild of a pre-native release must reproduce its own archived
# renderer, not execute a script from the mutable main checkout. The explicit
# recovery mode is allowed only for a complete historical Python chart
# contract; a missing/partial native contract always fails closed.
build_archived_chart_renderer() {
  local marker_count=0 marker
  for marker in scripts/build_chart_renderer.py native/chart_renderer/Cargo.toml services/chart_renderer.py; do
    if [ -e "$BUILD_DIR/$marker" ] || [ -L "$BUILD_DIR/$marker" ]; then
      if [ ! -f "$BUILD_DIR/$marker" ] || [ -L "$BUILD_DIR/$marker" ]; then
        echo "BUILD_IMMUTABLE_RELEASE_FAILED invalid chart contract: $marker" >&2
        return 12
      fi
      marker_count=$((marker_count + 1))
    fi
  done
  if [ "$marker_count" -eq 3 ]; then
    PYTHONDONTWRITEBYTECODE=1 "$RELEASE_PYTHON" "$BUILD_DIR/scripts/build_chart_renderer.py" --bootstrap
  elif [ "$BUILD_MODE" = "--historical-recovery" ] && [ "$marker_count" -eq 0 ] \
      && [ ! -e "$BUILD_DIR/native/chart_renderer" ] \
      && [ -f "$BUILD_DIR/services/charts.py" ] \
      && grep -iq '^matplotlib==' "$BUILD_DIR/$LOCK_FILE" \
      && grep -iq '^pillow==' "$BUILD_DIR/$LOCK_FILE"; then
    echo "IMMUTABLE_RELEASE_HISTORICAL_CHART_CONTRACT sha=$SHA"
  else
    echo "BUILD_IMMUTABLE_RELEASE_FAILED incomplete archived chart contract" >&2
    return 12
  fi
}
build_archived_chart_renderer
# Remove any bytecode created by ensurepip/pip. Production runs with
# PYTHONDONTWRITEBYTECODE=1, so release contents remain sealed after publication.
find "$BUILD_DIR" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$BUILD_DIR" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

# Venv console scripts and pyvenv.cfg are generated with the temporary build
# path. Rewrite text launchers to the deterministic final release path before
# calculating the release tree digest. Symlinks are intentionally excluded so
# this step can never follow `.venv/bin/python` into the system interpreter.
BUILD_DIR_VALUE="$BUILD_DIR" FINAL_DIR_VALUE="$FINAL_DIR" "$SYSTEM_PYTHON" - <<'PY'
from __future__ import annotations

import os
from pathlib import Path

old = os.environ["BUILD_DIR_VALUE"].encode()
new = os.environ["FINAL_DIR_VALUE"].encode()
venv = Path(os.environ["BUILD_DIR_VALUE"]) / ".venv"
launchers = [
    path
    for path in (venv / "bin").iterdir()
    if path.is_file() and not path.is_symlink()
]
for path in [venv / "pyvenv.cfg", *launchers]:
    data = path.read_bytes()
    if old in data:
        path.write_bytes(data.replace(old, new))
PY

# Compile project code with deterministic final co_filename values. Third-party
# packages stay source-only to avoid temporary-path bytecode in the sealed venv.
PYTHONDONTWRITEBYTECODE=0 "$RELEASE_PYTHON" -m compileall -q \
  -s "$BUILD_DIR" -p "$FINAL_DIR" \
  "$BUILD_DIR/main.py" \
  "$BUILD_DIR/app.py" \
  "$BUILD_DIR/runtime" \
  "$BUILD_DIR/services" \
  "$BUILD_DIR/handlers" \
  "$BUILD_DIR/keyboards" \
  "$BUILD_DIR/scripts"

LOCK_SHA256="$(sha256sum "$BUILD_DIR/$LOCK_FILE" | awk '{print $1}')"
TREE_SHA256="$($SYSTEM_PYTHON "$MANAGER" tree-digest "$BUILD_DIR" | "$SYSTEM_PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["tree_sha256"])')"
BUILT_AT_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat > "$BUILD_DIR/.release.json" <<EOF
{
  "sha": "$SHA",
  "built_at_utc": "$BUILT_AT_UTC",
  "python_version": "$PY_MINOR",
  "pip_version": "$PIP_VERSION",
  "lock_file": "$LOCK_FILE",
  "lock_sha256": "$LOCK_SHA256",
  "tree_sha256": "$TREE_SHA256",
  "shared_audio_dir": "$AUDIO_ASSET_DIR",
  "audio_asset_sha256": "$AUDIO_ASSET_SHA256",
  "audio_asset_file_count": $AUDIO_ASSET_FILE_COUNT
}
EOF

chmod 0444 "$BUILD_DIR/.release.json"
# A rename inside one filesystem is the publication boundary. No incomplete
# directory ever appears under releases/<sha>.
mv "$BUILD_DIR" "$FINAL_DIR"
trap - EXIT TERM INT HUP

"$SYSTEM_PYTHON" "$MANAGER" validate "$FINAL_DIR" >/dev/null
if [ "$REQUIRE_VERSIONED_AUDIO" = "1" ]; then
  "$SYSTEM_PYTHON" "$AUDIO_MANAGER" validate-release "$FINAL_DIR" --require-versioned >/dev/null
else
  "$SYSTEM_PYTHON" "$AUDIO_MANAGER" validate-release "$FINAL_DIR" >/dev/null
fi
echo "IMMUTABLE_RELEASE_BUILT sha=$SHA path=$FINAL_DIR lock=$LOCK_FILE lock_sha256=$LOCK_SHA256 tree_sha256=$TREE_SHA256 audio_sha256=$AUDIO_ASSET_SHA256 audio_files=$AUDIO_ASSET_FILE_COUNT"

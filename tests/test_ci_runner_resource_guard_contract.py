from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_ci_runner_resource_guard.sh"


def _fake_systemctl(tmp_path: Path) -> Path:
    fake = tmp_path / "systemctl"
    fake.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_SYSTEMCTL_STATE:?}"
cmd="${1:-}"
shift || true
if [ "$cmd" = "set-property" ]; then
  service="$1"
  shift
  cpu=""
  io=""
  for arg in "$@"; do
    case "$arg" in
      CPUWeight=*) cpu="${arg#CPUWeight=}" ;;
      IOWeight=*) io="${arg#IOWeight=}" ;;
    esac
  done
  printf '%s\\n%s\\n%s\\n' "$service" "$cpu" "$io" > "$state"
  exit 0
fi
if [ "$cmd" = "show" ]; then
  service="$1"
  prop="$3"
  readarray -t vals < "$state"
  [ "${vals[0]}" = "$service" ]
  case "$prop" in
    CPUWeight) printf '%s\\n' "${vals[1]}" ;;
    IOWeight) printf '%s\\n' "${vals[2]}" ;;
    *) exit 9 ;;
  esac
  exit 0
fi
exit 8
""",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return fake


def test_resource_guard_sets_and_verifies_weights(tmp_path: Path) -> None:
    fake = _fake_systemctl(tmp_path)
    state = tmp_path / "state.txt"
    env = os.environ.copy()
    env.update(
        {
            "SYSTEMCTL": str(fake),
            "FAKE_SYSTEMCTL_STATE": str(state),
            "SERVICE_NAME": "runner.service",
            "CI_RUNNER_CPU_WEIGHT": "25",
            "CI_RUNNER_IO_WEIGHT": "30",
        }
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "CI_RUNNER_RESOURCE_GUARD_OK" in result.stdout
    assert state.read_text(encoding="utf-8").splitlines() == [
        "runner.service",
        "25",
        "30",
    ]


def test_resource_guard_rejects_invalid_weight(tmp_path: Path) -> None:
    fake = _fake_systemctl(tmp_path)
    env = os.environ.copy()
    env.update(
        {
            "SYSTEMCTL": str(fake),
            "FAKE_SYSTEMCTL_STATE": str(tmp_path / "state.txt"),
            "CI_RUNNER_CPU_WEIGHT": "0",
        }
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 3
    assert "out_of_range CPUWeight=0" in result.stderr

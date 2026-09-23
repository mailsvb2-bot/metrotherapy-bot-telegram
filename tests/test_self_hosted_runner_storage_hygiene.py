from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SELF_HOSTED_WORKFLOWS = (
    ".github/workflows/ruff.yml",
    ".github/workflows/ci-smoke.yml",
    ".github/workflows/critical-static.yml",
)


def test_self_hosted_python_jobs_do_not_persist_setup_python_toolcache() -> None:
    for relative in SELF_HOSTED_WORKFLOWS:
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "runs-on: [self-hosted, Linux, X64, metrotherapy-ci]" in source
        assert "actions/setup-python@" not in source
        assert 'python3 -m venv "$RUNNER_TEMP/venv"' in source
        assert "--no-cache-dir" in source

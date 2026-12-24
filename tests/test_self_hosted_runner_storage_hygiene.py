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


def test_ci_jobs_allocate_unique_runner_owned_storage(tmp_path: Path) -> None:
    import subprocess

    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    script = ROOT / "scripts/prepare_ci_job_paths.sh"
    temporary = tmp_path / "runner temp"
    temporary.mkdir()
    roots = set()
    for job, plan in workflow["jobs"].items():
        assert "TMPDIR" not in plan["env"] and "METRO_DATA_DIR" not in plan["env"]
        steps = [step["name"] for step in plan["steps"]]
        assert steps.index("Checkout") < steps.index("Prepare isolated runner-owned job storage") < steps.index("Use system Python 3.12")
        for attempt in ("1", "1", "2"):
            import os

            env_file = tmp_path / "github-env"
            env_file.write_text("", encoding="utf-8")
            env = {**os.environ, "RUNNER_TEMP": str(temporary), "GITHUB_ENV": str(env_file),
                   "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": attempt, "GITHUB_JOB": job}
            subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)
            values = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
            data, pytest_dir = Path(values["METRO_DATA_DIR"]), Path(values["TMPDIR"])
            assert data.is_dir() and pytest_dir.is_dir() and data.parent == pytest_dir.parent
            assert data.parent.parent == temporary and data.parent not in roots
            roots.add(data.parent)
            assert data.stat().st_mode & 0o777 == 0o700
        before = set(temporary.iterdir())
        env["GITHUB_JOB"] = "../foreign"
        blocked = subprocess.run(["bash", str(script)], env=env, check=False, capture_output=True)
        assert blocked.returncode == 2 and set(temporary.iterdir()) == before

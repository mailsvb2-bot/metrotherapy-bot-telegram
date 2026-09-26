from __future__ import annotations

import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_remote_main_topology.sh"


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def _prepare_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True, text=True)
    _git("config", "user.email", "ci@example.invalid", cwd=work)
    _git("config", "user.name", "CI", cwd=work)
    (work / "README.md").write_text("ok\n", encoding="utf-8")
    _git("add", "README.md", cwd=work)
    _git("commit", "-m", "init", cwd=work)
    _git("remote", "add", "origin", str(origin), cwd=work)
    _git("push", "-u", "origin", "main", cwd=work)
    return work, origin


def _run(work: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_NETWORK_TIMEOUT_SECONDS"] = "30"
    return subprocess.run(
        ["bash", str(SCRIPT), str(work)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_remote_main_topology_allows_active_pr_branches(tmp_path: Path) -> None:
    work, _origin = _prepare_repo(tmp_path)
    _git("checkout", "-b", "feature/live-pr", cwd=work)
    (work / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git("add", "feature.txt", cwd=work)
    _git("commit", "-m", "feature", cwd=work)
    _git("push", "-u", "origin", "feature/live-pr", cwd=work)

    result = _run(work)

    assert result.returncode == 0, result.stderr
    assert "REMOTE_TOPOLOGY_OK origin_main=" in result.stdout


def test_remote_main_topology_fails_when_origin_main_missing(tmp_path: Path) -> None:
    work, origin = _prepare_repo(tmp_path)
    subprocess.run(
        ["git", "--git-dir", str(origin), "update-ref", "-d", "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    )

    result = _run(work)

    assert result.returncode == 4
    assert "REMOTE_TOPOLOGY_FAILED" in result.stderr

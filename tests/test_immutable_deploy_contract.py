from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from scripts.check_deploy_governance import deploy_governance_problems
from scripts.check_release_hygiene import ALLOWED_ROOT_FILES

ROOT = Path(__file__).resolve().parents[1]


def _text(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_deploy_wrapper_has_no_mutable_runtime_logic() -> None:
    wrapper = _text("deploy.sh")

    assert "METROTHERAPY_ENV_FILE" in wrapper
    assert 'if [ ! -f "$ENV_FILE" ]' in wrapper
    assert "export PYTHONDONTWRITEBYTECODE=1" in wrapper
    assert "scripts/check_remote_main_topology.sh" in wrapper
    assert "scripts/immutable_deploy.sh" in wrapper
    assert wrapper.index('if [ ! -f "$ENV_FILE" ]') < wrapper.index(
        "scripts/check_remote_main_topology.sh"
    )
    assert wrapper.index("export PYTHONDONTWRITEBYTECODE=1") < wrapper.index(
        "scripts/immutable_deploy.sh"
    )
    assert ".venv/bin/python" not in wrapper
    assert "git reset" not in wrapper
    assert "pip install" not in wrapper
    assert 'git -C "$SOURCE_DIR" fetch --prune origin main' in wrapper
    assert 'git -C "$SOURCE_DIR" merge --ff-only origin/main' in wrapper
    assert "DEPLOY_BOOTSTRAPPED_SHA" in wrapper
    assert "DEPLOY_BOOTSTRAP_PID" in wrapper
    assert "re-exec updated wrapper" in wrapper
    assert wrapper.index("merge --ff-only origin/main") < wrapper.index(
        "scripts/immutable_deploy.sh"
    )


def test_deploy_bootstrap_sentinel_is_bound_to_current_reexec_pid() -> None:
    bash = shutil.which("bash")
    assert bash is not None
    wrapper = _text("deploy.sh")
    start = wrapper.index('if [ "$BOOTSTRAP_PID" != "$$" ]; then')
    end = wrapper.index("\nfi", start) + len("\nfi")
    guard = wrapper[start:end]

    stale = subprocess.run(
        [bash, "-c", f'BOOTSTRAPPED_SHA=stale; BOOTSTRAP_PID=1; {guard}; printf "%s" "$BOOTSTRAPPED_SHA"'],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert stale.returncode == 0, stale.stderr
    assert stale.stdout == ""

    legitimate = subprocess.run(
        [bash, "-c", f'BOOTSTRAPPED_SHA=expected; BOOTSTRAP_PID=$$; {guard}; printf "%s" "$BOOTSTRAPPED_SHA"'],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert legitimate.returncode == 0, legitimate.stderr
    assert legitimate.stdout == "expected"
    assert 'DEPLOY_BOOTSTRAP_PID="$$"' in wrapper


def test_deploy_bootstrap_allows_only_tree_identical_commit_drift(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    git = shutil.which("git")
    assert bash is not None
    assert git is not None

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.name", "Metrotherapy Test"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.email", "test@example.invalid"], cwd=repo, check=True)

    tracked = repo / "tracked.txt"
    tracked.write_text("stable\n", encoding="utf-8")
    subprocess.run([git, "add", "tracked.txt"], cwd=repo, check=True)
    subprocess.run([git, "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    subprocess.run([git, "commit", "--allow-empty", "-qm", "audit"], cwd=repo, check=True)
    audit = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    tracked.write_text("changed\n", encoding="utf-8")
    subprocess.run([git, "commit", "-qam", "code change"], cwd=repo, check=True)
    changed = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    wrapper = _text("deploy.sh")
    start = wrapper.index("same_git_tree() {")
    end = wrapper.index("\n}\n", start) + len("\n}")
    helper = wrapper[start:end]

    script = (
        f'SOURCE_DIR="{repo}"; {helper}; '
        f'same_git_tree "{base}" "{audit}"; same=$?; '
        f'if same_git_tree "{audit}" "{changed}"; then changed_same=0; else changed_same=$?; fi; '
        'printf "%s %s" "$same" "$changed_same"'
    )
    completed = subprocess.run(
        [bash, "-c", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "0 1"


def test_immutable_deploy_governance_is_closed() -> None:
    assert deploy_governance_problems() == []


def test_builder_creates_per_sha_hash_locked_release() -> None:
    builder = _text("scripts/build_immutable_release.sh")

    assert 'FINAL_DIR="$RELEASES_DIR/$SHA"' in builder
    assert 'git -C "$SOURCE_DIR" archive --format=tar "$SHA"' in builder
    assert '"$SYSTEM_PYTHON" -m venv "$BUILD_DIR/.venv"' in builder
    assert "--no-compile --require-hashes" in builder
    assert 'tree-digest "$BUILD_DIR"' in builder
    assert 'chmod 0755 "$BUILD_DIR"' in builder
    assert "not path.is_symlink()" in builder
    assert 'mv "$BUILD_DIR" "$FINAL_DIR"' in builder
    assert '"$SYSTEM_PYTHON" "$MANAGER" validate "$FINAL_DIR"' in builder
    assert 'rm -rf "$BUILD_DIR"' in builder


def test_builder_publishes_content_addressed_audio_assets() -> None:
    builder = _text("scripts/build_immutable_release.sh")

    assert 'AUDIO_RELEASES_DIR="${AUDIO_RELEASES_DIR:-$(dirname "$RUNTIME_ROOT")/audio-releases}"' in builder
    assert 'AUDIO_BUILD_DIR="$(mktemp -d "$AUDIO_RELEASES_DIR/.build-audio.XXXXXX")"' in builder
    assert 'cp -a "$AUDIO_SOURCE_DIR/." "$AUDIO_BUILD_DIR/"' in builder
    assert '"$SYSTEM_PYTHON" "$AUDIO_MANAGER" seal "$AUDIO_BUILD_DIR"' in builder
    assert 'from services.validators.audio import validate_demo_audio, validate_full_audio' in builder
    assert 'AUDIO_DIR="$AUDIO_BUILD_DIR/full"' in builder
    assert 'DEMO_DIR="$AUDIO_BUILD_DIR/demo"' in builder
    assert builder.index('validate_full_audio(strict=True, allow_skip=False)') < builder.index('seal "$AUDIO_BUILD_DIR"')
    assert 'AUDIO_ASSET_DIR="$AUDIO_RELEASES_DIR/$AUDIO_ASSET_SHA256"' in builder
    assert 'ln -s "$AUDIO_ASSET_DIR" "$BUILD_DIR/audio"' in builder
    assert "write-release-pointer" in builder
    assert 'chmod 0750 "$AUDIO_RELEASES_DIR"' in builder
    assert 'chmod -R a+rX' not in builder
    assert 'cp -a "$SOURCE_DIR/audio/." "$SHARED_AUDIO_DIR/"' not in builder


def test_immutable_deploy_orders_switch_gate_proof_and_marker() -> None:
    deploy = _text("scripts/immutable_deploy.sh")
    pipeline = deploy.index("sync_deploy_webhook_service\n")
    expand = deploy.index('validate_candidate_and_expand_schema "$CANDIDATE_DIR"', pipeline)
    compatibility = deploy.index(
        'verify_previous_release_on_expanded_schema "$CURRENT_RELEASE_DIR"',
        expand,
    )
    switch = deploy.index('if [ "$NEW_SHA" != "$OLD_RUNTIME_SHA" ]', compatibility)
    restart = deploy.index("restart_runtime_and_wait", switch)
    gate = deploy.index('"$CURRENT_LINK/scripts/production_gate.py"', restart)
    proof = deploy.index('"$SYSTEM_PYTHON" "$RELEASE_MANAGER" write-proof', gate)
    marker = deploy.index('record_successful_deployed_sha "$NEW_SHA"', proof)

    assert expand < compatibility < switch < restart < gate < proof < marker
    assert "--require-hashes" not in deploy
    assert "post_deploy_verify.py --skip-pytest" not in deploy


def test_rollback_switches_symlink_before_restart() -> None:
    deploy = _text("scripts/immutable_deploy.sh")
    rollback = deploy.index('"$SYSTEM_PYTHON" "$RELEASE_MANAGER" rollback')
    restart = deploy.index('systemctl restart "$SERVICE_NAME"', rollback)

    assert rollback < restart
    assert "git reset --hard" not in deploy
    assert 'PREVIOUS_LINK="${METRO_PREVIOUS_RELEASE_LINK:-$RUNTIME_ROOT/previous}"' in deploy


def test_previous_release_is_checked_after_expand_migrations() -> None:
    deploy = _text("scripts/immutable_deploy.sh")
    pipeline = deploy.index("sync_deploy_webhook_service\n")
    expand = deploy.index('validate_candidate_and_expand_schema "$CANDIDATE_DIR"', pipeline)
    compatibility = deploy.index(
        'verify_previous_release_on_expanded_schema "$CURRENT_RELEASE_DIR"',
        expand,
    )
    switch = deploy.index('if [ "$NEW_SHA" != "$OLD_RUNTIME_SHA" ]', compatibility)

    assert expand < compatibility < switch
    assert "PREVIOUS_RELEASE_EXPANDED_SCHEMA_OK" in deploy


def test_deployed_sha_is_not_written_by_preflight_or_rollback() -> None:
    deploy = _text("scripts/immutable_deploy.sh")

    assert deploy.count('record_successful_deployed_sha "$NEW_SHA"') == 1
    call = deploy.index('record_successful_deployed_sha "$NEW_SHA"')
    assert deploy.index("PRODUCTION_GATE_OK") < call
    rollback_region = deploy[deploy.index("rollback() {") : deploy.index("cleanup_old_releases() {")]
    assert "record_successful_deployed_sha" not in rollback_region


def test_systemd_template_executes_only_current_release() -> None:
    service = _text("deploy/metrotherapy.service")

    assert "WorkingDirectory=/var/lib/metrotherapy/runtime/current" in service
    assert (
        "ExecStart=/var/lib/metrotherapy/runtime/current/.venv/bin/python "
        "/var/lib/metrotherapy/runtime/current/main.py"
    ) in service
    assert "PYTHONDONTWRITEBYTECODE=1" in service
    assert "METRO_DB_ENGINE=postgres" in service
    assert "METRO_DB_ENGINE=sqlite" not in service
    assert "/opt/metrotherapy/.venv" not in service
    assert "/root/metrotherapy/.venv" not in service


def test_release_marker_is_a_canonical_hygiene_artifact() -> None:
    assert ".release.json" in ALLOWED_ROOT_FILES


def test_remote_topology_gate_is_read_only_and_exact() -> None:
    topology = _text("scripts/check_remote_main_topology.sh")

    assert "ls-remote --heads origin refs/heads/main" in topology
    assert 'main_name" != "refs/heads/main"' in topology
    assert '"${#main_sha}" -ne 40' in topology
    assert "REMOTE_TOPOLOGY_OK" in topology
    assert "git push" not in topology
    assert "deleteRef" not in topology


def test_candidate_validator_runs_with_release_guardrails() -> None:
    deploy = _text("scripts/immutable_deploy.sh")
    start = deploy.index("validate_candidate_and_expand_schema() {")
    end = deploy.index("verify_previous_release_on_expanded_schema() {", start)
    candidate = deploy[start:end]

    assert "VALIDATOR_RELEASE_MODE=1" in candidate
    assert "VALIDATOR_RELEASE_MODE=0" not in candidate
    assert "VALIDATOR_STRICT=1" in candidate
    assert "VALIDATOR_GUARDRAILS_STRICT=1" in candidate


def test_immutable_systemd_dropin_wins_over_legacy_override() -> None:
    deploy = _text("scripts/immutable_deploy.sh")

    assert "$SERVICE_NAME.d/zz-immutable-release.conf" in deploy
    assert "$SERVICE_NAME.d/immutable-release.conf" not in deploy
    assert "verify_immutable_systemd_effective_config" in deploy
    install = deploy.index('SYSTEMD_CHANGED="$(install_immutable_systemd_override)"')
    verify = deploy.index("verify_immutable_systemd_effective_config", install)
    restart = deploy.index("restart_runtime_and_wait", verify)
    assert install < verify < restart





def test_deploy_wrapper_reexecutes_after_fast_forward() -> None:
    wrapper = _text("deploy.sh")

    topology = wrapper.index("scripts/check_remote_main_topology.sh")
    fetch = wrapper.index("fetch --prune origin main", topology)
    merge = wrapper.index("merge --ff-only origin/main", fetch)
    reexec = wrapper.index("re-exec updated wrapper", merge)
    immutable = wrapper.index("scripts/immutable_deploy.sh", reexec)
    assert topology < fetch < merge < reexec < immutable


def test_local_branch_cleanup_does_not_fail_on_worktree_bound_branch(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    git = shutil.which("git")
    assert bash is not None
    assert git is not None

    repo = tmp_path / "repo"
    linked = tmp_path / "linked"
    repo.mkdir()
    subprocess.run([git, "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.name", "Metrotherapy Test"], cwd=repo, check=True)
    subprocess.run([git, "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "tracked.txt").write_text("stable\n", encoding="utf-8")
    subprocess.run([git, "add", "tracked.txt"], cwd=repo, check=True)
    subprocess.run([git, "commit", "-qm", "base"], cwd=repo, check=True)
    subprocess.run([git, "branch", "scratch"], cwd=repo, check=True)
    subprocess.run([git, "worktree", "add", "-q", str(linked), "scratch"], cwd=repo, check=True)

    deploy = _text("scripts/immutable_deploy.sh")
    start = deploy.index("require_single_local_main_branch() {")
    end = deploy.index("\n}\n", start) + len("\n}")
    helper = deploy[start:end]

    first = subprocess.run(
        [bash, "-c", f"cd {repo!s}; {helper}; require_single_local_main_branch"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert first.returncode == 0, first.stderr
    assert "IMMUTABLE_DEPLOY_LOCAL_BRANCH_IN_USE branch=scratch" in first.stderr
    branches = subprocess.check_output(
        [git, "for-each-ref", "--format=%(refname:short)", "refs/heads"],
        cwd=repo,
        text=True,
    ).split()
    assert set(branches) == {"main", "scratch"}

    subprocess.run([git, "worktree", "remove", "--force", str(linked)], cwd=repo, check=True)
    second = subprocess.run(
        [bash, "-c", f"cd {repo!s}; {helper}; require_single_local_main_branch"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert second.returncode == 0, second.stderr
    branches = subprocess.check_output(
        [git, "for-each-ref", "--format=%(refname:short)", "refs/heads"],
        cwd=repo,
        text=True,
    ).split()
    assert branches == ["main"]

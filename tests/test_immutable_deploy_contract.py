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


def test_historical_recovery_builds_archived_python_contract_only(tmp_path: Path) -> None:
    import os

    builder = _text("scripts/build_immutable_release.sh")
    start = builder.index("build_archived_chart_renderer() {")
    end = builder.index("\n}\n", start) + len("\n}")
    helper = builder[start:end]
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "services").mkdir()
    (archive / "services/charts.py").write_text("# archived legacy chart owner\n")
    (archive / "requirements.txt").write_text("matplotlib==3.8.4 \\\n    --hash=sha256:fixture\npillow==13.0.0 \\\n    --hash=sha256:fixture\n")
    py = tmp_path / "fixture-python"
    py.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CALL_LOG\"\n")
    py.chmod(0o755)
    log = tmp_path / "calls"
    env = {**os.environ, "BUILD_DIR": str(archive), "RELEASE_PYTHON": str(py),
           "LOCK_FILE": "requirements.txt", "SHA": "a" * 40, "CALL_LOG": str(log)}

    def build(mode):
        return subprocess.run(["bash", "-c", helper + "\nbuild_archived_chart_renderer"],
                              env={**env, "BUILD_MODE": mode}, text=True,
                              capture_output=True, check=False, timeout=10)

    legacy = build("--historical-recovery")
    assert legacy.returncode == 0 and "HISTORICAL_CHART_CONTRACT" in legacy.stdout
    assert not log.exists()
    assert build("candidate").returncode != 0  # no opt-out for new releases
    (archive / "scripts").mkdir()
    (archive / "scripts/build_chart_renderer.py").touch()
    assert build("--historical-recovery").returncode != 0  # partial migration
    assert not log.exists()
    (archive / "native/chart_renderer").mkdir(parents=True)
    (archive / "native/chart_renderer/Cargo.toml").touch()
    (archive / "services/chart_renderer.py").touch()
    assert build("candidate").returncode == 0
    assert build("--historical-recovery").returncode == 0
    assert log.read_text().splitlines() == [f"{archive}/scripts/build_chart_renderer.py --bootstrap"] * 2


def test_candidate_with_pending_gate_is_checked_before_production_repair(tmp_path: Path) -> None:
    import os

    wrapper = _text("deploy.sh")
    start = wrapper.index("require_candidate_admission_before_recovery() (")
    end = wrapper.index("\n)\n", start) + len("\n)")
    helper = wrapper[start:end]
    gate_call = wrapper.index("require_candidate_admission_before_recovery\n", end)
    assert gate_call < wrapper.index('bash "$RECOVERY_SCRIPT" repair "$SOURCE_DIR"', gate_call)
    assert gate_call < wrapper.index('bash "$WRITE_GUARD_SCRIPT" enforce', gate_call)
    assert gate_call < wrapper.index('"$PAYMENT_GUARD_MIGRATOR" --env-file', gate_call)
    current = tmp_path / "current"
    prior = tmp_path / ("b" * 40)
    prior.mkdir()
    current.symlink_to(prior, target_is_directory=True)
    token_file = tmp_path / "env"
    token_file.write_text("METRO_GITHUB_READ_TOKEN=fixture-only\n")
    py = tmp_path / "fixture-python"
    py.write_text("#!/bin/sh\n"
                  "test \"$METRO_GITHUB_READ_TOKEN\" = fixture-only || exit 9\n"
                  "if [ \"$4\" = --resolve-source-dir ]; then printf '%s\\n' \"$CANDIDATE\"; exit 0; fi\n"
                  "if [ \"$2\" = is-finalized ]; then test \"${FINALIZED:-0}\" = 1; exit $?; fi\n"
                  "printf 'GATE_CALL=%s\\n' \"$3\" >> \"$CALL_LOG\"\n"
                  "printf 'LIVE_E2E_GATE_FAILED workflow_pending live-messenger-e2e\\n' >&2\nexit 1\n")
    py.chmod(0o755)
    log = tmp_path / "gate-calls"
    env = {**os.environ, "SOURCE_DIR": str(tmp_path), "ENV_FILE": str(token_file),
           "SYSTEM_PYTHON": str(py), "CURRENT_LINK": str(current),
           "AFTER_SHA": "a" * 40, "CANDIDATE": "c" * 40, "CALL_LOG": str(log)}

    blocked = subprocess.run(["bash", "-ec", helper + "\nrequire_candidate_admission_before_recovery\n"
                              "echo REPAIR_WOULD_HAVE_RUN"], env=env, text=True,
                             capture_output=True, check=False, timeout=10)
    assert blocked.returncode == 1
    assert "workflow_pending" in blocked.stderr
    assert "REPAIR_WOULD_HAVE_RUN" not in blocked.stdout
    assert current.resolve() == prior
    assert log.read_text().strip() == "GATE_CALL=" + "c" * 40
    # Serving but not finalized is not a recorded successful release.
    unfinished = subprocess.run(["bash", "-ec", helper + "\nrequire_candidate_admission_before_recovery"],
                                env={**env, "CANDIDATE": "b" * 40}, text=True,
                                capture_output=True, check=False, timeout=10)
    assert unfinished.returncode == 1 and log.read_text().count("GATE_CALL") == 2
    # Repair of a verified installed release isn't a new switch.
    same = subprocess.run(["bash", "-ec", helper + "\nrequire_candidate_admission_before_recovery"],
                          env={**env, "CANDIDATE": "b" * 40, "FINALIZED": "1"}, text=True,
                          capture_output=True, check=False, timeout=10)
    assert same.returncode == 0 and log.read_text().count("GATE_CALL") == 2


def _sealed_fixture(folder: Path, sha: str) -> Path:
    import hashlib
    import json
    from scripts.immutable_release import release_tree_sha256
    release = folder / sha
    release.mkdir()
    (release / ".venv/bin").mkdir(parents=True)
    python = release / ".venv/bin/python"
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    (release / "main.py").write_text("pass\n")
    lock = release / "requirements.txt"
    lock.write_text("fixture\n")
    marker = {"sha":sha, "lock_file":lock.name,
              "lock_sha256":hashlib.sha256(lock.read_bytes()).hexdigest(),
              "tree_sha256":release_tree_sha256(release), "built_at_utc":"2026-12-24T00:00:00Z"}
    (release / ".release.json").write_text(json.dumps(marker))
    return release


def test_running_release_verification_distinguishes_current_link_from_actual_process(tmp_path: Path) -> None:
    import os
    import sys

    source = _text("scripts/immutable_deploy.sh")
    start = source.index("release_path_from_link() {")
    end = source.index("\n}\n", start) + len("\n}\n")
    path_helper = source[start:end]
    start = source.index("verify_running_release() {")
    end = source.index("\n}\n", start) + len("\n}\n")
    helper = source[start:end]
    expected = "a" * 40
    candidate = _sealed_fixture(tmp_path, expected)
    previous = _sealed_fixture(tmp_path, "b" * 40)
    current = tmp_path / "current"
    current.symlink_to(candidate, target_is_directory=True)
    children = [
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], cwd=folder)
        for folder in (candidate, previous)
    ]
    try:
        # Real /proc cwd, real symlink inspection and real sealed direct
        # directory validation. Only systemd's PID response is substituted.
        script = """
systemctl() {
  if [ -f "$PID_COUNTER" ]; then printf '%s\\n' "$SECOND_PID";
  else touch "$PID_COUNTER"; printf '%s\\n' "$TEST_PID"; fi
}
is_valid_sha() { [[ "$1" =~ ^[0-9a-f]{40}$ ]]; }
SERVICE_NAME=fixture
set -o pipefail
""" + path_helper + helper + '\nverify_running_release "$EXPECTED_SHA"'
        for pid, next_pid, sha, ok in (
            (children[0].pid, children[0].pid, expected, True),
            (children[1].pid, children[1].pid, expected, False),
            (children[0].pid, children[0].pid, "b" * 40, False),
            (children[0].pid, children[1].pid, expected, False),
            (0, 0, expected, False),
        ):
            counter=tmp_path/"pid-counter"
            counter.unlink(missing_ok=True)
            result = subprocess.run(
                ["bash", "-c", script], cwd=ROOT,
                env=os.environ | {
                    "TEST_PID": str(pid), "SECOND_PID":str(next_pid), "PID_COUNTER":str(counter),
                    "CURRENT_LINK":str(current), "SYSTEM_PYTHON":sys.executable,
                    "RELEASE_MANAGER":str(ROOT/"scripts/immutable_release.py"), "EXPECTED_SHA":sha,
                }, capture_output=True, text=True, timeout=5,
            )
            assert (result.returncode == 0) is ok, result.stderr
            assert ("IMMUTABLE_RUNNING_SHA_OK" in result.stdout) is ok
        # A corrupt sealed runtime cannot be made healthy by a matching PID.
        (candidate/"main.py").write_text("changed")
        counter.unlink()
        result=subprocess.run(["bash","-c",script],cwd=ROOT,
            env=os.environ | {"TEST_PID":str(children[0].pid),"SECOND_PID":str(children[0].pid),
              "PID_COUNTER":str(counter),"CURRENT_LINK":str(current),"SYSTEM_PYTHON":sys.executable,
              "RELEASE_MANAGER":str(ROOT/"scripts/immutable_release.py"),"EXPECTED_SHA":expected},
            capture_output=True,text=True,timeout=5)
        assert result.returncode != 0 and "IMMUTABLE_RUNNING_SHA_OK" not in result.stdout
    finally:
        for child in children:
            child.terminate()
            child.wait(timeout=5)


def test_running_but_unfinalized_release_needs_real_admission(tmp_path: Path) -> None:
    import json
    from scripts.immutable_release import is_release_finalized, write_deployment_proof

    sha="a"*40
    release=_sealed_fixture(tmp_path,sha)
    current=tmp_path/"current"
    current.symlink_to(release,target_is_directory=True)
    proof,marker=tmp_path/"proof.json",tmp_path/"deployed_sha"
    args=dict(current_link=current,proof_file=proof,deployed_sha_file=marker,expected_sha=sha)
    assert not is_release_finalized(**args)
    write_deployment_proof(proof_file=proof,current_link=current,previous_link=tmp_path/"previous",
        production_gate="PRODUCTION_GATE_OK",health_url="http://local/healthz",readiness_url="http://local/readyz",
        release_admission="owner_approved_manual",manual_approval_id="c"*32)
    assert not is_release_finalized(**args)
    marker.write_text("b"*40)
    assert not is_release_finalized(**args)
    marker.write_text(sha)
    assert is_release_finalized(**args)
    payload=json.loads(proof.read_text())
    payload["release_tree_sha256"]="wrong"
    proof.write_text(json.dumps(payload))
    assert not is_release_finalized(**args)


def test_running_release_check_precedes_success_record_and_validates_rollback() -> None:
    source = _text("scripts/immutable_deploy.sh")
    after = source.index('restart_runtime_and_wait\nverify_running_release "$NEW_SHA"')
    proof = source.index('write-proof', after)
    assert source.index('verify_running_release "$NEW_SHA"', after) < proof
    assert source.rindex('verify_running_release "$NEW_SHA"', after, proof) < proof
    assert 'verify_running_release "$OLD_RUNTIME_SHA"; then' in source
    assert "IMMUTABLE_DEPLOY_ROLLBACK_FAILED previous runtime not verified" in source

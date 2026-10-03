from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install_ci_runner_on_canonical_server.sh"
VERIFY = ROOT / "scripts" / "verify_ci_runner_identity.sh"
RESOURCE_GUARD = ROOT / "scripts" / "install_ci_runner_resource_guard.sh"


def test_canonical_runner_installer_is_host_pinned_and_replaces_old_registration() -> None:
    source = INSTALLER.read_text(encoding="utf-8")

    assert "147.45.146.112" in source
    assert "metrotherapy-ci-01" in source
    assert "metrotherapy-prod-147-45-146-112" in source
    assert "--replace" in source
    assert "api.ipify.org" in source
    assert "wrong host expected_ipv4=" in source


def test_runner_download_is_version_and_sha256_pinned() -> None:
    source = INSTALLER.read_text(encoding="utf-8")

    assert 'RUNNER_VERSION="${RUNNER_VERSION:-2.337.0}"' in source
    assert "70920811a4f8ad4328818682bca5c6469c1c942fab52448868071d0063816613" in source
    assert "sha256sum" in source


def test_registration_token_is_required_but_not_persisted() -> None:
    source = INSTALLER.read_text(encoding="utf-8")

    assert "GITHUB_RUNNER_TOKEN is required" in source
    assert "unset GITHUB_RUNNER_TOKEN" in source
    marker_write = source[source.index('cat >"$IDENTITY_FILE"') :]
    assert "GITHUB_RUNNER_TOKEN" not in marker_write


def test_installer_reuses_existing_resource_guard() -> None:
    source = INSTALLER.read_text(encoding="utf-8")
    guard = RESOURCE_GUARD.read_text(encoding="utf-8")

    assert "install_ci_runner_resource_guard.sh" in source
    assert "CPUWeight" in guard
    assert "IOWeight" in guard


def test_identity_guard_requires_canonical_host_label_and_active_service() -> None:
    source = VERIFY.read_text(encoding="utf-8")

    assert "prod-147-45-146-112" in source
    assert "metrotherapy-prod-147-45-146-112" in source
    assert "systemctl is-active --quiet" in source
    assert "CI_RUNNER_IDENTITY_OK" in source


def test_runner_shell_scripts_parse_with_bash() -> None:
    for script in (INSTALLER, VERIFY):
        subprocess.run(["bash", "-n", str(script)], check=True)


def test_registration_token_is_passed_via_environment_not_bash_command_text() -> None:
    source = INSTALLER.read_text(encoding="utf-8")
    registration = source[source.index('runuser -u "$RUNNER_USER" -- env') : source.index("unset GITHUB_RUNNER_TOKEN")]

    assert 'GITHUB_RUNNER_TOKEN="$GITHUB_RUNNER_TOKEN"' in registration
    assert "bash -lc '" in registration
    assert "--token \"$GITHUB_RUNNER_TOKEN\"" in registration
    assert "--token '$GITHUB_RUNNER_TOKEN'" not in registration

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "e2e_release_gate.py"
DEPLOY = ROOT / "scripts" / "immutable_deploy.sh"
WINDOWS = ROOT / ".github" / "workflows" / "live-messenger-e2e.yml"
MOBILE = ROOT / ".github" / "workflows" / "mobile-device-live-e2e.yml"
BROWSER = ROOT / "tools" / "live-e2e" / "tests" / "messenger-live.spec.mjs"
MOBILE_JOURNEY = ROOT / "scripts" / "mobile_live_journey.py"
SHA = "a" * 40


def _module():
    spec = importlib.util.spec_from_file_location("e2e_gate_contract", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_fetch(module, *, changed_sha: bool = False, skipped: bool = False,
                   pending: bool = False, absent: bool = False):
    def fetch(path: str):
        if "/actions/workflows/" in path:
            return {"workflow_runs": [{
                "id": 97 if "live-messenger" in path else 98,
                "head_sha": "b" * 40 if changed_sha else SHA,
                "event": "push",
                "created_at": "2026-11-20T07:00:00Z",
                "run_attempt": 1,
                "status": "in_progress" if pending else "completed",
                "conclusion": None if pending else "success",
            }]}
        names = (
            module.REQUIRED["live-messenger-e2e.yml"]
            if "/runs/97/" in path else module.REQUIRED["mobile-device-live-e2e.yml"]
        )
        if absent:
            names = names[1:]
        return {"jobs": [
            {"name": name, "status": "completed", "conclusion": "skipped" if skipped else "success"}
            for name in names
        ]}
    return fetch


def test_exact_sha_real_browser_and_mobile_jobs_succeed() -> None:
    module = _module()
    evidence = module.evaluate(SHA, fetch=_fixture_fetch(module))
    assert len(evidence) == 6
    assert "live / Windows 11 x64 / Telegram VK MAX" in evidence


@pytest.mark.parametrize("change", ("changed_sha", "skipped", "pending", "absent"))
def test_gate_fails_closed_without_exact_live_proof(change: str) -> None:
    module = _module()
    with pytest.raises(module.LiveReleaseBlocked):
        module.evaluate(SHA, fetch=_fixture_fetch(module, **{change: True}))


@pytest.mark.parametrize("sha", ("", "x" * 40, "0" * 40, "a" * 39))
def test_gate_rejects_invalid_release_identity(sha: str) -> None:
    module = _module()
    with pytest.raises(module.LiveReleaseBlocked, match="invalid_release_sha"):
        module.evaluate(sha, fetch=_fixture_fetch(module))


def test_mandatory_gate_is_before_release_build_and_switch() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    assert "scripts/e2e_release_gate.py" in source
    gate = source.index('"$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/e2e_release_gate.py"')
    build = source.index('build_release "$NEW_SHA"', gate)
    switch = source.index('"$RELEASE_MANAGER" switch', build)
    assert gate < build < switch
    assert 'if [ "$NEW_SHA" != "$OLD_RUNTIME_SHA" ]; then' in source


def test_real_messenger_workflows_have_no_silent_opt_out() -> None:
    browser = WINDOWS.read_text(encoding="utf-8")
    mobile = MOBILE.read_text(encoding="utf-8")
    for content, marker, disabled in (
        (browser, "METRO_LIVE_EXERCISE_AUDIO: '1'", "LIVE_MESSENGER_E2E_ENABLED"),
        (mobile, "METRO_MOBILE_EXERCISE_AUDIO: '1'", "LIVE_REQUIRED_MOBILE_E2E_ENABLED"),
    ):
        assert "if: github.ref == 'refs/heads/main'" in content
        assert marker in content
        assert disabled not in content
        assert "persist-credentials: false" in content


@pytest.mark.parametrize(
    ("workflow", "group"),
    [(WINDOWS, "live-messenger-e2e"), (MOBILE, "mobile-device-live-e2e")],
)
def test_device_workflows_keep_waiting_release_runs_without_overlapping_devices(
    workflow: Path, group: str,
) -> None:
    import yaml

    config = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    triggers = config["on"]
    # Per GitHub's push diff filtering, ** includes every changed path but
    # has no match against a tree-identical deployment audit commit.
    assert triggers["push"] == {"branches": ["main"], "paths": ["**"]}
    assert "workflow_dispatch" in triggers
    assert "schedule" in triggers
    # All triggers share the same group (and authenticated test profiles).
    # GitHub's default single pending slot silently replaces the prior run.
    assert config["concurrency"] == {
        "group": group,
        "queue": "max",
        "cancel-in-progress": "false",
    }


def test_audio_evidence_requires_attachment_not_text_only() -> None:
    browser = BROWSER.read_text(encoding="utf-8")
    mobile = MOBILE_JOURNEY.read_text(encoding="utf-8")
    assert "LIVE_AUDIO_ATTACHMENT_NOT_DELIVERED" in browser
    assert "LIVE_AUDIO_SELECTOR_MISSING" in browser
    assert "toBeGreaterThan(previousAudioCount)" in browser
    assert "LIVE_AUDIO_ATTACHMENT_NOT_DELIVERED" in mobile
    assert "before_audio_count" in mobile


@pytest.mark.parametrize(
    ("status", "conclusion", "reason"),
    [
        ("queued", None, "workflow_pending"),
        ("completed", "cancelled", "workflow_cancelled"),
        ("completed", "failure", "workflow_not_green"),
        ("provider-secret-status", "provider-secret-conclusion", "workflow_not_green"),
    ],
)
def test_messenger_gate_distinguishes_queue_from_cancellation_without_echoing_api(
    status, conclusion, reason
) -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        if "live-messenger-e2e.yml" in path:
            result["workflow_runs"][0].update(status=status, conclusion=conclusion)
        return result

    with pytest.raises(module.LiveReleaseBlocked) as exc:
        module.evaluate(SHA, fetch=fetch)
    assert str(exc.value) == f"{reason}:live-messenger-e2e.yml"

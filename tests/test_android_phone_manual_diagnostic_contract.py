from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANUAL = ROOT / ".github" / "workflows" / "android-phone-manual-diagnostic.yml"
MANDATORY = ROOT / ".github" / "workflows" / "mobile-device-live-e2e.yml"


def test_manual_android_diagnostic_uses_cmd_and_existing_canonical_harness() -> None:
    source = MANUAL.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in source
    assert "  push:" not in source
    assert "  schedule:" not in source
    assert "  pull_request:" not in source
    assert "github.ref == 'refs/heads/main'" in source
    assert "metrotherapy-android-phone-manual" in source
    assert "shell: cmd" in source
    assert "shell: pwsh" not in source
    assert "persist-credentials: false" in source
    for path in (
        "scripts/mobile_live_preflight.py",
        "scripts/mobile_live_journey.py",
        "scripts/mobile_live_summary.py",
    ):
        assert path in source
    assert "METRO_MOBILE_EXERCISE_AUDIO: '1'" in source


def test_mandatory_mobile_gate_remains_independent_of_manual_runner() -> None:
    source = MANDATORY.read_text(encoding="utf-8")
    assert "  push:" in source
    assert "  schedule:" not in source
    assert "metrotherapy-android-phone-candidate-live" in source
    assert "metrotherapy-android-phone-manual" not in source

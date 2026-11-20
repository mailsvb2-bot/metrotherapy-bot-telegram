import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "scripts" / "bootstrap_android_live_e2e.ps1"
PROBE = ROOT / "scripts" / "android_live_device_probe.py"
WINDOWS_WORKFLOW = ROOT / ".github" / "workflows" / "user-scenario-windows.yml"


def test_android_bootstrap_is_physical_device_first_and_winget_free() -> None:
    source = BOOTSTRAP.read_text(encoding="utf-8")

    assert "platform-tools-latest-windows.zip" in source
    assert "ro.kernel.qemu" in source
    assert 'StartsWith("emulator-")' in source
    assert "No authorized physical Android device found in adb" in source
    assert "winget" not in source.casefold()


def test_android_bootstrap_pins_current_appium_stack_and_adapts_old_android() -> None:
    source = BOOTSTRAP.read_text(encoding="utf-8")

    assert '$AppiumVersion = "3.7.0"' in source
    assert '$UiAutomator2ModernVersion = "8.7.0"' in source
    assert '"uiautomator2@5"' in source
    assert "if ($Api -ge 26)" in source
    assert '@("driver", "doctor", "uiautomator2")' in source
    assert "Node.js 22" in source


def test_android_bootstrap_uses_preinstalled_messengers_without_resetting_accounts() -> None:
    source = BOOTSTRAP.read_text(encoding="utf-8")

    for package_name in ("org.telegram.messenger", "com.vkontakte.android", "ru.oneme.app"):
        assert package_name in source
    assert '"appium:noReset" = $true' in source
    assert '"appium:appPackage"' in source
    assert '"appium:appActivity"' in source
    assert "Test-AppiumSession" in source
    for forbidden in ("otp", "recovery code", "payment credential"):
        assert forbidden not in source.casefold()


def test_android_bootstrap_generates_all_required_phone_device_checks() -> None:
    source = BOOTSTRAP.read_text(encoding="utf-8")
    probe = PROBE.read_text(encoding="utf-8")

    for check in ("notifications", "app_switch", "deep_link", "state_restore"):
        assert f'New-ProbeCommand "{check}"' in source
        assert check in probe
    assert "android.permission.POST_NOTIFICATIONS" in probe
    assert "android.settings.SETTINGS" in probe
    assert "android.intent.action.VIEW" in probe
    assert "KEYCODE_HOME" in probe


def test_android_probe_parses_and_windows_ci_parses_android_bootstrap() -> None:
    ast.parse(PROBE.read_text(encoding="utf-8"), filename=str(PROBE))
    workflow = WINDOWS_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/bootstrap_android_live_e2e.ps1" in workflow

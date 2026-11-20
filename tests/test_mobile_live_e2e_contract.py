import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "mobile-device-live-e2e.yml"
PREFLIGHT = ROOT / "scripts" / "mobile_live_preflight.py"
JOURNEY = ROOT / "scripts" / "mobile_live_journey.py"
SUMMARY = ROOT / "scripts" / "mobile_live_summary.py"


def test_mobile_device_workflow_separates_required_and_optional_tiers() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")

    assert "required-mobile:" in source
    assert "optional-mobile:" in source
    assert source.count("fail-fast: false") == 2
    assert "LIVE_REQUIRED_MOBILE_E2E_ENABLED" not in source
    assert "METRO_MOBILE_EXERCISE_AUDIO: '1'" in source
    assert "LIVE_OPTIONAL_DEVICE_E2E_ENABLED" in source
    assert "include_optional" in source

    required = (
        ("android-phone", "metrotherapy-android-phone-live"),
        ("android-tablet", "metrotherapy-android-tablet-live"),
        ("ios-iphone", "metrotherapy-ios-iphone-live"),
        ("ipados-ipad", "metrotherapy-ipados-ipad-live"),
    )
    optional = (
        ("harmony-phone", "metrotherapy-harmony-phone-live"),
        ("harmony-tablet", "metrotherapy-harmony-tablet-live"),
        ("fire-tablet", "metrotherapy-fire-tablet-live"),
        ("chromeos-tablet", "metrotherapy-chromeos-tablet-live"),
    )
    for target, label in (*required, *optional):
        assert f"target: {target}" in source
        assert f"runner_label: {label}" in source

    assert source.count("python scripts/mobile_live_preflight.py") == 2
    assert source.count("python scripts/mobile_live_journey.py") == 2
    assert source.count("python scripts/mobile_live_summary.py") == 2


def test_mobile_device_jobs_are_independent_and_never_run_on_pull_requests() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")

    assert "pull_request:" not in source
    assert "cancel-in-progress: false" in source
    assert source.count("max-parallel: 4") == 2
    assert "github.ref == 'refs/heads/main'" in source
    assert "persist-credentials: false" in source


def test_mobile_preflight_requires_real_devices_and_three_messengers() -> None:
    source = PREFLIGHT.read_text(encoding="utf-8")

    assert '"android-phone"' in source
    assert '"android-tablet"' in source
    assert '"ios-iphone"' in source
    assert '"ipados-ipad"' in source
    assert '"harmony-phone"' in source
    assert '"harmony-tablet"' in source
    assert '"fire-tablet"' in source
    assert '"chromeos-tablet"' in source
    assert '"adb"' in source
    assert '"xctrace"' in source
    assert '"hdc"' in source
    assert 'udid.startswith("emulator-")' in source
    assert '"ro.kernel.qemu"' in source
    assert '"== Simulators =="' in source
    assert "physical-device section" in source
    assert '"physical_device"' in source
    assert "_probe_declared_physical_device" in source
    assert '("telegram", "vk", "max")' in source
    assert "Appium endpoint is not healthy" in source
    assert 'payload["value"].get("ready") is not True' in source
    assert "Appium endpoint is reachable but not ready" in source
    assert "mobile live config missing required device checks" in source
    assert "mobile live config has malformed device checks" in source


def test_tablet_contract_covers_form_factor_risks() -> None:
    source = PREFLIGHT.read_text(encoding="utf-8")

    for check in (
        "portrait",
        "landscape",
        "resize",
        "soft_keyboard",
        "physical_keyboard",
        "background_return",
        "split_screen",
    ):
        assert f'"{check}"' in source
    assert '"touch"' in source


def test_phone_contract_covers_notifications_switching_deep_links_and_restore() -> None:
    source = PREFLIGHT.read_text(encoding="utf-8")

    for check in ("notifications", "app_switch", "deep_link", "state_restore"):
        assert f'"{check}"' in source


def test_mobile_journey_covers_real_messenger_semantics_without_money() -> None:
    source = JOURNEY.read_text(encoding="utf-8")

    assert 'MESSENGERS = ("telegram", "vk", "max")' in source
    assert "Настройки" in source
    assert "Посоветовать" in source
    assert "Мой прогресс" in source
    assert "Погода" in source
    assert "Тарифы" in source
    assert "Подарить" in source
    assert "Полный маршрут" in source
    assert "Попробовать бесплатно" in source
    assert "Прослушал" in source
    assert "TELEGRAM_DONE_BUTTON_MISSING" in source
    assert "successful_payment" not in source
    assert "refundPayment" not in source
    assert "screenshot" not in source.casefold()
    assert "video" not in source.casefold()


def test_harmony_can_use_native_command_driver_instead_of_android_emulation() -> None:
    preflight = PREFLIGHT.read_text(encoding="utf-8")
    journey = JOURNEY.read_text(encoding="utf-8")

    assert 'driver == "command"' in preflight
    assert "journey_command" in preflight
    assert 'elif driver == "command":' in journey
    assert "_run_command_driver" in journey
    assert "native mobile journey evidence missing" in journey
    assert "MOBILE_MESSENGER_OK target=" in journey
    assert "stdout=subprocess.PIPE" in journey


def test_mobile_device_python_files_parse() -> None:
    for path in (PREFLIGHT, JOURNEY, SUMMARY):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

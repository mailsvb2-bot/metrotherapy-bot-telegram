from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WINDOWS_WORKFLOW = ROOT / ".github" / "workflows" / "user-scenario-windows.yml"
LIVE_WORKFLOW = ROOT / ".github" / "workflows" / "live-messenger-e2e.yml"
LIVE_CONFIG = ROOT / "tools" / "live-e2e" / "playwright.config.mjs"
LIVE_SPEC = ROOT / "tools" / "live-e2e" / "tests" / "messenger-live.spec.mjs"
BOOTSTRAP = ROOT / "scripts" / "bootstrap_windows_live_e2e.ps1"
PACKAGE_JSON = ROOT / "tools" / "live-e2e" / "package.json"


def test_windows_matrix_runs_canonical_and_full_suites() -> None:
    source = WINDOWS_WORKFLOW.read_text(encoding="utf-8")

    assert "windows-latest" in source
    assert "GITHUB_HOSTED_WINDOWS_ENABLED" in source
    assert "WINDOWS11_SELF_HOSTED_ENABLED" in source
    assert "github.event_name == 'workflow_dispatch'" in source
    assert "github.event_name != 'pull_request'" in source
    assert "github.ref == 'refs/heads/main'" in source
    assert "runs-on: [self-hosted, Windows, X64, metrotherapy-live-e2e]" in source
    assert "Windows 11 x64" in source
    assert source.count("scripts/all_user_scenario_gate.py") == 2
    assert source.count("python -m pytest -q -p no:cacheprovider") == 2


def test_messenger_e2e_windows_10_is_required_windows_11_is_separate() -> None:
    source = LIVE_WORKFLOW.read_text(encoding="utf-8")

    assert "strategy:" in source
    assert "fail-fast: false" in source
    assert "max-parallel: 1" in source
    assert "os_key: windows10" in source
    assert "os_caption: Windows 10" in source
    assert "runner_label: metrotherapy-win10-candidate-live" in source
    assert "os_key: windows11" not in source
    assert "runner_label: metrotherapy-win11-live" not in source
    compatibility = (ROOT / ".github" / "workflows" / "extended-live-device-e2e.yml").read_text()
    assert "metrotherapy-win11-live" in compatibility
    assert "METRO_LIVE_EXPECTED_SHA: ${{ github.sha }}" in source
    assert "- ${{ matrix.runner_label }}" in source
    assert "Get-CimInstance Win32_OperatingSystem" in source
    assert "[regex]::Escape($expected)" in source
    assert "PROCESSOR_ARCHITECTURE" in source
    assert "METRO_LIVE_BROWSER_CHANNEL: 'chrome'" in source
    assert "LIVE_BROWSER_READY channel=chrome version=" in source
    assert "Installed Google Chrome required" in source
    assert "METRO_LIVE_BROWSER_CHANNEL = 'chrome'" in (
        ROOT / "docs" / "WINDOWS_LIVE_MESSENGER_E2E.md"
    ).read_text(encoding="utf-8")
    assert "LIVE_MESSENGER_E2E_ENABLED" not in source
    assert "github.ref == 'refs/heads/main'" in source
    assert "persist-credentials: false" in source
    assert "exercise_audio" in source
    assert "METRO_LIVE_EXERCISE_AUDIO" in source
    assert "METRO_LIVE_EXERCISE_AUDIO: '1'" in source


def test_messenger_e2e_does_not_upload_private_browser_artifacts() -> None:
    workflow = LIVE_WORKFLOW.read_text(encoding="utf-8")
    config = LIVE_CONFIG.read_text(encoding="utf-8")

    assert "upload-artifact" not in workflow
    assert "screenshot: 'off'" in config
    assert "video: 'off'" in config
    assert "trace: 'off'" in config


def test_messenger_e2e_covers_all_three_real_messenger_surfaces() -> None:
    source = LIVE_SPEC.read_text(encoding="utf-8")

    assert "['telegram', 'vk', 'max']" in source
    assert "Настройки" in source
    assert "Посоветовать" in source
    assert "Мой прогресс" in source
    assert "Погода" in source
    assert "Тарифы" in source
    assert "Подарить" in source
    assert "Полный маршрут" in source
    assert "Попробовать бесплатно" in source
    assert "demo_work" in source
    assert "Прослушал" in source
    assert "TELEGRAM_SCORE_BUTTON_MISSING" in source
    assert "Укажите местное время" in source


def test_messenger_e2e_never_automates_real_money_or_refund_confirmation() -> None:
    source = LIVE_SPEC.read_text(encoding="utf-8").casefold()

    forbidden = (
        "successful_payment",
        "createinvoicelink",
        "refundpayment",
        "yookassa_secret",
        "telegram_payment_charge_id",
        "provider_payment_charge_id",
    )
    for token in forbidden:
        assert token not in source


def test_windows_bootstrap_supports_and_labels_both_os_versions() -> None:
    source = BOOTSTRAP.read_text(encoding="utf-8")

    assert '[ValidateSet("10", "11")]' in source
    assert '[string]$WindowsVersion = "11"' in source
    assert '$expectedCaption = "Windows $WindowsVersion"' in source
    assert '$runnerLabel = "metrotherapy-win$WindowsVersion-live"' in source
    assert '$versionLabel = "windows$WindowsVersion-x64"' in source
    assert 'Install-WingetPackage "Git.Git"' in source
    assert 'Install-WingetPackage "Python.Python.3.12"' in source
    assert 'Install-WingetPackage "OpenJS.NodeJS.LTS"' in source
    assert 'Install-WingetPackage "Telegram.TelegramDesktop"' in source
    assert '"--labels", "metrotherapy-live-e2e,$runnerLabel,$versionLabel"' in source
    assert "actions-runner-win-x64" in source
    assert 'SecurityIdentifier]::new("S-1-5-18")' in source
    assert 'SecurityIdentifier]::new("S-1-5-32-544")' in source


def test_messenger_e2e_toolchain_is_pinned() -> None:
    source = PACKAGE_JSON.read_text(encoding="utf-8")

    assert '"@playwright/test": "1.63.0"' in source


def test_windows_matrix_parses_messenger_scripts_before_scenarios() -> None:
    source = WINDOWS_WORKFLOW.read_text(encoding="utf-8")

    assert "node --check tools/live-e2e/seed-profiles.mjs" in source
    assert "node --check tools/live-e2e/tests/messenger-live.spec.mjs" in source
    assert "System.Management.Automation.Language.Parser" in source

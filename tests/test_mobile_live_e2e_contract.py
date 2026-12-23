import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "mobile-device-live-e2e.yml"
PREFLIGHT = ROOT / "scripts" / "mobile_live_preflight.py"
JOURNEY = ROOT / "scripts" / "mobile_live_journey.py"
SUMMARY = ROOT / "scripts" / "mobile_live_summary.py"


def test_mobile_device_workflow_separates_required_and_optional_tiers() -> None:
    import yaml
    source = WORKFLOW.read_text(encoding="utf-8")
    config = yaml.load(source, Loader=yaml.BaseLoader)
    required = config["jobs"]["required-mobile"]
    assert set(config["jobs"]) == {"required-mobile"}
    assert [row["target"] for row in required["strategy"]["matrix"]["include"]] == ["android-phone"]
    assert required["strategy"]["matrix"]["include"][0]["runner_label"] == "metrotherapy-android-phone-candidate-live"
    assert required["env"]["METRO_MOBILE_EXERCISE_AUDIO"] == "1"
    assert required["env"]["METRO_LIVE_EXPECTED_SHA"] == "${{ github.sha }}"
    assert "LIVE_REQUIRED_MOBILE_E2E_ENABLED" not in source
    compatibility = (ROOT / ".github" / "workflows" / "extended-live-device-e2e.yml").read_text()
    extended = yaml.load(compatibility, Loader=yaml.BaseLoader)
    assert set(extended["on"]) == {"workflow_dispatch"}
    options = extended["on"]["workflow_dispatch"]["inputs"]["target"]["options"]
    for target in ("android-tablet", "ios-iphone", "ipados-ipad", "harmony-phone",
                   "harmony-tablet", "fire-tablet", "chromeos-tablet"):
        assert target in options
        assert target not in source
    for script in ("mobile_live_preflight.py", "mobile_live_journey.py", "mobile_live_summary.py"):
        assert source.count("python scripts/" + script) == 1
        assert compatibility.count("python scripts/" + script) == 1


def test_mobile_device_jobs_are_independent_and_never_run_on_pull_requests() -> None:
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "pull_request:" not in source
    assert "cancel-in-progress: false" in source
    assert "max-parallel: 1" in source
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


def test_native_menu_proof_uses_shared_specific_headings(monkeypatch) -> None:
    from scripts import mobile_live_journey as journey

    results = {}
    monkeypatch.setattr(journey, "_reset", lambda *args: None)

    def capture(_driver, _messenger, platform, _labels, action, fragments):
        results[platform, action] = fragments

    monkeypatch.setattr(journey, "_action", capture)
    for platform in journey.MESSENGERS:
        journey._safe_public_journey(object(), {}, platform)
    assert results["telegram", "settings"] == ("Мои настройки Метротерапии",)
    assert results["telegram", "progress"] == ("Анализ моего состояния",)
    assert "Выберите пакет практик" in results["telegram", "pay"]
    assert results["telegram", "gift"] == ("Подарить подписку — пакет практик",)
    for platform in ("vk", "max"):
        assert results[platform, "settings"] == ("Настройки канала",)
        assert results[platform, "progress"] == ("Мой прогресс и анализ состояния",)
        assert results[platform, "pay"] == ("Тарифы Метротерапии",)
        assert results[platform, "gift"] == ("Подарить Метротерапию",)


def _two_phone_config():
    return {
        "target": "android-phone",
        "device_udid": "phone-a",
        "platform_name": "Android",
        "appium_url": "http://127.0.0.1:4723",
        "messengers": {
            name: {"device_udid": udid, "capabilities": {
                "platformName": "Android", "appium:automationName": "UiAutomator2",
                "appium:udid": udid, "appium:noReset": True,
                "appium:appPackage": {"telegram": "org.telegram.messenger", "vk": "com.vkontakte.android", "max": "ru.oneme.app"}[name],
            }}
            for name, udid in (("telegram", "phone-a"), ("vk", "phone-a"), ("max", "phone-b"))
        },
        "device_checks": {"notifications": {"command": ["python", "notifications.py", "{device_udid}"]}},
    }


def test_two_physical_phone_journeys_bind_each_messenger_and_device_check(monkeypatch, capsys):
    from scripts import mobile_live_journey as journey

    config = _two_phone_config()
    sessions, checks, steps = [], [], []

    class Driver:
        def __init__(self, _url):
            pass

        def start(self, capabilities, *, expected_android_udid):
            sessions.append((capabilities["appium:udid"], expected_android_udid))

        def stop(self):
            steps.append("stop")

    monkeypatch.setattr(journey, "Appium", Driver)
    monkeypatch.setattr(journey, "expected_candidate_sha", lambda *_: "a" * 40)
    monkeypatch.setattr(journey, "playback_config", lambda *_: None)
    monkeypatch.setattr(journey, "_composer", lambda *_: None)
    monkeypatch.setattr(journey, "_prove_candidate_chat", lambda *_: steps.append("proof"))
    monkeypatch.setattr(journey, "_safe_public_journey", lambda *_: steps.append("menu"))
    monkeypatch.setattr(journey, "_audio_journey", lambda *args: steps.append(args[-1]))
    monkeypatch.setattr(journey, "_safe_command", lambda args: checks.append(args[-1]))
    journey._run_appium(config, True)
    assert sessions == [("phone-a", "phone-a"), ("phone-a", "phone-a"), ("phone-b", "phone-b")]
    assert checks == ["phone-a", "phone-a", "phone-b"]
    assert steps == ["proof", "menu", "telegram", "proof", "stop",
                     "proof", "menu", "vk", "proof", "stop",
                     "proof", "menu", "max", "proof", "stop"]
    assert capsys.readouterr().out.count("MOBILE_MESSENGER_OK") == 3


def test_preflight_probes_every_distinct_declared_phone(monkeypatch, capsys):
    import sys
    from scripts import mobile_live_preflight as preflight
    config = _two_phone_config()
    probes, installed = [], []
    monkeypatch.setattr(sys, "argv", ["preflight", "--target", "android-phone"])
    monkeypatch.setattr(preflight, "_load_config", lambda _: (Path("phone.json"), config))
    monkeypatch.setattr(preflight, "_probe_appium", lambda _: None)
    monkeypatch.setattr(preflight, "_probe_adb", probes.append)
    monkeypatch.setattr(preflight, "_probe_installed_android_app", lambda udid, package: installed.append((udid, package)))
    monkeypatch.setattr(preflight, "playback_config", lambda _: None)
    monkeypatch.setattr(preflight, "_validate_checks", lambda *_: None)
    assert preflight.main() == 0
    assert probes == ["phone-a", "phone-b"]
    assert installed == [("phone-a", "org.telegram.messenger"), ("phone-a", "com.vkontakte.android"), ("phone-b", "ru.oneme.app")]
    assert "physical_devices=2" in capsys.readouterr().out


def test_device_assignment_rejects_mismatch_and_unscoped_probes():
    import pytest
    from scripts.mobile_live_journey import appium_device_assignments, assigned_device_checks
    config = _two_phone_config()
    config["messengers"]["max"]["capabilities"]["appium:udid"] = "phone-a"
    with pytest.raises(RuntimeError, match="does not match"):
        appium_device_assignments(config)
    config["messengers"]["max"]["capabilities"]["appium:udid"] = "phone-b"
    config["device_checks"]["notifications"]["command"] = ["python", "probe.py"]
    with pytest.raises(RuntimeError, match="explicitly target"):
        assigned_device_checks(config, "max", "phone-b")
    config["messengers"]["max"].pop("device_udid")
    config["messengers"]["max"]["capabilities"]["appium:udid"] = "phone-a"
    assert appium_device_assignments(config) == dict.fromkeys(("telegram", "vk", "max"), "phone-a")
    assert assigned_device_checks(config, "max", "phone-a") == config["device_checks"]


def test_appium_session_rejects_a_different_device_before_any_ui_action(monkeypatch):
    import pytest
    from scripts.mobile_live_journey import Appium
    driver = Appium("http://127.0.0.1:4723")
    calls = []

    def request(method, path, *_args, **_kwargs):
        calls.append((method, path))
        if path == "/session":
            return {"sessionId": "session", "capabilities": {"deviceUDID": "different"}}
        return {}

    monkeypatch.setattr(driver, "request", request)
    with pytest.raises(RuntimeError, match="intended physical"):
        driver.start({"appium:udid": "phone-a"}, expected_android_udid="phone-a")
    assert calls == [("POST", "/session"), ("DELETE", "/session/session")]
    assert not driver.session_id


def test_android_target_cannot_select_non_android_session():
    import pytest
    from scripts.mobile_live_journey import appium_device_assignments
    config = _two_phone_config()
    config["platform_name"] = "iOS"
    with pytest.raises(RuntimeError, match="Android platform"):
        appium_device_assignments(config)
    config["platform_name"] = "Android"
    config["messengers"]["max"]["capabilities"]["platformName"] = "iOS"
    with pytest.raises(RuntimeError, match="Android Appium"):
        appium_device_assignments(config)


def test_second_phone_unavailable_preflight_fails_before_success(monkeypatch, capsys):
    import pytest
    import sys
    from scripts import mobile_live_preflight as preflight
    config = _two_phone_config()
    monkeypatch.setattr(sys, "argv", ["preflight", "--target", "android-phone"])
    monkeypatch.setattr(preflight, "_load_config", lambda _: (Path("phone.json"), config))

    def probe(udid):
        if udid == "phone-b":
            raise RuntimeError("configured physical device is not online in adb")

    monkeypatch.setattr(preflight, "_probe_adb", probe)
    with pytest.raises(RuntimeError, match="not online"):
        preflight.main()
    assert "MOBILE_LIVE_PREFLIGHT_OK" not in capsys.readouterr().out


def test_appium_echoed_request_is_not_actual_physical_identity(monkeypatch):
    import pytest
    from scripts.mobile_live_journey import Appium
    driver = Appium("http://127.0.0.1:4723")
    monkeypatch.setattr(driver, "request", lambda method, path, *_args, **_kwargs:
                        {"sessionId": "session", "capabilities": {"appium:udid": "phone-a"}} if path == "/session" else {})
    with pytest.raises(RuntimeError, match="intended physical"):
        driver.start({"appium:udid": "phone-a"}, expected_android_udid="phone-a")
    assert not driver.session_id


def test_connected_android_without_input_permission_is_not_ready(monkeypatch):
    import pytest
    from scripts import mobile_live_preflight as preflight
    monkeypatch.setattr(preflight.shutil, "which", lambda _: "adb.exe")
    calls = []
    def run(*args):
        calls.append(args)
        if args == ("adb", "devices"):
            return "phone-a\tdevice\n"
        if args[-1] == "ro.kernel.qemu":
            return "0"
        raise RuntimeError("command failed")
    monkeypatch.setattr(preflight, "_run", run)
    with pytest.raises(RuntimeError, match="rejects UI input"):
        preflight._probe_adb("phone-a")
    assert calls[-1] == ("adb", "-s", "phone-a", "shell", "input", "keyevent", "KEYCODE_UNKNOWN")


def test_android_preflight_rejects_missing_installed_app_and_destructive_capabilities(monkeypatch):
    import pytest
    from scripts import mobile_live_preflight as preflight
    from scripts.mobile_live_journey import android_app_package
    caps = {"appium:appPackage": "org.telegram.messenger", "appium:noReset": True}
    assert android_app_package(caps) == "org.telegram.messenger"
    for unsafe in ({"appium:noReset": False}, {"appium:fullReset": True}, {"appium:app": "test.apk"}, {"appPackage": "ru.oneme.app"}):
        with pytest.raises(RuntimeError):
            android_app_package({**caps, **unsafe})
    monkeypatch.setattr(preflight, "_run", lambda *_: "")
    with pytest.raises(RuntimeError, match="not installed"):
        preflight._probe_installed_android_app("phone-a", "org.telegram.messenger")
    monkeypatch.setattr(preflight, "_run", lambda *_: "package:/data/app/base.apk\n")
    preflight._probe_installed_android_app("phone-a", "org.telegram.messenger")

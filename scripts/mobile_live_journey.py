from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


MESSENGERS = ("telegram", "vk", "max")

SAFE_ACTIONS = (
    (("🧠 Настройки", "Настройки"), "settings", ()),
    (("📣 Посоветовать", "Посоветовать"), "share", ("Поделиться", "Куда хотите", "Посоветовать")),
    (("📈 Мой прогресс", "Мой прогресс"), "progress", ()),
    (("🌤 Погода", "Погода"), "weather", ("Погода",)),
    (("💳 Тарифы", "Тарифы"), "pay", ()),
    (("🎁 Подарить", "Подарить"), "gift", ()),
    (("🔐 Полный маршрут", "Полный маршрут"), "full", ("Полный маршрут",)),
)


def _config_path(target: str) -> Path:
    explicit = os.getenv("METRO_MOBILE_LIVE_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = Path(os.getenv("METRO_MOBILE_LIVE_HOME", str(Path.home() / "metrotherapy-mobile-e2e")))
    return home / "targets" / f"{target}.json"


def _load_config(target: str) -> dict[str, Any]:
    path = _config_path(target)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("target") != target:
        raise RuntimeError(f"target mismatch in {path}")
    return data


def android_app_package(capabilities: dict[str, Any]) -> str:
    """Use an installed, authenticated messenger; never reset or install it during acceptance."""
    def supplied(key: str) -> Any:
        plain, qualified = capabilities.get(key), capabilities.get("appium:" + key)
        if key in capabilities and "appium:" + key in capabilities and plain != qualified:
            raise RuntimeError("Android Appium capability aliases conflict")
        return qualified if "appium:" + key in capabilities else plain

    package = supplied("appPackage")
    if not isinstance(package, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package):
        raise RuntimeError("Android acceptance requires an explicit installed appPackage")
    if supplied("noReset") is not True or supplied("fullReset") not in (None, False) or supplied("app") is not None:
        raise RuntimeError("Android acceptance requires noReset=true and must not install or reset messenger apps")
    return package


def appium_device_assignments(config: dict[str, Any]) -> dict[str, str]:
    """Bind every messenger to a declared physical device, not Appium's default."""
    default = config.get("device_udid")
    if not isinstance(default, str) or not default.strip():
        raise RuntimeError("mobile live config requires device_udid")
    android = config.get("target") in {"android-phone", "android-tablet"}
    if android and str(config.get("platform_name", "Android")).casefold() != "android":
        raise RuntimeError("Android device acceptance requires Android platform_name")
    assignments = {}
    for name in MESSENGERS:
        messenger = config["messengers"][name]
        udid = messenger.get("device_udid", default)
        capabilities = messenger.get("capabilities")
        if not isinstance(udid, str) or not udid.strip():
            raise RuntimeError(f"{name} requires a physical device_udid")
        if not isinstance(capabilities, dict) or not capabilities:
            raise RuntimeError(f"{name} requires non-empty Appium capabilities")
        if android:
            if str(capabilities.get("platformName", "")).casefold() != "android":
                raise RuntimeError(f"{name} requires Android Appium capabilities")
            android_app_package(capabilities)
        for key in ("udid", "appium:udid"):
            if key in capabilities and capabilities[key] != udid:
                raise RuntimeError(f"{name} Appium capability does not match declared physical device")
        assignments[name] = udid
    if len(set(assignments.values())) > 1 and config.get("target") != "android-phone":
        raise RuntimeError("multi-device assignments are supported only for Android phone acceptance")
    return assignments


def assigned_device_checks(config: dict[str, Any], name: str, udid: str) -> dict[str, Any]:
    """Scope device-specific command probes to the phone used by this messenger."""
    checks = config.get("device_checks")
    if not isinstance(checks, dict):
        raise RuntimeError("device_checks missing")
    multiple = len(set(appium_device_assignments(config).values())) > 1
    scoped: dict[str, Any] = {}
    for check, spec in checks.items():
        if isinstance(spec, dict) and isinstance(spec.get("command"), list):
            command = spec["command"]
            if not all(isinstance(arg, str) for arg in command):
                raise RuntimeError(f"{name} device check {check} must contain string arguments")
            if multiple and "{device_udid}" not in command:
                raise RuntimeError(f"{name} device check {check} must explicitly target {{device_udid}}")
            scoped[check] = {**spec, "command": [udid if arg == "{device_udid}" else arg for arg in command]}
        else:
            scoped[check] = spec
    return scoped


def _safe_command(command: list[str]) -> None:
    if not command or not all(isinstance(part, str) and part for part in command):
        raise RuntimeError("device check command must be a non-empty string array")
    proc = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"device check command failed: {shlex.join(command[:2])} exit={proc.returncode}")


class Appium:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.session_id = ""

    def request(self, method: str, path: str, payload: Any | None = None, timeout: int = 30) -> Any:
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"Appium HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError("Appium endpoint unavailable") from exc
        decoded = json.loads(raw or "{}")
        if isinstance(decoded, dict) and decoded.get("value") is not None:
            return decoded["value"]
        return decoded

    def start(self, capabilities: dict[str, Any], *, expected_android_udid: str | None = None) -> None:
        value = self.request("POST", "/session", {"capabilities": {"alwaysMatch": capabilities}})
        if isinstance(value, dict):
            session_id = value.get("sessionId")
        else:
            session_id = None
        if not session_id:
            raise RuntimeError("Appium did not return sessionId")
        self.session_id = str(session_id)
        if expected_android_udid is not None:
            actual = value.get("capabilities")
            reported = [actual.get(key) for key in ("deviceUDID", "appium:deviceUDID", "udid", "appium:udid")
                        if isinstance(actual, dict) and actual.get(key)]
            actual_device = (actual.get("deviceUDID") or actual.get("appium:deviceUDID")) if isinstance(actual, dict) else None
            if actual_device != expected_android_udid or any(item != expected_android_udid for item in reported):
                self.stop()
                raise RuntimeError("Appium session did not confirm the intended physical Android device")

    def stop(self) -> None:
        if self.session_id:
            try:
                self.request("DELETE", f"/session/{self.session_id}")
            finally:
                self.session_id = ""

    def _path(self, suffix: str) -> str:
        if not self.session_id:
            raise RuntimeError("Appium session not started")
        return f"/session/{self.session_id}{suffix}"

    def source(self) -> str:
        value = self.request("GET", self._path("/source"), timeout=30)
        return str(value or "")

    def elements(self, using: str, value: str) -> list[str]:
        found = self.request("POST", self._path("/elements"), {"using": using, "value": value})
        result: list[str] = []
        if isinstance(found, list):
            for item in found:
                if not isinstance(item, dict):
                    continue
                element_id = item.get("element-6066-11e4-a52e-4f735466cecf") or item.get("ELEMENT")
                if element_id:
                    result.append(str(element_id))
        return result

    def child_elements(self, parent_id: str, using: str, value: str) -> list[str]:
        found = self.request("POST", self._path(f"/element/{parent_id}/elements"), {"using": using, "value": value})
        if not isinstance(found, list):
            return []
        return [str(item.get("element-6066-11e4-a52e-4f735466cecf") or item.get("ELEMENT"))
                for item in found if isinstance(item, dict)
                and (item.get("element-6066-11e4-a52e-4f735466cecf") or item.get("ELEMENT"))]

    def attribute(self, element_id: str, name: str) -> Any:
        return self.request("GET", self._path(f"/element/{element_id}/attribute/{name}"))

    def displayed(self, element_id: str) -> bool:
        try:
            return bool(self.request("GET", self._path(f"/element/{element_id}/displayed")))
        except RuntimeError:
            return False

    def find_visible(self, using: str, value: str) -> str | None:
        for element_id in reversed(self.elements(using, value)):
            if self.displayed(element_id):
                return element_id
        return None

    def click(self, element_id: str) -> None:
        self.request("POST", self._path(f"/element/{element_id}/click"), {})

    def clear(self, element_id: str) -> None:
        self.request("POST", self._path(f"/element/{element_id}/clear"), {})

    def send_keys(self, element_id: str, text: str) -> None:
        self.request(
            "POST",
            self._path(f"/element/{element_id}/value"),
            {"text": text, "value": list(text)},
        )

    def execute(self, script: str, args: list[Any] | None = None) -> Any:
        return self.request("POST", self._path("/execute/sync"), {"script": script, "args": args or []})

    def set_orientation(self, value: str) -> None:
        self.request("POST", self._path("/orientation"), {"orientation": value})


def _xpath_literal(text: str) -> str:
    if "'" not in text:
        return f"'{text}'"
    if '"' not in text:
        return f'"{text}"'
    parts = text.split("'")
    return "concat(" + ", \"'\", ".join(f"'{part}'" for part in parts) + ")"


def _label_xpath(label: str) -> str:
    value = _xpath_literal(label)
    return (
        "//*[contains(@text, " + value + ") or contains(@label, " + value + ") "
        "or contains(@name, " + value + ") or contains(@content-desc, " + value + ")]"
    )


def _occurrences(haystack: str, needle: str) -> int:
    return haystack.casefold().count(needle.casefold())


def _wait_new_fragment(driver: Appium, before: str, fragments: tuple[str, ...], timeout: int = 45) -> str:
    baseline = {fragment: _occurrences(before, fragment) for fragment in fragments}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = driver.source()
        for fragment in fragments:
            if _occurrences(current, fragment) > baseline[fragment]:
                return fragment
        time.sleep(0.75)
    raise RuntimeError("LIVE_REPLY_TIMEOUT: " + " | ".join(fragments))


def _locator(config: Any) -> tuple[str, str] | None:
    if not isinstance(config, dict):
        return None
    using = config.get("using")
    value = config.get("value")
    if isinstance(using, str) and using and isinstance(value, str) and value:
        return using, value
    return None


_PLAYBACK_ATTRS = frozenset({"text", "label", "value", "name", "content-desc"})
_PLAYBACK_FIELDS = ("audio_play_locator", "audio_pause_locator", "audio_elapsed_locator")


def playback_config(messenger: dict[str, Any]) -> tuple[tuple[str, str], tuple[str, str], tuple[str, str], str]:
    """Selectors must be relative to the newly received attachment, not the chat."""
    locators = []
    for key in _PLAYBACK_FIELDS:
        loc = _locator(messenger.get(key))
        if (loc is None or loc[0] != "xpath" or not loc[1].startswith(".//")
                or any(escape in loc[1] for escape in ("..", "|", "ancestor::", "following::", "preceding::", "parent::"))):
            raise RuntimeError("LIVE_AUDIO_RELATIVE_LOCATOR_REQUIRED: " + key)
        locators.append(loc)
    if len(set(locators)) != 3:
        raise RuntimeError("LIVE_AUDIO_DISTINCT_PLAYBACK_LOCATORS_REQUIRED")
    attr = messenger.get("audio_elapsed_attribute")
    if not isinstance(attr, str) or attr not in _PLAYBACK_ATTRS:
        raise RuntimeError("LIVE_AUDIO_ELAPSED_ATTRIBUTE_REQUIRED")
    return locators[0], locators[1], locators[2], attr


def _position_seconds(value: Any) -> int | None:
    # No countdown, duration label, percent, or arbitrary text: only an actual
    # elapsed clock from the configured player element. Do not log its content.
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,3}:)?[0-9]{1,3}:[0-5][0-9]", value.strip()):
        return None
    parts = [int(x) for x in value.strip().split(":")]
    if len(parts) == 3 and parts[1] >= 60:
        return None
    return sum(part * 60 ** i for i, part in enumerate(reversed(parts)))


def _unique_child(driver: Appium, attachment: str, locator: tuple[str, str]) -> str | None:
    visible = [e for e in driver.child_elements(attachment, *locator) if driver.displayed(e)]
    if len(visible) > 1:
        raise RuntimeError("LIVE_AUDIO_PLAYBACK_LOCATOR_AMBIGUOUS")
    return visible[0] if visible else None


def _new_audio_attachment(driver: Appium, locator: tuple[str, str], previous: list[str], timeout: float = 90) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = driver.elements(*locator)
        if len(current) > len(previous):
            fresh = [e for e in current if e not in previous and driver.displayed(e)]
            if len(fresh) > 1:
                raise RuntimeError("LIVE_AUDIO_NEW_ATTACHMENT_AMBIGUOUS")
            if len(fresh) == 1:
                return fresh[0]
        time.sleep(0.75)
    raise RuntimeError("LIVE_AUDIO_ATTACHMENT_NOT_DELIVERED")


def _prove_audio_playback(driver: Appium, messenger: dict[str, Any], attachment: str, *, timeout: float = 25) -> None:
    play, pause, elapsed, attr = playback_config(messenger)
    def position() -> int | None:
        element = _unique_child(driver, attachment, elapsed)
        return _position_seconds(driver.attribute(element, attr)) if element else None

    start_button = _unique_child(driver, attachment, play)
    baseline = position()
    if start_button is None or baseline is None or baseline > 2 or _unique_child(driver, attachment, pause):
        raise RuntimeError("LIVE_AUDIO_FRESH_STOPPED_PLAYER_NOT_PROVEN")
    driver.click(start_button)
    started = time.monotonic()
    last = baseline
    advances = 0
    try:
        deadline = started + timeout
        while time.monotonic() < deadline:
            now = time.monotonic()
            playing = _unique_child(driver, attachment, pause)
            if playing is not None:
                current = position()
                if current is not None:
                    if current < last or current - baseline > now - started + 2:
                        raise RuntimeError("LIVE_AUDIO_ELAPSED_CLOCK_INVALID")
                    if current > last:
                        advances += 1
                        last = current
                    if current - baseline >= 3 and advances >= 2 and now - started >= 2.5:
                        break
            time.sleep(0.5)
        else:
            raise RuntimeError("LIVE_AUDIO_PLAYBACK_PROGRESS_NOT_PROVEN")
    finally:
        # Stop only this attachment's player; never interact with another chat or
        # attachment. No proof of audible speaker output is inferred from UI.
        try:
            stop_button = _unique_child(driver, attachment, pause)
            if stop_button is not None:
                driver.click(stop_button)
        except RuntimeError:
            pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if _unique_child(driver, attachment, pause) is None and _unique_child(driver, attachment, play):
            return
        time.sleep(0.5)
    raise RuntimeError("LIVE_AUDIO_PLAYER_STOP_NOT_PROVEN")


def _composer(driver: Appium, messenger: dict[str, Any], platform_name: str) -> str:
    explicit = _locator(messenger.get("composer"))
    candidates: list[tuple[str, str]] = []
    if explicit:
        candidates.append(explicit)
    if platform_name.casefold() in {"ios", "ipados"}:
        candidates.extend(
            [
                ("xpath", "//XCUIElementTypeTextView"),
                ("xpath", "//XCUIElementTypeTextField"),
            ]
        )
    else:
        candidates.append(("xpath", "//android.widget.EditText"))
    for using, value in candidates:
        element = driver.find_visible(using, value)
        if element:
            return element
    raise RuntimeError("AUTH_REQUIRED_OR_UI_CHANGED: message composer not found")


def _click_labels(driver: Appium, labels: tuple[str, ...]) -> bool:
    for label in labels:
        element = driver.find_visible("xpath", _label_xpath(label))
        if element:
            driver.click(element)
            return True
    return False


def _send_text(driver: Appium, messenger: dict[str, Any], platform_name: str, text: str) -> None:
    element = _composer(driver, messenger, platform_name)
    try:
        driver.clear(element)
    except RuntimeError:
        pass
    driver.send_keys(element, text)

    explicit = _locator(messenger.get("send_button"))
    if explicit:
        button = driver.find_visible(*explicit)
        if not button:
            raise RuntimeError("SEND_BUTTON_MISSING")
        driver.click(button)
        return

    if _click_labels(driver, ("Отправить", "Send")):
        return

    if platform_name.casefold() not in {"ios", "ipados"}:
        try:
            driver.execute("mobile: performEditorAction", [{"action": "send"}])
            return
        except RuntimeError:
            pass

    driver.send_keys(element, "\n")


def _reset(driver: Appium, messenger: dict[str, Any], platform_name: str) -> None:
    before = driver.source()
    _send_text(driver, messenger, platform_name, "/start")
    _wait_new_fragment(driver, before, ("Главное меню", "Метротерап", "бесплатная практика"), 60)


def _action(
    driver: Appium,
    messenger: dict[str, Any],
    platform_name: str,
    labels: tuple[str, ...],
    fallback: str,
    expected: tuple[str, ...],
) -> None:
    before = driver.source()
    if not _click_labels(driver, labels):
        _send_text(driver, messenger, platform_name, fallback)
    _wait_new_fragment(driver, before, expected, 60)


def _safe_public_journey(driver: Appium, messenger: dict[str, Any], platform_name: str) -> None:
    _reset(driver, messenger, platform_name)
    expectations = json.loads((Path(__file__).resolve().parents[1] / "tools" / "live-e2e" / "public-menu-expectations.json").read_text(encoding="utf-8"))
    for labels, fallback, expected in SAFE_ACTIONS:
        if not expected:
            fragments = expectations.get(platform_name, {}).get(fallback)
            if not isinstance(fragments, list) or not fragments or any(not isinstance(item, str) or not item.strip() for item in fragments):
                raise RuntimeError("PUBLIC_MENU_PROOF_MISSING")
            expected = tuple(fragments)
        _action(driver, messenger, platform_name, labels, fallback, expected)
        _reset(driver, messenger, platform_name)


def _timezone_name(source: str) -> str:
    matches = re.findall(r"Часовой пояс:\s*([A-Za-z_+\-]+/[A-Za-z_+\-]+)", source)
    return matches[-1] if matches else "Europe/Moscow"


def _local_hhmm(zone: str, minutes: int) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        now = dt.datetime.now(tz=ZoneInfo(zone))
    except (ZoneInfoNotFoundError, ValueError):
        now = dt.datetime.now(dt.timezone.utc)
    return (now + dt.timedelta(minutes=minutes)).strftime("%H:%M")


def _audio_journey(driver: Appium, messenger: dict[str, Any], platform_name: str, messenger_name: str) -> None:
    _reset(driver, messenger, platform_name)
    _action(
        driver,
        messenger,
        platform_name,
        ("🌿 Попробовать бесплатно", "🟢 Сначала бесплатная практика", "Попробовать бесплатно"),
        "demo",
        ("Бесплатная практика",),
    )
    if messenger_name == "telegram":
        _action(
            driver,
            messenger,
            platform_name,
            ("🚗 Практика на утро / дорогу", "Практика на утро / дорогу"),
            "demo_work",
            ("Укажите местное время",),
        )
        zone = _timezone_name(driver.source())
        before = driver.source()
        _send_text(driver, messenger, platform_name, _local_hhmm(zone, 2))
        _wait_new_fragment(driver, before, ("пришлю демо-транс", "напомню"), 60)
        before = driver.source()
        _wait_new_fragment(
            driver,
            before,
            ("оцените своё состояние", "Перед прослушиванием", "оцените состояние"),
            240,
        )
    else:
        _action(
            driver,
            messenger,
            platform_name,
            ("🚗 Практика на утро / дорогу", "Практика на утро / дорогу"),
            "demo_work",
            ("оцените состояние", "Перед"),
        )

    audio_locator = _locator(messenger.get("audio_attachment_locator"))
    if audio_locator is None:
        raise RuntimeError("LIVE_AUDIO_ATTACHMENT_LOCATOR_MISSING: " + messenger_name)
    playback_config(messenger)
    before_audio = driver.elements(*audio_locator)
    before = driver.source()
    if not _click_labels(driver, ("0",)):
        _send_text(driver, messenger, platform_name, "0")
    _wait_new_fragment(driver, before, ("аудио", "аудиотранс", "Прослушал"), 90)
    attachment = _new_audio_attachment(driver, audio_locator, before_audio)
    _prove_audio_playback(driver, messenger, attachment)

    before = driver.source()
    if not _click_labels(driver, ("✅ Прослушал", "Прослушал")):
        if messenger_name == "telegram":
            raise RuntimeError("TELEGRAM_DONE_BUTTON_MISSING")
        _send_text(driver, messenger, platform_name, "done")
    _wait_new_fragment(driver, before, ("ПОСЛЕ", "после прослушивания"), 60)

    before = driver.source()
    if not _click_labels(driver, ("0",)):
        _send_text(driver, messenger, platform_name, "0")
    _wait_new_fragment(driver, before, ("сохранил", "изменение состояния", "Главное меню"), 60)


def _run_check(driver: Appium | None, name: str, spec: Any) -> None:
    if isinstance(spec, dict) and isinstance(spec.get("command"), list):
        _safe_command(spec["command"])
        return
    if not isinstance(spec, dict) or not isinstance(spec.get("builtin"), str):
        raise RuntimeError(f"device check {name!r} must define command or builtin")
    builtin = spec["builtin"]
    if driver is None:
        raise RuntimeError(f"device check {name!r} requires Appium")
    if builtin == "portrait":
        driver.set_orientation("PORTRAIT")
    elif builtin == "landscape":
        driver.set_orientation("LANDSCAPE")
    elif builtin == "background_return":
        driver.execute("mobile: backgroundApp", [{"seconds": 2}])
    elif builtin == "covered-by-journey":
        return
    else:
        raise RuntimeError(f"unsupported builtin device check: {builtin}")


def _run_device_checks(driver: Appium | None, config: dict[str, Any]) -> None:
    checks = config.get("device_checks")
    if not isinstance(checks, dict):
        raise RuntimeError("device_checks missing")
    for name, spec in checks.items():
        _run_check(driver, str(name), spec)


def expected_candidate_sha(config: dict[str, Any], exercise_audio: bool) -> str | None:
    expected = os.getenv("METRO_LIVE_EXPECTED_SHA", "")
    if not expected:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", expected) or expected == "0" * 40:
        raise RuntimeError("INVALID_CANDIDATE_SHA")
    if (config.get("environment") != "isolated-candidate" or config.get("release_sha") != expected
            or not os.getenv("METRO_MOBILE_LIVE_CONFIG") or not exercise_audio
            or str(config.get("driver", "appium")).casefold() != "appium"
            or (os.getenv("GITHUB_SHA") and os.getenv("GITHUB_SHA") != expected)):
        raise RuntimeError("CANDIDATE_CONFIG_MISMATCH: use separate stage chats and full Appium audio")
    return expected


def _prove_candidate_chat(driver: Appium, messenger: dict[str, Any], platform_name: str, expected: str) -> None:
    nonce = secrets.token_hex(12)
    before = driver.source()
    _send_text(driver, messenger, platform_name, "/start release_probe_" + nonce)
    _wait_new_fragment(driver, before, (f"METRO_CANDIDATE_PROOF {nonce} {expected}",), 45)


def _run_appium(config: dict[str, Any], exercise_audio: bool) -> None:
    candidate = expected_candidate_sha(config, exercise_audio)
    appium_url = str(config["appium_url"])
    platform_name = str(config.get("platform_name", "Android"))
    driver = Appium(appium_url)
    assignments = appium_device_assignments(config)
    if exercise_audio:
        for messenger_name in MESSENGERS:
            playback_config(config["messengers"][messenger_name])

    for messenger_name in MESSENGERS:
        messenger = config["messengers"][messenger_name]
        capabilities = dict(messenger["capabilities"])
        udid = assignments[messenger_name]
        capabilities.pop("udid", None)
        capabilities["appium:udid"] = udid
        scoped_checks = assigned_device_checks(config, messenger_name, udid)
        capabilities.setdefault("appium:noReset", True)
        capabilities.setdefault("appium:newCommandTimeout", 600)

        driver.start(capabilities, expected_android_udid=udid if platform_name.casefold() == "android" else None)
        try:
            _composer(driver, messenger, platform_name)
            if candidate:
                _prove_candidate_chat(driver, messenger, platform_name, candidate)
            _safe_public_journey(driver, messenger, platform_name)
            if exercise_audio:
                _audio_journey(driver, messenger, platform_name, messenger_name)
            _run_device_checks(driver, {**config, "device_checks": scoped_checks})
            if candidate:
                _prove_candidate_chat(driver, messenger, platform_name, candidate)
                print(f"MOBILE_CANDIDATE_CHAT_PROOF messenger={messenger_name} sha={candidate}")
            print(
                f"MOBILE_MESSENGER_OK target={config['target']} "
                f"messenger={messenger_name} audio={int(exercise_audio)}"
            )
        finally:
            driver.stop()


def _run_command_driver(config: dict[str, Any], exercise_audio: bool) -> None:
    _run_device_checks(None, config)
    command = list(config["journey_command"])
    env = os.environ.copy()
    env["METRO_MOBILE_EXERCISE_AUDIO"] = "1" if exercise_audio else "0"
    proc = subprocess.run(
        command,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"native mobile journey command failed: exit={proc.returncode}")
    output = proc.stdout or ""
    target = str(config["target"])
    for messenger_name in MESSENGERS:
        marker = f"MOBILE_MESSENGER_OK target={target} messenger={messenger_name} audio={int(exercise_audio)}"
        if marker not in output:
            raise RuntimeError(f"native mobile journey evidence missing: messenger={messenger_name}")
    print(f"MOBILE_NATIVE_JOURNEY_OK target={target} audio={int(exercise_audio)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    args = parser.parse_args()

    config = _load_config(args.target)
    exercise_audio = os.getenv("METRO_MOBILE_EXERCISE_AUDIO", "0") == "1"
    driver = str(config.get("driver", "appium")).casefold()
    expected_candidate_sha(config, exercise_audio)
    if args.target in ("android-phone", "android-tablet", "ios-iphone", "ipados-ipad") and driver != "appium":
        raise RuntimeError("required mobile live evidence must use Appium UI automation")

    if driver == "appium":
        _run_appium(config, exercise_audio)
    elif driver == "command":
        _run_command_driver(config, exercise_audio)
    else:
        raise RuntimeError(f"unsupported mobile live driver: {driver}")

    print(f"MOBILE_LIVE_E2E_OK target={args.target} messengers=3")
    return 0


if __name__ == "__main__":
    sys.exit(main())

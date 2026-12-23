from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    from scripts.mobile_live_journey import android_app_package, appium_device_assignments, assigned_device_checks, playback_config
except ModuleNotFoundError:  # direct script invocation on a runner
    from mobile_live_journey import android_app_package, appium_device_assignments, assigned_device_checks, playback_config  # type: ignore[no-redef]


TARGETS: dict[str, dict[str, Any]] = {
    "android-phone": {
        "transport": "adb",
        "form_factor": "phone",
        "required_checks": ["notifications", "app_switch", "deep_link", "state_restore"],
    },
    "android-tablet": {
        "transport": "adb",
        "form_factor": "tablet",
        "required_checks": [
            "portrait",
            "landscape",
            "resize",
            "soft_keyboard",
            "physical_keyboard",
            "background_return",
            "split_screen",
        ],
    },
    "ios-iphone": {
        "transport": "xctrace",
        "form_factor": "phone",
        "required_checks": ["notifications", "app_switch", "deep_link", "state_restore"],
    },
    "ipados-ipad": {
        "transport": "xctrace",
        "form_factor": "tablet",
        "required_checks": [
            "portrait",
            "landscape",
            "resize",
            "soft_keyboard",
            "physical_keyboard",
            "background_return",
            "split_screen",
        ],
    },
    "harmony-phone": {
        "transport": "hdc",
        "form_factor": "phone",
        "required_checks": ["physical_device", "notifications", "app_switch", "deep_link", "state_restore"],
    },
    "harmony-tablet": {
        "transport": "hdc",
        "form_factor": "tablet",
        "required_checks": [
            "physical_device",
            "portrait",
            "landscape",
            "resize",
            "soft_keyboard",
            "physical_keyboard",
            "background_return",
            "split_screen",
        ],
    },
    "fire-tablet": {
        "transport": "adb",
        "form_factor": "tablet",
        "required_checks": [
            "portrait",
            "landscape",
            "resize",
            "soft_keyboard",
            "physical_keyboard",
            "background_return",
            "split_screen",
        ],
    },
    "chromeos-tablet": {
        "transport": "adb",
        "form_factor": "tablet",
        "required_checks": [
            "portrait",
            "landscape",
            "resize",
            "touch",
            "soft_keyboard",
            "physical_keyboard",
            "background_return",
            "split_screen",
        ],
    },
}


def _run(*args: str) -> str:
    proc = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"command failed ({args[0]}), exit={proc.returncode}")
    return proc.stdout


def _config_path(target: str) -> Path:
    explicit = os.getenv("METRO_MOBILE_LIVE_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = Path(os.getenv("METRO_MOBILE_LIVE_HOME", str(Path.home() / "metrotherapy-mobile-e2e")))
    return home / "targets" / f"{target}.json"


def _load_config(target: str) -> tuple[Path, dict[str, Any]]:
    path = _config_path(target)
    if not path.is_file():
        raise RuntimeError(f"mobile live config missing for {target}: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("target") != target:
        raise RuntimeError(f"mobile live config target mismatch: expected={target!r}")
    if not isinstance(data.get("device_udid"), str) or not data["device_udid"].strip():
        raise RuntimeError("mobile live config requires device_udid")
    messengers = data.get("messengers")
    if not isinstance(messengers, dict):
        raise RuntimeError("mobile live config requires messengers mapping")
    missing = [name for name in ("telegram", "vk", "max") if name not in messengers]
    if missing:
        raise RuntimeError("mobile live config missing messengers: " + ",".join(missing))
    for name in ("telegram", "vk", "max"):
        messenger = messengers[name]
        if not isinstance(messenger, dict) or not _locator_audio_valid(messenger.get("audio_attachment_locator")):
            raise RuntimeError("mobile live config requires audio_attachment_locator: " + name)
    return path, data



def _locator_audio_valid(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("using"), str)
        and bool(value["using"].strip())
        and isinstance(value.get("value"), str)
        and bool(value["value"].strip())
    )


def _probe_adb(udid: str) -> None:
    if not shutil.which("adb"):
        raise RuntimeError("adb is required for this target")
    out = _run("adb", "devices")
    if f"{udid}\tdevice" not in out:
        raise RuntimeError("configured physical device is not online in adb")
    if udid.startswith("emulator-"):
        raise RuntimeError("Android emulator is not accepted as canonical live-device evidence")
    qemu = _run("adb", "-s", udid, "shell", "getprop", "ro.kernel.qemu").strip()
    if qemu == "1":
        raise RuntimeError("Android emulator is not accepted as canonical live-device evidence")
    # ADB state=device and Appium /status do not prove permitted UI input.
    # KEYCODE_UNKNOWN has no app action; Android still enforces the real
    # input-injection permission. Fail before starting a maintenance lease.
    try:
        result = _run("adb", "-s", udid, "shell", "input", "keyevent", "KEYCODE_UNKNOWN")
    except RuntimeError as exc:
        raise RuntimeError("Android device rejects UI input; verify USB debugging security settings before candidate testing") from exc
    if "SecurityException" in result or "INJECT_EVENTS" in result:
        raise RuntimeError("Android device rejects UI input; verify USB debugging security settings before candidate testing")


def _probe_installed_android_app(udid: str, package: str) -> None:
    try:
        result = _run("adb", "-s", udid, "shell", "pm", "path", package)
    except RuntimeError as exc:
        raise RuntimeError("configured Android messenger is not installed on its assigned physical device") from exc
    if not any(row.startswith("package:") for row in result.splitlines()):
        raise RuntimeError("configured Android messenger is not installed on its assigned physical device")


def _probe_hdc(udid: str) -> None:
    if not shutil.which("hdc"):
        raise RuntimeError("hdc is required for this HarmonyOS target")
    out = _run("hdc", "list", "targets")
    if udid not in out:
        raise RuntimeError("configured HarmonyOS device is not online in hdc")


def _probe_xctrace(udid: str) -> None:
    if platform.system() != "Darwin":
        raise RuntimeError("iPhone/iPad live runners require macOS")
    if not shutil.which("xcrun"):
        raise RuntimeError("xcrun is required for iPhone/iPad live runners")
    out = _run("xcrun", "xctrace", "list", "devices")
    if "== Devices ==" not in out or "== Simulators ==" not in out:
        raise RuntimeError("unrecognized xctrace device listing; refusing ambiguous live evidence")
    physical = out.split("== Simulators ==", 1)[0]
    if udid not in physical:
        raise RuntimeError("configured iPhone/iPad is not present in the physical-device section")


def _probe_declared_physical_device(data: dict[str, Any]) -> None:
    checks = data.get("device_checks")
    if not isinstance(checks, dict):
        raise RuntimeError("device_checks missing")
    spec = checks.get("physical_device")
    if not isinstance(spec, dict):
        raise RuntimeError("HarmonyOS live proof requires physical_device check")
    command = spec.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
        raise RuntimeError("HarmonyOS physical_device check requires a non-empty command array")
    _run(*command)


def _probe_appium(url: str) -> None:
    endpoint = url.rstrip("/") + "/status"
    try:
        with urllib.request.urlopen(endpoint, timeout=5) as response:
            if response.status >= 400:
                raise RuntimeError(f"Appium status returned HTTP {response.status}")
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Appium endpoint is not healthy") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("value"), dict):
        raise RuntimeError("Appium status response is malformed")
    if payload["value"].get("ready") is not True:
        raise RuntimeError("Appium endpoint is reachable but not ready")


def _validate_checks(target: str, data: dict[str, Any]) -> None:
    required = TARGETS[target]["required_checks"]
    declared = data.get("device_checks")
    if not isinstance(declared, dict):
        raise RuntimeError("mobile live config requires device_checks mapping")
    missing = [name for name in required if name not in declared]
    if missing:
        raise RuntimeError("mobile live config missing required device checks: " + ",".join(missing))
    malformed: list[str] = []
    for name in required:
        spec = declared[name]
        if not isinstance(spec, dict):
            malformed.append(name)
            continue
        has_command = isinstance(spec.get("command"), list) and bool(spec["command"])
        has_builtin = isinstance(spec.get("builtin"), str) and bool(spec["builtin"])
        if not (has_command or has_builtin):
            malformed.append(name)
    if malformed:
        raise RuntimeError("mobile live config has malformed device checks: " + ",".join(malformed))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True, choices=sorted(TARGETS))
    args = parser.parse_args()
    target = args.target
    definition = TARGETS[target]

    path, data = _load_config(target)
    transport = definition["transport"]
    driver = str(data.get("driver", "appium")).strip().lower()
    assignments = appium_device_assignments(data) if driver == "appium" else {}
    devices = sorted(set(assignments.values())) if assignments else [data["device_udid"].strip()]
    for udid in devices:
        if transport == "adb":
            _probe_adb(udid)
        elif transport == "hdc":
            _probe_hdc(udid)
        elif transport == "xctrace":
            _probe_xctrace(udid)
        else:
            raise RuntimeError(f"unsupported transport: {transport}")
    # Required Android/iOS proof must inspect the actual UI. The command
    # driver is reserved for optional native-platform contours.
    if target in ("android-phone", "android-tablet", "ios-iphone", "ipados-ipad") and driver != "appium":
        raise RuntimeError("required mobile live evidence must use Appium UI automation")
    if driver == "appium":
        appium_url = str(data.get("appium_url", "")).strip()
        if not appium_url:
            raise RuntimeError("appium driver requires appium_url")
        _probe_appium(appium_url)
        for name in ("telegram", "vk", "max"):
            capabilities = data["messengers"][name].get("capabilities")
            if not isinstance(capabilities, dict) or not capabilities:
                raise RuntimeError(f"{name} requires non-empty Appium capabilities")
            playback_config(data["messengers"][name])
            assigned_device_checks(data, name, assignments[name])
            if target in ("android-phone", "android-tablet"):
                _probe_installed_android_app(assignments[name], android_app_package(capabilities))
    elif driver == "command":
        command = data.get("journey_command")
        if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
            raise RuntimeError("command driver requires journey_command string array")
    else:
        raise RuntimeError(f"unsupported mobile live driver: {driver}")

    _validate_checks(target, data)
    if transport == "hdc":
        _probe_declared_physical_device(data)

    print(
        "MOBILE_LIVE_PREFLIGHT_OK "
        f"target={target} transport={transport} form_factor={definition['form_factor']} "
        f"messengers=3 physical_devices={len(devices)} config={path.name}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

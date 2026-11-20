from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _adb_path() -> str:
    android_home = os.getenv("ANDROID_HOME") or os.getenv("ANDROID_SDK_ROOT")
    if android_home:
        candidate = Path(android_home) / "platform-tools" / "adb.exe"
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("adb")
    if found:
        return found
    raise RuntimeError("adb is not available")


def _run(adb: str, udid: str, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        [adb, "-s", udid, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"adb command failed exit={proc.returncode}: {' '.join(args[:4])}")
    return proc.stdout or ""


def _foreground_package(adb: str, udid: str) -> str:
    for args in (
        ("shell", "dumpsys", "window", "windows"),
        ("shell", "dumpsys", "activity", "activities"),
    ):
        text = _run(adb, udid, *args)
        for pattern in (
            r"mCurrentFocus=.*?\s([A-Za-z0-9_.]+)/",
            r"mFocusedApp=.*?\s([A-Za-z0-9_.]+)/",
            r"mResumedActivity:.*?\s([A-Za-z0-9_.]+)/",
        ):
            match = re.search(pattern, text)
            if match:
                return match.group(1)
    raise RuntimeError("could not determine foreground Android package")


def _launch(adb: str, udid: str, package: str) -> None:
    _run(
        adb,
        udid,
        "shell",
        "monkey",
        "-p",
        package,
        "-c",
        "android.intent.category.LAUNCHER",
        "1",
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if _foreground_package(adb, udid) == package:
                return
        except RuntimeError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"package did not return to foreground: {package}")


def _assert_packages(adb: str, udid: str, packages: tuple[str, ...]) -> None:
    installed = _run(adb, udid, "shell", "pm", "list", "packages")
    for package in packages:
        if f"package:{package}" not in installed:
            raise RuntimeError(f"required messenger package disappeared: {package}")


def _check_notifications(adb: str, udid: str, packages: tuple[str, ...]) -> None:
    api = int(_run(adb, udid, "shell", "getprop", "ro.build.version.sdk").strip())
    if api < 33:
        print(f"ANDROID_DEVICE_CHECK_OK check=notifications api={api} runtime_permission=not_required")
        return
    for package in packages:
        result = _run(
            adb,
            udid,
            "shell",
            "pm",
            "check-permission",
            "android.permission.POST_NOTIFICATIONS",
            package,
            check=False,
        ).strip().casefold()
        if "granted" not in result:
            raise RuntimeError(f"notification permission is not granted for {package}: {result}")
    print(f"ANDROID_DEVICE_CHECK_OK check=notifications api={api} packages={len(packages)}")


def _check_app_switch(adb: str, udid: str, packages: tuple[str, ...]) -> None:
    current = _foreground_package(adb, udid)
    if current not in packages:
        raise RuntimeError(f"foreground package is not a configured messenger: {current}")
    _run(adb, udid, "shell", "am", "start", "-a", "android.settings.SETTINGS")
    time.sleep(1.0)
    switched = _foreground_package(adb, udid)
    if switched == current:
        raise RuntimeError("app switch did not leave the messenger")
    _launch(adb, udid, current)
    print(f"ANDROID_DEVICE_CHECK_OK check=app_switch package={current}")


def _check_state_restore(adb: str, udid: str, packages: tuple[str, ...]) -> None:
    current = _foreground_package(adb, udid)
    if current not in packages:
        raise RuntimeError(f"foreground package is not a configured messenger: {current}")
    _run(adb, udid, "shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(2.0)
    _launch(adb, udid, current)
    print(f"ANDROID_DEVICE_CHECK_OK check=state_restore package={current}")


def _check_deep_links(adb: str, udid: str, mapping: dict[str, str]) -> None:
    urls = {
        "telegram": "https://t.me/",
        "vk": "https://vk.com/",
        "max": "https://max.ru/",
    }
    for name, package in mapping.items():
        output = _run(
            adb,
            udid,
            "shell",
            "am",
            "start",
            "-W",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            urls[name],
            "-p",
            package,
            check=False,
        )
        lowered = output.casefold()
        if "error:" in lowered or "unable to resolve" in lowered:
            raise RuntimeError(f"deep link is not handled by {name}: {output.strip()[:300]}")
    print("ANDROID_DEVICE_CHECK_OK check=deep_link messengers=3")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        required=True,
        choices=("notifications", "app_switch", "deep_link", "state_restore"),
    )
    parser.add_argument("--udid", required=True)
    parser.add_argument("--telegram-package", required=True)
    parser.add_argument("--vk-package", required=True)
    parser.add_argument("--max-package", required=True)
    args = parser.parse_args()

    adb = _adb_path()
    packages = (args.telegram_package, args.vk_package, args.max_package)
    _assert_packages(adb, args.udid, packages)

    if args.check == "notifications":
        _check_notifications(adb, args.udid, packages)
    elif args.check == "app_switch":
        _check_app_switch(adb, args.udid, packages)
    elif args.check == "deep_link":
        _check_deep_links(
            adb,
            args.udid,
            {
                "telegram": args.telegram_package,
                "vk": args.vk_package,
                "max": args.max_package,
            },
        )
    elif args.check == "state_restore":
        _check_state_restore(adb, args.udid, packages)
    else:
        raise RuntimeError(f"unsupported check: {args.check}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

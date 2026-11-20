# Physical mobile and tablet live E2E

The canonical device strategy distinguishes required coverage from optional expansion.

## Required contours

These are the minimum physical-device live contours for product confidence:

1. Android phone — `metrotherapy-android-phone-live`
2. Android tablet — `metrotherapy-android-tablet-live`
3. iPhone / iOS — `metrotherapy-ios-iphone-live`
4. iPad / iPadOS — `metrotherapy-ipados-ipad-live`

Together with the independent Windows 10 and Windows 11 jobs, the required cross-device contour contains six live jobs.

## Optional expansion

These are separate physical-device contours that can be enabled after the required fleet is stable:

1. HarmonyOS phone — `metrotherapy-harmony-phone-live`
2. HarmonyOS tablet — `metrotherapy-harmony-tablet-live`
3. Fire OS tablet — `metrotherapy-fire-tablet-live`
4. ChromeOS convertible/tablet — `metrotherapy-chromeos-tablet-live`

If every optional contour is enabled, the project has ten independent live device jobs in total: two Windows, four required mobile/tablet and four optional mobile/tablet.

Samsung One UI, Xiaomi HyperOS, OPPO ColorOS, realme UI and similar Android vendor skins are not separate operating-system contours. Cover them as device-family variants inside the Android phone/tablet fleet. A sensible later fleet can include at least one Samsung and one Xiaomi-class device without duplicating the OS-level CI model.

## Workflow

The workflow is `.github/workflows/mobile-device-live-e2e.yml`.

- required jobs are enabled by `LIVE_REQUIRED_MOBILE_E2E_ENABLED=1` or manual dispatch;
- optional jobs are enabled by `LIVE_OPTIONAL_DEVICE_E2E_ENABLED=1`, or by manual dispatch with `include_optional=true`;
- both matrices use `fail-fast: false`;
- no pull request can drive authenticated physical devices;
- one failed device does not cancel the remaining devices;
- no screenshots, video, chat exports or authenticated profile artifacts are uploaded;
- live jobs never perform automatic real-money checkout or refund.

## Real-device rule

A passing mobile live job must use a real connected device. Emulator/simulator coverage may be added as an additional hermetic lane, but it is not accepted as the canonical live proof.

Transport proof is fail-closed:

- Android, Fire OS and ChromeOS Android runtime: `adb`; canonical live evidence rejects `emulator-*` serials and devices reporting `ro.kernel.qemu=1`;
- iPhone/iPad: `xcrun xctrace list devices` on a macOS self-hosted runner; the configured UDID must appear before the `== Simulators ==` section;
- HarmonyOS: `hdc` plus a runner-local `physical_device` proof command appropriate for the Huawei hardware/DevEco environment.

The configured physical device UDID must be visible to the corresponding transport before a journey starts. Simulator/emulator-only evidence is deliberately rejected.

## Automation drivers

The runner-local target configuration selects one of two drivers.

### Appium driver

Use this for Android, Android tablets, iPhone, iPad, Fire OS and ChromeOS where Appium is the chosen native automation surface.

The runner must expose a healthy Appium endpoint and provide non-secret capabilities for Telegram, VK and MAX. The harness uses W3C WebDriver directly and does not require a Python Appium client package.

### Native command driver

Use `driver: "command"` for platforms where the preferred native stack is not Appium, notably HarmonyOS/DevEco Testing. The repository launches the configured local journey command and treats its exit code as the live evidence contract.

This avoids pretending HarmonyOS is merely another Android target.

## Windows Android phone bootstrap

For a physical Android phone attached to a Windows 10/11 runner, use the repository bootstrap instead of assembling ADB, Java, Node and Appium manually:

```powershell
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap_android_live_e2e.ps1
```

The bootstrap is deliberately user-local and does not require `winget`. It:

- reuses or installs official Google Android Platform Tools;
- proves that the configured target is a physical, authorized ADB device;
- installs a dedicated portable Node.js 22 runtime and Appium 3 runtime;
- installs Eclipse Temurin JDK tooling and the Android SDK platform matching the connected device;
- installs UiAutomator2 and chooses a pre-6 driver only for Android API levels below 26;
- requires pre-installed Telegram, VK and MAX and resolves their launcher activities;
- starts real Appium sessions for all three pre-installed apps with `appium:noReset=true`;
- writes `~/metrotherapy-mobile-e2e/targets/android-phone.json` outside the repository;
- stores no OTPs, passwords, recovery codes, session exports or payment credentials.

The generated target uses `scripts/android_live_device_probe.py` for physical-device checks covering notification permission, application switching, deep-link handling and state restoration. Keep the phone unlocked during the first bootstrap. Enable the phone network/VPN before running the live messenger journey.

## Runner-local configuration

Each device stores its configuration outside the repository:

`~/metrotherapy-mobile-e2e/targets/<target>.json`

or set `METRO_MOBILE_LIVE_CONFIG` explicitly.

Minimal Appium example:

```json
{
  "target": "android-phone",
  "driver": "appium",
  "platform_name": "Android",
  "device_udid": "LOCAL_DEVICE_UDID",
  "appium_url": "http://127.0.0.1:4723",
  "messengers": {
    "telegram": {
      "capabilities": {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:udid": "LOCAL_DEVICE_UDID",
        "appium:noReset": true
      },
      "composer": {
        "using": "xpath",
        "value": "//android.widget.EditText"
      }
    },
    "vk": {
      "capabilities": {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:udid": "LOCAL_DEVICE_UDID",
        "appium:noReset": true
      }
    },
    "max": {
      "capabilities": {
        "platformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:udid": "LOCAL_DEVICE_UDID",
        "appium:noReset": true
      }
    }
  },
  "device_checks": {
    "notifications": {
      "command": ["python", "local-probes/notifications.py"]
    },
    "app_switch": {
      "command": ["python", "local-probes/app_switch.py"]
    },
    "deep_link": {
      "command": ["python", "local-probes/deep_link.py"]
    },
    "state_restore": {
      "command": ["python", "local-probes/state_restore.py"]
    }
  }
}
```

Do not store OTPs, passwords, recovery codes, reusable session exports or payment credentials in this file.

For Appium, install and authorize Telegram, VK and MAX once on the device and leave each test account in the Metrotherapy chat before enabling recurring live automation. The harness uses `noReset` and preserves the application data.

## Core messenger journey

Each device runs the same semantic journey in all three messengers:

- `/start` / main menu;
- settings;
- share/referral;
- progress;
- weather;
- tariffs without payment;
- gift entry without payment;
- full-route entry;
- return to main menu between actions.

Manual dispatch with `exercise_audio=true` additionally runs the finite journey:

PRE score -> real audio -> `Прослушал` -> POST score.

## Phone-specific proof

Required phone configs must provide checks for:

- notifications;
- switching between applications;
- deep links;
- state restoration after leaving and returning to the messenger.

These hooks are device-specific because notification permission models and launcher behavior differ across Android vendors and iOS.

## Tablet-specific proof

Required tablet configs must provide checks for:

- portrait;
- landscape;
- resize/window behavior;
- software keyboard;
- physical keyboard;
- background/return;
- split-screen.

ChromeOS adds touchscreen proof as well.

Orientation and background/return can use Appium built-ins. Device-specific resize, split-screen and keyboard evidence should use runner-local commands appropriate for the OS and hardware.

## Privacy and safety

- use dedicated non-personal test accounts;
- keep authenticated sessions only on the dedicated runner/device;
- do not upload screenshots, video, page dumps or chat exports;
- never place OTP/password/recovery secrets in GitHub;
- do not perform automatic real-money checkout or refund;
- fail closed when device, authorization, UI contract, Appium or native automation is unavailable.

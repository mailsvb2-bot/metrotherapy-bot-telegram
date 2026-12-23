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

- required jobs run for material pushes to `main`, and cannot be disabled by an opt-out variable;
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

## Windows CMD manual Android phone diagnostic

The separate `.github/workflows/android-phone-manual-diagnostic.yml` is a
**manual-only** diagnostic for a physical Android phone attached to a Windows
x64 computer. It runs on `workflow_dispatch` from `main`, uses
`shell: cmd`, and executes the **same** canonical
`mobile_live_preflight.py`, `mobile_live_journey.py` and
`mobile_live_summary.py` scripts. No PowerShell or alternate journey engine.

It requests the complete PRE -> real audio attachment -> done -> POST journey
for Telegram, VK and MAX. Its runner uses the distinct label
`metrotherapy-android-phone-manual`; **do not add**
`metrotherapy-android-phone-live` to the manual runner. The mandatory
`mobile-device-live-e2e.yml` push/scheduled gate is unchanged. A manual
diagnostic pass is NOT accepted as exact-SHA mandatory release evidence.

On the Windows host, `C:\\Android\\Sdk\\platform-tools\\adb.exe` must exist,
`python` must be on the runner account's PATH, Appium must already be
listening on `127.0.0.1:4723`, and the authorized physical phone must be
attached. Provision `METRO_MOBILE_LIVE_CONFIG` or the standard
`%USERPROFILE%\\metrotherapy-mobile-e2e\\targets\\android-phone.json`
outside the checkout. This configuration requires real Telegram/VK/MAX
authenticated accounts, nonempty Appium capabilities and audio attachment
locators, plus real device-check probes. A successful bare Appium session
does not meet this prerequisite.

**Security:** a self-hosted runner executes workflow-controlled code with
the permissions of its Windows account. A special label and manual trigger
do **not** sandbox it, prevent future workflow changes from targeting its
label, or protect other user files. Use a separate low-privilege OS account
on a dedicated or isolated machine with USB access and no personal secrets,
or do not register a runner on a personal workstation. Do not run it as a
privileged Windows service. Review workflow changes before each manual run.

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

For every Appium messenger, configure an `audio_attachment_locator` selecting
one complete audio message container, and three **relative** XPath locators
inside that exact container. Example schema (replace the illustrative selectors
with actual inspected controls of the relevant native client):

```json
{
  "audio_attachment_locator": {"using": "xpath", "value": "//ACTUAL_AUDIO_CONTAINER"},
  "audio_play_locator": {"using": "xpath", "value": ".//ACTUAL_PLAY_CONTROL"},
  "audio_pause_locator": {"using": "xpath", "value": ".//ACTUAL_PAUSE_CONTROL"},
  "audio_elapsed_locator": {"using": "xpath", "value": ".//ACTUAL_ELAPSED_CLOCK"},
  "audio_elapsed_attribute": "text"
}
```

The elapsed element must expose only an elapsed clock such as `0:03`; a total
duration, progress percentage or remaining countdown is not acceptable. The
session must see **one** newly delivered attachment, click its play control,
observe its pause control while its elapsed clock advances by at least three
seconds over multiple samples, then pause that same message before confirming
`Прослушал`. Old/ambiguous messages, a static clock, elapsed-time jumps, or
unconfirmed stop fail closed. No audio files, profile data or UI text are
exported. This verifies client playback progression, not speaker audibility;
physical listening and candidate process-SHA attestation remain distinct.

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

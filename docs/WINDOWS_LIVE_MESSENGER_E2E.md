# Windows live messenger candidate E2E

The release lane uses one available real Windows 10 x64 browser runner:
`metrotherapy-win10-candidate-live`. The physical Android phone may share
the same Actions runner using label `metrotherapy-android-phone-candidate-live`.
Windows 11 remains a separate manually dispatched real-client compatibility
lane with its previous label; it does not block the two required candidate
paths or represent tested Windows 11 support unless actually run.

See [the exact candidate release policy](MANDATORY_LIVE_E2E_RELEASE.md)
and [candidate acceptance](LIVE_CANDIDATE_ACCEPTANCE.md).

## What is automated

The required lane exercises the exact isolated candidate through each real messenger surface without consuming finite demo inventory:

- start/main menu;
- settings;
- share/referral surface;
- progress;
- weather;
- tariff catalogue without completing a payment;
- gift entry without creating a paid order;
- full-route entry.

The required candidate lane always runs the finite end-to-end audio journey in all three messengers. Telegram follows its real callback contract: choose demo route, enter a near-future local delivery time, wait for the isolated candidate scheduler, click the PRE score button, receive the real audio, click `Прослушал`, then click the POST score button. VK/MAX use their public text/button contracts for the same semantic journey.

The destructive and monetary matrix remains hermetic: Stars/YooKassa charge/refund, gift settlement, concurrency, retry/idempotency, account linking races, privacy erasure and failure injection are executed by `scripts/all_user_scenario_gate.py` and the full pytest suite. The live lanes never spend real money or perform automatic refunds.

## Set up the available Windows PC

Use a repository-dedicated runner registration in GitHub Settings > Actions >
Runners > New self-hosted runner > Windows x64. Follow the generated
download/configuration instructions on the PC. Add both exact labels
`metrotherapy-win10-candidate-live,metrotherapy-android-phone-candidate-live`
to one runner if the phone is connected to that PC. Do not add the old
live labels to that candidate runner. If the Windows build cannot run the
current Actions runner, update it or use a compatible Windows 10 host.
The required scripts use Windows PowerShell and CMD, Node, Python,
Google Chrome, ADB and Appium; the runner OS still must be Windows 10 x64.

Use the same interactive runner account for separate stage profiles,
Appium, and `C:\metrotherapy-candidate-e2e\live-targets.json` and
`android-phone.json`. If starting a new runner use its interactive
`run.cmd` from the account that prepared the profiles. Do not store or
send registration tokens in chat or git. Prepare the isolated candidate
and its exact SHA proof configuration first. For older Windows without winget,
use GitHub's manual runner installation and the already installed SDK/Node;
no requirement to reinstall unrelated tools.

The legacy bootstrap script remains for optional non-candidate Windows
compatibility only. It must not be used to bind old labels to the candidate.

## One-time candidate user authentication

Log into the PC as the dedicated candidate runner account. From the exact staged repository checkout, with test chats ready, run:

```powershell
$env:METRO_LIVE_BROWSER_CHANNEL = 'chrome'
$env:METRO_LIVE_HOME = 'C:\metrotherapy-candidate-e2e'
$env:METRO_LIVE_PROFILE_ROOT = 'C:\metrotherapy-candidate-e2e\profiles'
$env:METRO_LIVE_TARGETS = 'C:\metrotherapy-candidate-e2e\live-targets.json'
$env:METRO_LIVE_EXPECTED_SHA = (git rev-parse HEAD).Trim()
$env:METRO_LIVE_EXERCISE_AUDIO = '1'
npm install --prefix tools/live-e2e --ignore-scripts --no-audit --no-fund
npm --prefix tools/live-e2e run seed
```

The candidate must have its own persistent Telegram/VK/MAX profiles and local candidate target JSON. Extended Windows 11 compatibility uses separate legacy profiles.

The seed process opens the real clients one at a time. Sign into dedicated test accounts inside the messenger UI, navigate to the designated test bot/chat (not an unrelated production bot), and press Enter in the terminal only after the chat composer is visible. Never paste OTPs, passwords or recovery codes into the terminal or GitHub.

The persistent sessions and resolved chat URLs remain local to each machine and are never committed or uploaded as artifacts.

Configure each test chat's `audio_selector` as one complete audio-message
container. Provide `audio_play_selector`, `audio_pause_selector` and
`audio_elapsed_selector` as CSS selectors relative to that container, and
`audio_elapsed_attribute` (`textContent`, `aria-label`, `aria-valuetext`,
`title` or `value`). For example, an elapsed element should expose `0:03`, not
an entire duration or countdown. If the real player initially displays the total duration, set `audio_clock_mode` to `duration_then_elapsed` (VK/MAX single elapsed clock) or `duration_then_elapsed_total` (Telegram's elapsed / total during playback). The initial total is never credited as elapsed. A client with one toggle rather than distinct play/pause elements requires `audio_playback_mode=toggle_clock`, both selectors naming the same scoped control, `audio_clock_mode=duration_then_elapsed`; the proof requires advancing elapsed time, stable stopped time over three seconds, advancing time after resume and a second verified stop. For a MAX chat that redirects to the list, configure the verified exact `chat_title`; the actual chat URL must match before sending the nonce. A seed with unset selectors is not accepted;
re-seeding the same URL preserves previously verified selectors only.

A live run must find a newly delivered attachment by element identity, click
play within it, observe the same attachment's pause control and advancing
elapsed clock for at least three seconds over multiple samples, and pause it
before the after-listening rating. It must not pass based on an attachment
alone. This is UI playback progression, not proof of audible speaker output. The required candidate challenges check the running server SHA independently. The offline
Node playback tests run before the real Playwright tests and never open a
messenger account.

## Enable candidate acceptance

The workflow is `.github/workflows/live-messenger-e2e.yml`. It runs on
every material main push and always requires exact candidate boot SHA
challenges surrounding the full safe journey. There is no variable
to skip the required lane. If the original run failed because the
stage or runner was not ready, rerun that exact main push job when ready.
Manual dispatch is useful for diagnostics but is not a replacement for the
original required push result. Other platforms have their own manual
compatibility workflow and do not block candidate release.

## Privacy and safety

- no screenshots;
- no video;
- no Playwright trace;
- no chat text written to artifacts;
- no OTP/password in repository secrets;
- browser authentication is held in each dedicated local profile only;
- no automatic real-money checkout;
- no automatic provider refund.

If authentication expires or a provider changes its UI, the affected OS job fails closed with a sanitized `AUTH_REQUIRED_OR_UI_CHANGED` / `LIVE_REPLY_TIMEOUT` error while the other matrix job continues independently.

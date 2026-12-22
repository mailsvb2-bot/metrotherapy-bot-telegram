# Windows 10 + Windows 11 live messenger E2E

This contour complements the hermetic all-user-scenario gate. It runs the same real authenticated Telegram/VK/MAX user journeys on two independent persistent self-hosted machines:

- Windows 10 x64 — runner label `metrotherapy-win10-live`;
- Windows 11 x64 — runner label `metrotherapy-win11-live`.

The GitHub Actions workflow uses a two-entry matrix with `fail-fast: false` and `max-parallel: 2`. Each OS is therefore a separate live job: one lane can fail without cancelling the other.

## What is automated

Each OS lane exercises the production bot through each real messenger surface without consuming finite demo inventory:

- start/main menu;
- settings;
- share/referral surface;
- progress;
- weather;
- tariff catalogue without completing a payment;
- gift entry without creating a paid order;
- full-route entry.

A manual dispatch with `exercise_audio=true` additionally runs the finite end-to-end audio journey in all three messengers. Telegram follows its real callback contract: choose demo route, enter a near-future local delivery time, wait for the production scheduler, click the PRE score button, receive the real audio, click `Прослушал`, then click the POST score button. VK/MAX use their public text/button contracts for the same semantic journey.

The destructive and monetary matrix remains hermetic: Stars/YooKassa charge/refund, gift settlement, concurrency, retry/idempotency, account linking races, privacy erasure and failure injection are executed by `scripts/all_user_scenario_gate.py` and the full pytest suite. The live lanes never spend real money or perform automatic refunds.

## Machines

Provision two dedicated x64 Windows machines or VMs. Keep both runners dedicated to this repository because their browser profiles contain authenticated test sessions.

### Windows 10 x64 runner

Run as Administrator:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap_windows_live_e2e.ps1 -WindowsVersion 10
```

To register the runner, create a repository self-hosted runner token in GitHub Settings > Actions > Runners and run:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap_windows_live_e2e.ps1 `
  -WindowsVersion 10 `
  -RunnerToken "<one-hour-token>" `
  -RunnerAccount ".\metro-e2e" `
  -RunnerPassword "<local-account-password>"
```

The default runner name is `metrotherapy-win10-live`; its OS-specific label is also `metrotherapy-win10-live`.

### Windows 11 x64 runner

Run as Administrator:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap_windows_live_e2e.ps1 -WindowsVersion 11
```

Register it with its own short-lived repository runner token:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap_windows_live_e2e.ps1 `
  -WindowsVersion 11 `
  -RunnerToken "<one-hour-token>" `
  -RunnerAccount ".\metro-e2e" `
  -RunnerPassword "<local-account-password>"
```

The default runner name is `metrotherapy-win11-live`; its OS-specific label is also `metrotherapy-win11-live`.

On both machines the bootstrap installs Git, Python 3.12, Node LTS and Telegram Desktop, checks Microsoft Edge, creates official web-app shortcuts for Telegram, VK and MAX, and prepares `C:\metrotherapy-e2e`.

## One-time user authentication on each OS

Log into each machine once as the same dedicated account used by that machine's runner service. From a repository checkout run:

```powershell
npm install --prefix tools/live-e2e --ignore-scripts --no-audit --no-fund
npm --prefix tools/live-e2e run seed
```

Seed Windows 10 and Windows 11 independently. Each machine must have its own persistent Telegram/VK/MAX profiles and its own `C:\metrotherapy-e2e\live-targets.json`.

The seed process opens the real clients one at a time. Sign into dedicated test accounts inside the messenger UI, navigate to Metrotherapy, and press Enter in the terminal only after the chat composer is visible. Never paste OTPs, passwords or recovery codes into the terminal or GitHub.

The persistent sessions and resolved chat URLs remain local to each machine and are never committed or uploaded as artifacts.

Configure each test chat's `audio_selector` as one complete audio-message
container. Provide `audio_play_selector`, `audio_pause_selector` and
`audio_elapsed_selector` as CSS selectors relative to that container, and
`audio_elapsed_attribute` (`textContent`, `aria-label`, `aria-valuetext`,
`title` or `value`). For example, an elapsed element should expose `0:03`, not
an entire duration or countdown. A seed with unset selectors is not accepted;
re-seeding the same URL preserves previously verified selectors only.

A live run must find a newly delivered attachment by element identity, click
play within it, observe the same attachment's pause control and advancing
elapsed clock for at least three seconds over multiple samples, and pause it
before the after-listening rating. It must not pass based on an attachment
alone. This is UI playback progression, not proof of audible speaker output or
of the candidate's running server SHA; check those separately. The offline
Node playback tests run before the real Playwright tests and never open a
messenger account.

Production identities currently used by the live harness:

- Telegram: `@metrotherapybot`;
- VK group: `238191212`;
- MAX bot provider username: `id525819954686_bot`.

## Enable automation

The workflow is `.github/workflows/live-messenger-e2e.yml`.

Manual dispatch attempts both OS matrix entries. Scheduled and push runs execute only when repository variable `LIVE_MESSENGER_E2E_ENABLED` equals `1`.

Before enabling recurring automation, both runners must be online and both sets of authenticated profiles must be seeded. Because `fail-fast` is disabled, a Windows 10 failure does not cancel Windows 11 and a Windows 11 failure does not cancel Windows 10.

Set the `exercise_audio` input only for an intentional finite audio proof. Scheduled and push runs use the non-destructive public journey so recurring CI does not repeatedly consume demo state.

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

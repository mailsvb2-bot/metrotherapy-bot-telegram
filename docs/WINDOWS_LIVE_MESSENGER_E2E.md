# Windows 11 live messenger E2E

This lane complements the hermetic all-user-scenario gate. It uses real authenticated user sessions in the official Telegram/VK/MAX client surfaces on a persistent Windows 11 x64 self-hosted GitHub runner.

## What is automated

The recurring live lane exercises the production bot through each real messenger surface without consuming finite demo inventory:

- start/main menu;
- settings;
- share/referral surface;
- progress;
- weather;
- tariff catalogue without completing a payment;
- gift entry without creating a paid order;
- full-route entry.

A manual dispatch with `exercise_audio=true` additionally runs the finite end-to-end audio journey in all three messengers. Telegram follows its real callback contract: choose demo route, enter a near-future local delivery time, wait for the production scheduler, click the PRE score button, receive the real audio, click `Прослушал`, then click the POST score button. VK/MAX use their public text/button contracts for the same semantic journey.

The destructive and monetary matrix remains hermetic: Stars/YooKassa charge/refund, gift settlement, concurrency, retry/idempotency, account linking races, privacy erasure and failure injection are executed by `scripts/all_user_scenario_gate.py` and the full pytest suite on clean Windows runners. The live lane never spends real money or performs automatic refunds.

## Machine

Use a dedicated Windows 11 x64 VM or physical machine. GitHub supports Windows 11 x64 as a self-hosted runner OS. Keep the runner dedicated to this repository because browser profiles contain authenticated test sessions.

Run as Administrator:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap_windows_live_e2e.ps1
```

This installs Git, Python 3.12, Node LTS and Telegram Desktop, creates official web-app shortcuts for Telegram, VK and MAX, and prepares `C:\metrotherapy-e2e`.

To register the runner, create a repository self-hosted runner token in GitHub Settings > Actions > Runners. The token is short-lived. Re-run the bootstrap script with the token plus the dedicated Windows service account:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap_windows_live_e2e.ps1 `
  -RunnerToken "<one-hour-token>" `
  -RunnerAccount ".\metro-e2e" `
  -RunnerPassword "<local-account-password>"
```

The runner gets the custom label `metrotherapy-live-e2e`.

## One-time user authentication

Log into Windows once as the same dedicated account used by the runner service. From a repository checkout:

```powershell
npm install --prefix tools/live-e2e --ignore-scripts --no-audit --no-fund
npm --prefix tools/live-e2e run seed
```

The seed process opens the real clients one at a time. Sign into dedicated test accounts inside the messenger UI, navigate to Metrotherapy, and press Enter in the terminal only after the chat composer is visible. Never paste OTPs, passwords or recovery codes into the terminal or GitHub.

The persistent sessions and resolved chat URLs are stored only under `C:\metrotherapy-e2e`; they are never committed or uploaded as artifacts.

Production identities currently proved by provider audit evidence:

- Telegram: `@metrotherapybot`;
- VK group: `238191212`;
- MAX bot provider username: `id525819954686_bot`.

## Enable automation

The workflow is `.github/workflows/live-messenger-e2e.yml`.

Manual dispatch always attempts the live lane. Set the `exercise_audio` input only for an intentional finite audio proof. Scheduled and push runs execute only when repository variable `LIVE_MESSENGER_E2E_ENABLED` equals `1`; they run the non-destructive public journey only. This prevents a missing/offline self-hosted runner from blocking normal development before the machine is provisioned and prevents nightly CI from repeatedly consuming demo state.

## Privacy and safety

- no screenshots;
- no video;
- no Playwright trace;
- no chat text written to artifacts;
- no OTP/password in repository secrets;
- browser authentication is held in the dedicated local profile only;
- no automatic real-money checkout;
- no automatic provider refund.

If authentication expires or a provider changes its UI, the workflow fails closed with a sanitized `AUTH_REQUIRED_OR_UI_CHANGED` / `LIVE_REPLY_TIMEOUT` error.

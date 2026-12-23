# Mandatory authenticated Telegram / VK / MAX live E2E release gate

The existing Windows-browser and physical mobile-device live workflows are
mandatory on every push to `main`. They exercise a finite, non-paid journey:
menu -> free practice -> score BEFORE -> **new audio attachment in the client**
-> "Прослушал" -> score AFTER. A textual "audio sent" message is not sufficient.

## Deployment behavior

`scripts/immutable_deploy.sh` refuses to switch to a **new SHA** unless
`scripts/e2e_release_gate.py --sha <40-character commit>` has verified:

- successful non-skipped authenticated Windows 10 **and** 11 jobs, each testing
  Telegram, VK and MAX;
- successful non-skipped *physical* Android phone, Android tablet, iPhone and
  iPad jobs, each testing Telegram, VK and MAX;
- a `main` push run from this repository and the canonical workflow file
  for that exact SHA (not an older successful run);
- each required job is successful and is bound to the same run and SHA,
  with the required device labels and an actual assigned runner. A green
  workflow or a matching job name alone is not proof.

`queued`, `skipped`, missing profiles, missing devices, missing permission,
invalid evidence, API failures and timeouts **block new deployments**.
Previously running production remains unchanged. A failed live gate is not
permission to disable the gate or to mark the release healthy.

## One-time operator setup (not yet automatically provisioned)

1. Provision persistent Windows 10 and 11 x64 self-hosted GitHub runners with
   the existing `metrotherapy-win10-live` / `metrotherapy-win11-live`
   labels. Run `scripts/bootstrap_windows_live_e2e.ps1` for the corresponding
   Windows version, then `npm --prefix tools/live-e2e run seed` interactively.
   Use **dedicated test accounts** in all three messengers. Configure each
   `C:\\metrotherapy-e2e\\live-targets.json` entry with an
   `audio_selector` matching the actual incoming audio bubble; the seed
   provides a starting selector which must be validated for each UI.
2. Provision the four labeled physical-device GitHub runners already defined
   in `.github/workflows/mobile-device-live-e2e.yml`. Each device requires
   a persistent authenticated Telegram/VK/MAX session, Appium, real ADB or
   xctrace proof, and per-messenger `audio_attachment_locator` using the
   existing locator shape `{"using":"xpath","value":"..."}`. Required mobile
   jobs may **not** substitute command-only proof.
3. For a **private** repository, supply a fine-grained GitHub credential
   with only **Metadata:read** and **Actions:read** for this repository as
   `METRO_GITHUB_READ_TOKEN` in the protected production environment file
   `/etc/metrotherapy/metrotherapy.env`. Do not commit it, echo it, or add
   repository write scope. The server uses this credential only to read run
   and job conclusions from GitHub.
4. Verify the job runs in GitHub Actions on the exact proposed `main` SHA.
   Once the required live evidence is green, the ordinary immutable deployment
   can pass this additional pre-switch gate.

## Retry the same tested release

If the original webhook was received before the required checks finished,
the successful completion of a trusted same-repository push-to-main
workflow wakes **Production deploy recovery**. It resolves the exact
material main SHA (including same-tree deploy audit tails) and waits for
the two Windows and four physical-device jobs, CI, Pre-deploy Release
Gate, Critical Static Surface and User Scenario Matrix to be green on
that SHA. A pending, stale, audit-only or duplicate completion is a
neutral deferral, never permission to deploy. Only the exact accepted
SHA is signed and queued. A prior successful recovery queue request
for that SHA suppresses duplicate automatic requests.

If a previously queued deployment fails, operators can still explicitly
dispatch **Production deploy recovery** from main with
`expected_release_sha` equal to the exact accepted material SHA.
The server independently checks the evidence again before its ordinary
immutable switch. This does not create another main commit or require new
device runs just to retry the same source. A changed main release, invalid
SHA, or missing/failed live evidence blocks the retry. A queued webhook is
not proof of a successful deployment; confirm the running process SHA and
live messenger behavior afterwards.

## Recover an obsolete audit queue lease

A workflow can remain pending without any jobs when an older run holds the
shared concurrency lease. `Production deploy recovery` now contains an
independent queue-maintenance job on the existing Linux CI runner. It uses
GitHub's concurrency-group API to identify only workflows ahead of the exact
material main push. It may request cancellation only for a prior canonical
same-tree audit commit on main, with no attributed runner or started steps;
all identities and runner state are rechecked immediately before the request.
A current material release, a real older material commit, a fork, an active
client job or incomplete API data is never selected. GitHub cancellation is
asynchronous; the next check must confirm the new run actually obtained the
lease. A new runner assignment can race with a cancellation request, so do not
use this tool to interrupt known running client tests.

For an operator's read-only diagnosis (in an exact main checkout):

```sh
python3 -m scripts.recover_live_release_queue --main-tip "$(git rev-parse HEAD)"
```

Only the CI maintenance job has the short-lived `actions: write` token. No
write credential is added to the production host. No statuses are synthesized,
no required runner labels are changed, and the canonical release gate still
requires all six real jobs. An empty queue or successful cancellation does not
establish device availability or release readiness.

## Important limitations

These existing live workflows use the configured **live chat URLs**. A green
workflow proves real client behavior against whichever bot version those
URLs actually reach. Matching the workflow source SHA does **not by itself**
prove that the already-deployed bot ran that SHA. To validate *candidate*
code before publication, a staging deployment pinned to that candidate
SHA (or a version-bound staged rollout with rollback) is still required.
Do not describe the above as a candidate-build E2E proof until deployment
identity is attested independently. See [specific candidate acceptance on available equipment](LIVE_CANDIDATE_ACCEPTANCE.md) for a separate, opt-in stage mode that checks the actual bot reply before and after each journey without weakening this gate.

No payment or refund transactions are automated. Browser screenshots,
videos and traces are disabled to protect test-account privacy.

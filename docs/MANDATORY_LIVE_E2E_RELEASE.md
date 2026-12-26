# Available-equipment candidate release policy (owner-approved 2026-12-23)

The release gate now requires the equipment actually available to the owner:
a persistent Windows 10 x64 browser runner and a real Android phone attached
to a Windows runner. This is a deliberate release-policy change, not a way
to call untested device classes green.

## Exact candidate evidence

Every material push to main requires these two independent authenticated jobs:
- Windows 10: `metrotherapy-win10-candidate-live`
- Android phone: `metrotherapy-android-phone-candidate-live`

Both must exercise real Telegram, VK and MAX clients against the **exact
isolated candidate**, not the previous running production. The workflow
sets METRO_LIVE_EXPECTED_SHA from its own source SHA and requires full audio
mode. The harness challenges the actual bot with a fresh nonce and checks its
own immutable boot SHA before and after each messenger journey:
menu -> free practice -> score BEFORE -> new native audio attachment and
playback progress -> "Прослушал" -> score AFTER. Telegram exercises the real
scheduled delivery path; no monetary or advertising operations occur.
An old production chat, command-only device, emulator, empty test output,
wrong SHA or skipped/failed required step does not authorize promotion.

The four mandatory software workflows (CI including PostgreSQL, Pre-deploy
Release Gate, Critical Static Surface, User Scenario Matrix) must pass on the
same material main SHA; every named required software job must succeed.
Both real jobs need their specific new runner labels and actual assigned
runner identities, exact main push run and successful required steps. The
server verifies the same evidence for ordinary, automatic and manual deploy
recovery. There is no flag or operator status-setting bypass.

Windows 11, Android tablet, iPhone, iPad and the existing HarmonyOS/Fire
OS/ChromeOS contours remain in the separate **Extended Device Compatibility**
manual workflow. They are **not verified by the release gate**. Run each when
the corresponding real hardware becomes available. Do not claim compatibility
for absent devices; an extended check against the live service is not proof
of the candidate's boot SHA.

## Set up the available equipment

The same persistent Windows 10 x64 machine may host both labels on one
repository-dedicated GitHub Actions runner, with the Android phone connected
via ADB and working Appium. One runner executes jobs serially; no second PC
or purchased device is required. The runner account must be the same account
that owns the protected stage browser profiles and can reach Appium.
Use the [candidate acceptance procedure](LIVE_CANDIDATE_ACCEPTANCE.md).
For the existing setup, use the separate directory
`C:\metrotherapy-candidate-e2e`; never reuse production browser profiles.
See [Windows setup](WINDOWS_LIVE_MESSENGER_E2E.md) and
[Android setup](MOBILE_LIVE_DEVICE_E2E.md).

In GitHub Settings > Actions > Runners, register a dedicated runner with both
new candidate labels. Do not add old `metrotherapy-win10-live` or
`metrotherapy-android-phone-live` labels to that runner: prior queued jobs
belong to the old policy and must not consume the stage. A runner registration
token is short-lived; enter it on that PC, never in the repository or chat.
Check the installed runner supports the actual Windows version before using
it. ADB/Appium success alone is not GitHub runner registration.

The exact main push jobs wait until the runner is online and the stage is
ready. If a target is missing, let that exact job fail and rerun the original
main-push job after correcting setup; a manual dispatch from an audit-tail
commit cannot substitute for exact main push evidence. The two new concurrency
groups are separate from obsolete old-policy queues. Nightly unconditional jobs
are removed from these candidate-only workflows: an inactive isolated
candidate must not be interpreted as a failed live production user.

For a private repository retain only Metadata:read and Actions:read in
`METRO_GITHUB_READ_TOKEN` in the protected production env. Do not commit or
print the token.

## Promotion and recovery

The existing immutable deployment owner builds and validates the exact
candidate, checks the previous release against the expanded schema, switches
atomically, then checks the real systemd MainPID's immutable release directory
and manifest SHA, local readiness, public health, and the mandatory production
gate (including restoration proof). It rechecks running SHA before recording
success. A failed gate leaves current production unchanged; post-switch
failure uses the existing atomic rollback and verifies the previous real SHA
and readiness. A queue receipt, symlink or HTTP 200 alone is not proof.

A trusted same-repository push-to-main workflow completion wakes
**Production deploy recovery**, checking the exact material main SHA (excluding
same-tree audit tails), both real candidate paths and the four software gates.
Pending, stale, audit-only or duplicate completions defer without queueing.
Successful enqueue suppresses duplicate automatic requests. If that worker
fails, an explicit recovery dispatch on main with the exact accepted
`expected_release_sha` may retry through the same gate. A changed main,
missing or failed evidence blocks recovery.

The queue-maintenance job removes never-started same-tree audit leases and
strictly superseded material main-push leases in the current groups. The latter
must be ancestors of the exact current material candidate, on their first
attempt, with no assigned runner, completed job, or executed step. The current
material run must already be waiting and the ordered concurrency API must prove
the obsolete run is ahead of it. Main, run identity, queue position and job
state are rechecked before each cancellation. Manual dispatch, active tests,
reruns, forks, and the current candidate are protected. A trusted successful
software workflow completion retries maintenance after push-time races; a
protected blocker is reported by exact run ID, not treated as passing evidence.
No cancellation supplies release proof or replaces either mandatory live job.

No real payment, charge/refund, AI request or advertising spend is part of
candidate testing. Browser screenshots, recordings and traces remain disabled.

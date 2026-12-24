# Acceptance of a specific candidate on available real equipment

The owner-approved 2026-12-23 release policy requires exact-candidate Windows
10 and physical Android phone evidence from the original authenticated main
push jobs plus all software gates. A manual local run is valuable rehearsal,
not a GitHub acceptance receipt. Windows 11 / Android tablet / iPhone / iPad
remain separately unverified unless independently tested. A test of an
isolated candidate does not itself constitute production deployment. See
[the current release policy](MANDATORY_LIVE_E2E_RELEASE.md).

## 1. Prepare an isolated candidate, not an update to the current bot

Use the existing immutable release builder for one material Git SHA. Keep the candidate artifact, writable data, logs, PostgreSQL database **and dedicated role** under isolated ownership, outside `/var/lib/metrotherapy/runtime/current` and the live data tree. The role must have no grants on the production database. Use a fresh database populated by migrations, not a copy of customer records. Run under a separate unprivileged OS service user, not `root` or the production bot user.

Do not start a second poller with the live Telegram bot token, move a production VK/MAX webhook, or use live payment, AI or advertising credentials. A stage may share the same machine and read-only versioned audio source, but needs distinct test Telegram and MAX bots and a distinct VK group; verify their provider identities and that they are not exposed to customers. The supplied empty VK test community may be used if it is not also bound to the live process. Do not copy production secrets into a stage file. `APP_ENV=stage`, `PAYMENT_HTTP_ENABLED=0`, `TELEGRAM_STARS_ENABLED=0`, `AI_ENABLED=0`, `PREWARM_ENABLED=0`, dedicated localhost ingress/health ports and a distinct HTTPS test hostname are required. No payment or purchase is part of this test.

Use a private `0600` candidate environment file with explicit `METRO_WRITABLE_ROOT`, `METRO_DATA_DIR`, `METRO_LOGS_DIR`, `METRO_RUNTIME_ROOT`, `MPLCONFIGDIR`, `LOG_PATH`, `METRO_DB_PATH` inside the isolated candidate root. Keep the stage file outside the source tree. No `.env` file belongs in the immutable release. Configure the normal production-equivalent transport shapes (Telegram polling, VK and MAX callback HTTP), with their separate test credentials. Enable:

```dotenv
METRO_CANDIDATE_PROOF_ENABLED=1
METRO_CANDIDATE_PROOF_ACTORS='{"telegram":["111"],"vk":["222"],"max":["333"]}'
```

These IDs are placeholders for explicitly designated test-account **provider** IDs, not internal linked account IDs. Do not post secrets or IDs into logs. The candidate must never reuse production credentials even when a test token was rotated on the same provider bot.

Read-only preflight on the server, from the exact candidate checkout, using its pinned Python environment:

```sh
PID=$(systemctl show metrotherapy.service -p MainPID --value)
python -m scripts.check_candidate_isolation --production-pid "$PID" \
  --candidate-env /etc/metrotherapy-candidate/stage.env \
  --candidate-root /var/lib/metrotherapy-candidate
```

It validates the actual production process environment against the proposed isolated configuration without executing the env file, contacting providers or printing values. Missing production identity fields fail closed. This is **configuration evidence only**; independently check OS/DB permissions, fresh database, correct provider bot identities, DNS/HTTPS, and the candidate service. Do not use the production `immutable_deploy.sh` to start stage (it switches the production service). Provision the candidate's isolated service only after the above conditions are satisfied. Run the existing protected `/readyz` diagnostics against the candidate and check the returned `release_sha` equals the artifact SHA. A response from a separate URL alone is insufficient to identify the chat backend.

## 2. Run actual client journeys against that candidate

Checkout exactly the staged SHA on the test PC and ensure `git rev-parse HEAD` matches. Use separate persistent client profiles and explicit test-chat URLs. The Windows target JSON and the physical mobile target JSON must include these top-level fields, in addition to the existing messenger/profile, device and scoped playback selectors:

```json
{"environment":"isolated-candidate","release_sha":"<40-lowercase-hex-candidate-sha>"}
```

PowerShell, after bootstrapping existing client profiles and identifying the scoped selectors described in [Windows live E2E](WINDOWS_LIVE_MESSENGER_E2E.md) and [mobile live E2E](MOBILE_LIVE_DEVICE_E2E.md):

```powershell
$env:METRO_LIVE_BROWSER_CHANNEL = 'chrome'
$env:METRO_LIVE_EXPECTED_SHA = (git rev-parse HEAD).Trim()
$env:METRO_LIVE_TARGETS = 'C:\metrotherapy-candidate-e2e\live-targets.json'
$env:METRO_LIVE_PROFILE_ROOT = 'C:\metrotherapy-candidate-e2e\profiles'
$env:METRO_LIVE_EXERCISE_AUDIO = '1'
npm install --prefix tools/live-e2e --ignore-scripts --no-audit --no-fund
npm --prefix tools/live-e2e test
```

For the Android phone connected to that PC with working ADB and Appium, use a stage-specific mobile target file (all existing real-device checks still apply):

```powershell
$env:METRO_LIVE_EXPECTED_SHA = (git rev-parse HEAD).Trim()
$env:METRO_MOBILE_LIVE_CONFIG = 'C:\metrotherapy-candidate-e2e\android-phone.json'
$env:METRO_MOBILE_EXERCISE_AUDIO = '1'
python scripts/mobile_live_preflight.py --target android-phone
python scripts/mobile_live_journey.py --target android-phone
```

Each messenger receives a fresh, random `/start release_probe_<nonce>` before and after the normal journey. Only the opted-in, allowlisted stage actor gets a response containing that nonce and the server's own immutable boot SHA. This exercises the actual messenger ingress and outgoing reply path, not just HTTP health. It rejects a stale message, a wrong/missing SHA, a test chat hitting production, partial audio mode, or a custom command driver masquerading as an Appium client. The ordinary `/start`, public navigation, PRE, new audio attachment, observed playback progress, confirmation and POST journey remains the same. A stage proof does not claim audible speaker output (the operator may listen separately) or cover payments.

Record the actual material SHA, device OS/form factor, test time, all three chat proofs before/after, full journey results, and protected ready/health identity. Keep missing devices explicit. Do not turn a partial manual run into a synthetic green GitHub check. Only the existing acceptance policy can authorize production promotion.

## 3. Explicit same-bot maintenance trial (when separate test bots do not exist)

Independent stage above remains the default. Reuse of the existing provider
identities is a distinct, explicitly authorized **temporary** test, never a
release or a bypass of the two exact candidate device checks. First obtain the
owner's approval for the maintenance window and restore. Check for other
active accounts. Do not copy production data or commercial credentials.

Use `python -m scripts.prepare_exclusive_candidate` from the exact immutable
candidate with a private isolated PostgreSQL URL file and private VK
confirmation value file, the running production PID, candidate root, and a
new private output environment file. Its read-only production check identifies
exactly one verified linked administrator across Telegram, VK and MAX and
refuses another active account during the last 24 hours. The existing
`check_candidate_isolation` script accepts identical channel identities only
with explicit `--exclusive-reuse`, separate database/login and state, matching
callback URL and port, distinct diagnostics port, and commercial actions
disabled. Ordinary isolation validation rejects reuse.

Use an unprivileged stage service, separate PostgreSQL cluster/role/data,
and schedule an independent root-owned rollback before stopping the
production unit. Verify the stopped service's exact PID no longer exists,
and enforce systemd service conflicts. Only then create a root-owned,
non-writable-by-stage lease under the candidate guard directory:
`{"mode":"exclusive-candidate","sha":"<exact material SHA>","issued_at":<epoch seconds>,"expires_at":<epoch seconds>,"retired_pid":<original PID>}`.
The lease expires within 30 minutes. Stage startup and provider ingress
require it; no current release symlink is changed. The stage listener reuses
the existing callback port only during the approved pause and refuses
payment webhooks with retry status. Growth landing and privacy-export routes,
scheduler and commercial actions are off.

The Telegram API owner checks an entire getUpdates batch before returning it
to the polling dispatcher. If any update is not from the one designated
private actor, that batch is refused without advancing the polling offset.
VK and MAX undesignated callbacks receive retry status before acknowledgement
or durable intake. All outgoing user-targeted messenger calls are restricted
to that actor. Stop stage promptly if a foreign update is queued or the lease
expires. Restore production and verify its original SHA and health. Do not
drop pending updates, alter production callback registration permanently, or
assert the live device matrix passed on the strength of a partial trial.


### VK callback readiness before the user opens a chat

Run the existing `scripts/vk_provider_audit.py` with the candidate's private
environment. This is a read-only provider check, not a notification or a
configuration change. The audit inspects callback registration even when the
local confirmation code is stale. If the expected URL is missing but the
provider has one HTTPS server on `/webhooks/vk` using the matching secret,
it reports that server's numeric ID, status, event flags and code/secret
match as safe fields. A duplicate/ambiguous registration is an error, not
a server chosen arbitrarily. No provider-supplied URLs or secrets are
printed in the public deployment result.

A callback server marked `failed` cannot be accepted just because local
HTTP confirmation succeeds. An operator must verify the server's URL and
confirmation in the provider cabinet; then send a new actual message and
observe the candidate reply. Never interpret a synthetic confirmation POST
as proof that VK accepted its registration or delivered a `message_new`.
Only change the provider's registration under separate operator approval,
and never during restoration of the previous release.

Automated rollback must keep the original service's own deploy lock until
its immutable running-process SHA and HTTP probe are both verified. In an
`ERR`-trapped shell, use `systemctl show -p ActiveState --value` to inspect
an expected inactive service; `systemctl is-active` returns nonzero for
inactive and can unintentionally run a rollback trap inside a command
substitution. Independent maximum runtime and timer remain mandatory.

### Scheduled Telegram demo and response latency

The exclusive same-bot trial intentionally does **not** run the background
scheduler. It must not promise a scheduled message or count Telegram demo
delivery as passed in that mode. In ordinary execution the configured local
time schedules the PRE-score prompt; a user-selected score then triggers native
demo audio, followed by listening confirmation and POST score. Exercise the
durable queue, due-time boundary, native provider send and idempotent retry in
an isolated environment with the scheduler enabled. Do not enable the full
scheduler in an exclusive maintenance lease to force that proof.

During acceptance distinguish the complete action duration from media
preparation, cache wait, provider upload URL, bytes, attachment save, send and
chart render timings. The shared media cache serializes uploads of the same
asset within one event loop, including prewarm racing with a real request.
Unrelated assets and independent providers remain concurrent. Conversion
serializes per target within the process and keeps unique atomic temporary
outputs. These mechanisms do not guarantee provider latency or replace
real-client timing. Log only operation labels and elapsed time, not chat IDs,
URLs, filenames, tokens or user payload.

### Проверка доставки по выбранному времени в ограниченном same-bot trial

Прежние временные сессии по умолчанию не запускают планировщик. Если владелец отдельно согласовал живую проверку доставки на тех же ботах, в **новом** root-controlled lease точного кандидата допускается явно указать `"scheduled_demo": true` до запуска процесса. Это не продление старого lease и не разрешение на переключение само по себе. Допустим только один заданный Telegram actor, только `demo_send`, `demo_reminder` и `post_prompt` для собственной уже доставленной демо-сессии с оценкой ДО без оценки ПОСЛЕ, только время внутри lease с защитным запасом 10 секунд. Канонический Engine обрабатывает их через обычную очередь; остальные фоновые владельцы и precise scheduler не запускаются. После истечения или отзыва lease тот же guard блокирует новые внешние вызовы; уже принятый провайдером запрос отозвать нельзя. Нельзя обещать отправку за пределами lease либо при неработающем или зависшем тестовом worker. `scheduler_profile=exclusive_demo` — диагностическое свидетельство ограниченного тестового режима, не признак production readiness. Результат подтверждается фактическим PRE → аудио → Прослушал → POST на точном SHA; оба обязательных exact candidate device checks и программные проверки остаются обязательными.

### One Windows PC and one physical Android phone

The same dedicated Actions runner may carry
`metrotherapy-win10-candidate-live,metrotherapy-android-phone-candidate-live`
and run the two real jobs serially. The two workflows use
`C:\metrotherapy-candidate-e2e\live-targets.json`,
`C:\metrotherapy-candidate-e2e\profiles`, and
`C:\metrotherapy-candidate-e2e\android-phone.json`. Both files must name
the exact same tested main material SHA; the actual nonce responses bind
the running bot to that SHA. Configure the files and isolated backend before
allowing jobs to start. On the connected Windows runner, first run
`python scripts/mobile_live_preflight.py --target android-phone` against the
real local configuration, outside the maintenance lease: the installed
messengers must retain authenticated state, and each physical phone must
allow Android UI input. If that check fails, leave production running and
resolve the device capability before requesting the temporary switch. Rerun the original exact main push job if it fails.
Do not start a longer maintenance trial than its independently enforced lease.
If the two jobs cannot fit in one lease, stop/restore production and use a
new separately authorized lease for the same SHA for the other job. The
Telegram scheduled audio journey requires the approved restricted demo
scheduler during its lease; without it the timed path fails, not passes.
Do not use the test lease to publish permanent provider settings.

### Exact owner-approved historical VK replay

If a second owner-controlled test VK profile generated repeated normalization
records, the owner may separately approve the **specific historical records**
for a single preparation/preflight window. This does not register that profile
as an administrator, alter any production record, extend the runtime lease,
accept its incoming callbacks, or permit a new replay. The default 24-hour
foreign-account check is unchanged. Read the actual production snapshot first;
require the same VK actor, exact record IDs, identical normalization payload and
metadata, identical event-key digest, no linked VK identity, and no other
activity. Separate approval is required; do not infer ownership from a numeric ID.

Write `guard/owner-vk-replay-approval.json` under the exact candidate root as a
private root-owned regular file (0600; root-owned non-writable guard directory).
The JSON has exactly these keys: `mode` (`owner-vk-replay-history`),
`production_pid`, `candidate_sha`, `issued_at`, `expires_at` (integer epoch seconds,
maximum 30 minutes), `actor`, `event_ids` (2–16 sorted distinct positive record
IDs), `event_key_hash` (16 lowercase hex), `payload_sha256` (64 lowercase hex of
canonical sorted-key UTF-8 normalization JSON). Never commit the approval or
print its contents. Use `--owner-vk-replay-approval /absolute/candidate/root/guard/owner-vk-replay-approval.json`
both when preparing and when validating immediately before stopping production.
The immutable release identity and live production PID must match, every
approved record is independently re-read on the same read-only repeatable-read
snapshot, and any unapproved activity still blocks, including a new delivery of
the same replay. The candidate actor mapping retains only one verified actor per
channel. All other release checks, rollback and data isolation remain mandatory.

# Independent audio-content publication (operator runbook)

The code release remains immutable. Do not edit `/var/lib/metrotherapy/runtime/current/audio`
or any `audio-releases/<sha>` directory. Audio uploaded with WinSCP remains in
`/root/metrotherapy/audio/{demo,full}` under its original filename, including Cyrillic.

## Preparation

Requires a deployed code release containing `scripts/publish_audio_assets.py`.
This **does not require a clean Git working tree**, does not add MP3 to GitHub,
and does not replace the active code release. Run as root on the canonical host.

Before any switch, inspect the actual Telegram/VK/MAX file-size limits. A large
MP3 (e.g. 76 MB) may be unreadable by the default cloud Telegram Bot API upload
even if FFmpeg fully decodes it. Publication does **not** certify messenger delivery.

```bash
cd /root/metrotherapy
python3 scripts/publish_audio_assets.py stage
python3 scripts/publish_audio_assets.py status
```

The `STAGED` path ends in a 64-character content digest. Check the output.
A complete audio set must have demos `work` and `home`, an odd and even
full-track number, no duplicate full-track numbers, and no symbolic links.
The published tree is owned by root with group `metrotherapy` and files
readable by that group. Its content digest is validated on reuse and activation.

## First-time opt-in only (maintenance window)

The existing runtime reads `AUDIO_DIR` and `DEMO_DIR` at process import.
Do **not** edit the immutable code release or replace its `audio` symlink.
Before enabling this feature, back up the *external* production environment
file and verify it does not already override these paths.

After checking media limits and the new bundle, atomically activate the digest:

```bash
python3 scripts/publish_audio_assets.py activate --sha <64-character-STAGED-digest>
python3 scripts/publish_audio_assets.py status
```

In `/etc/metrotherapy/metrotherapy.env` set:

```dotenv
AUDIO_DIR=/var/lib/metrotherapy/audio-content/current/full
DEMO_DIR=/var/lib/metrotherapy/audio-content/current/demo
```

Only after ensuring the running code supports these env overrides and the
media assets validate, restart **metrotherapy.service** in the maintenance
window. Verify `/healthz`, `/readyz`, and live sending to a test user.
Use least privilege; never change `metrotherapy-bot.service` (not installed).
Preserve production secrets and the previous code/audio release.

## Later content-only releases

Keep the two env overrides. Upload audio to the original source paths, then:

```bash
python3 scripts/publish_audio_assets.py stage
python3 scripts/publish_audio_assets.py activate --sha <new-STAGED-digest>
python3 scripts/publish_audio_assets.py status
```

Each request resolves `current/full` or `current/demo` through the filesystem
link. In-flight sends may complete using a previously opened file; old sealed
assets remain available. Verify individual progress and Telegram, VK and MAX
delivery after switching. Existing sessions/cache may need a controlled restart
if pinned paths or provider file IDs prevent new content from being picked up.

Rollback (retains both sealed trees):

```bash
python3 scripts/publish_audio_assets.py rollback
python3 scripts/publish_audio_assets.py status
```

**Known boundary:** the canonical code-release integrity proof still certifies
its original pinned media assets; independently activated audio must be checked
with the new publisher's validator and live delivery tests. This is an opt-in
content pointer, not a replacement for immutable code-release rollback.

## Publication identity and subscriber safety

A full-track number must be parseable by `services.audio_anchor.parse_anchor`
and be in the canonical **1..1000** range. Unknown numbers and duplicate
anchors abort staging. Telegram's cross-messenger `file_id` cache key includes
a SHA-256 hash of the actual file bytes; reusing a filename cannot silently
return a previously cached recording.

The first delivery persists the **resolved physical file path** in
`user_audio_progress.pending_path`, not the mutable `current` symlink.
The canonical linked-account progress identity also records that path.
Confirming or repeating a pending recording uses that persisted path;
confirmed recordings use `last_path`. If a pre-existing pending record has
no recoverable media version, the operation fails closed rather than
substituting today's recording under the same anchor.

Do not delete old `audio-content/releases/<digest>` directories while any
outstanding pending or historically replayable recording may point to them.
The content-only pointer rollback is serialized across processes by an OS
file lock and a durable transaction journal. On the next stage/activate/
rollback/status command it reconciles an interrupted switch before proceeding.
No manual symlink manipulation is needed.

**Activation stop-condition:** do not enable audio-content/current in production
until existing unversioned pending deliveries have been reviewed and reconciled
and end-to-end Telegram, VK and MAX file delivery, replay and confirmation
have succeeded. MP3 media over provider limits must be addressed before the
switch; a valid SHA-256 digest does not prove the messenger accepted the file.

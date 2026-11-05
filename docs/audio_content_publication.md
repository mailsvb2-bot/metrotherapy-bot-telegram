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

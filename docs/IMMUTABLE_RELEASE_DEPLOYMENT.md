# Immutable production releases

## Runtime layout

The production Git checkout remains the source and webhook-deploy control plane:

```text
/root/metrotherapy
```

The running application is separate:

```text
/var/lib/metrotherapy/runtime/
├── releases/
│   ├── <40-char-git-sha>/
│   │   ├── .venv/
│   │   ├── main.py
│   │   ├── requirements.txt or requirements-py313.txt
│   │   └── .release.json
│   └── ...
├── current  -> releases/<deployed-sha>
└── previous -> releases/<rollback-sha>
```

Licensed audio is application state, not release code. The default shared store is:

```text
/var/lib/metrotherapy/audio
```

Each release contains an `audio` symlink to that shared store. Existing source-tree audio is copied into the shared store during the first immutable build.

## Sealing rules

A release is published only after all of the following are complete:

1. `git archive <sha>` creates a detached source snapshot.
2. A new `.venv` is created inside that release.
3. Runtime dependencies are installed from the Python-version-specific lock with `--require-hashes`.
4. Temporary venv paths are rewritten to the deterministic final release path.
5. Project bytecode is compiled with deterministic final `co_filename` paths.
6. The dependency lock SHA-256 and the complete release-tree SHA-256 are written to `.release.json`.
7. The staging directory is atomically renamed to `releases/<sha>`.
8. `scripts/immutable_release.py validate` recomputes both hashes before the release may be used.

The complete tree digest covers relative paths, file types, permission bits, symlink targets, and regular-file bytes. The marker itself is excluded to avoid a self-referential hash.

## Deployment sequence

`scripts/immutable_deploy.sh` performs this sequence:

1. Verify canonical `origin/main` exists and resolves to one valid 40-character SHA without mutating GitHub; temporary reviewed PR branches may coexist.
2. Fast-forward the source checkout. Resolve the release SHA from this tip,
   skipping only a consecutive tail of known one-parent audit records whose
   Git trees are identical to their parents. Keep the checkout on main.
3. On the first rollout, build the previously deployed SHA and point `current` to it.
4. Install the systemd override that executes `/var/lib/metrotherapy/runtime/current/.venv/bin/python`.
5. Require the real Windows and mobile jobs for the resolved SHA, then build
   and seal that exact SHA. Never substitute a different commit's checks.
6. Run strict candidate validation. This applies expand-compatible migrations.
7. Run the previous release against the expanded schema and require schema readiness.
8. Atomically set `previous` to the old `current`, then set `current` to the candidate.
9. Restart the service and require local health, local readiness, and public health.
10. Run the mandatory production gate, including backup freshness, isolated restore drill, payment/concurrency probes, user journeys, health, and readiness.
11. Revalidate both sealed release trees.
12. Atomically write `deployment-proof.json`.
13. Only then update the canonical `deployed_sha` marker.

If any step after the switch fails, the error trap atomically switches `current` back to `previous` and restarts the service. It does not run `git reset`, reinstall dependencies, or mutate either release.

## Systemd contract

The service must execute the symlinked runtime, never the source checkout:

```ini
[Service]
WorkingDirectory=/var/lib/metrotherapy/runtime/current
ExecStart=
ExecStart=/var/lib/metrotherapy/runtime/current/.venv/bin/python /var/lib/metrotherapy/runtime/current/main.py
Environment=PYTHONDONTWRITEBYTECODE=1
```

`scripts/immutable_deploy.sh` installs this as:

```text
/etc/systemd/system/metrotherapy.service.d/immutable-release.conf
```

## Mandatory production environment

The real deployment still requires:

- `/etc/metrotherapy/metrotherapy.env`;
- PostgreSQL production storage;
- `METRO_RESTORE_DRILL_DATABASE_URL` or `RESTORE_DATABASE_URL` pointing to a different database whose name contains `drill`, `restore`, or `test`;
- a fresh disaster-recovery backup and checksum manifest;
- normal health/readiness endpoints.

The restore script refuses the production URL, the same database name, system databases, and targets without a drill/test marker.

### First privacy-export rollout

The authoritative env file is migrated with:

```bash
cd /root/metrotherapy
git fetch --prune origin
git checkout main
git merge --ff-only origin/main
sudo bash scripts/prepare_privacy_export_rollout.sh
```

This command does not restart the service. It creates a timestamped backup,
atomically adds or repairs only `PRIVACY_EXPORT_HTTP_ENABLED`,
`PRIVACY_EXPORT_PUBLIC_BASE_URL`, and `PRIVACY_EXPORT_TOKEN_TTL_MINUTES`, then
runs the offline production runtime contract. Existing valid custom URL and TTL
values are retained. Duplicate managed keys, symlinks, world-writable env files,
and invalid HTTPS/TTL fallbacks fail closed before deployment.

After the first preparation, `scripts/immutable_deploy.sh` repeats the migration
idempotently after every fast-forward and before building or switching a release.

## Evidence

A successful deployment writes:

```text
/var/lib/metrotherapy/deploy-state/deployment-proof.json
/var/lib/metrotherapy/deploy-state/deployed_sha
```

The proof includes:

- exact deployed SHA and release directory;
- dependency lock and SHA-256;
- complete release-tree SHA-256;
- previous SHA, directory, and tree SHA-256;
- production-gate result;
- health and readiness URLs;
- UTC proof time.

`deployed_sha` is written after the proof, never during preflight or rollback.

## Source CI versus live acceptance

Repository tests prove release sealing, atomic symlink switching, rollback ordering, shell syntax, systemd paths, and deploy-gate ordering. They cannot prove the state of the real server, backup artifact, restore database, or deployed systemd process.

Issue `#143` must remain open until a production rollout provides redacted evidence for:

- exact deployed SHA;
- effective systemd `ExecStart` through `current`;
- `current` and `previous` targets;
- successful backup and isolated restore drill;
- previous-release compatibility with the expanded schema;
- successful production gate;
- rollback drill preserving the previous release tree byte-for-byte.


## Canonical audio asset identity and publication

There is **one** publication authority: `services/audio_asset_integrity.py`
and the existing immutable build/deploy pipeline (`scripts/build_immutable_release.sh`,
`scripts/immutable_deploy.sh`, `scripts/immutable_release.py`).
Do not create a second `audio-content/current` pointer, change `AUDIO_DIR`/
`DEMO_DIR` to a separate unverified catalog, or write inside a sealed release.

The builder stages a new audio tree from `AUDIO_SOURCE_DIR`, normalizes file
modes, seals it under `/var/lib/metrotherapy/audio-releases/<sha256>`, and
writes the exact digest to the new immutable code release's `.audio-assets.json`.
The current and previous release pointers remain the **only** activation and
rollback mechanism. Verify each release's audio pointer before and after
deployment; never retarget a release's existing `audio` symlink.

Audio deliveries persist the *resolved physical path*, not an ephemeral link.
A pending or confirmed replay therefore uses that original file even if the
active code release changes. Old asset versions referenced by progress rows or
access tokens must not be pruned merely because the code-release pointer moved.
Historic rows without a physical media identity must not be silently resolved
against a newer catalog. Telegram's cross-messenger cache key uses a SHA-256
of actual file bytes, not a filename that might be reused in a new asset version.

This mechanism **does not provide hot content-only activation**: publishing
a new audio version requires the existing immutable release transaction
until a content update can be proven consistent with the sealed code-release
manifest and rollback evidence. Keep any such extension within the canonical
manager rather than adding a parallel mutable audio pointer.

Before publishing uploaded full-length MP3 media, verify the complete
odd/even catalog, duplicate and out-of-range anchors, provider upload-size
limits, and live Telegram/VK/MAX delivery/replay/confirmation. A successful
asset SHA-256 validation is **not** evidence that a 69-77 MB upload can be
delivered by a particular provider. Do not activate a candidate when
historical pending records lack a recoverable physical file identity.

When the live-client proof blocks a release, the deployed build remains active.
Look for `stage=messenger_gate_blocked` in the audit commit, or
`deploy_last_stage=messenger_gate_blocked` in the deployed webhook's GET status.
The status distinguishes a missing exact-SHA push run, an in-progress run,
a cancelled run, and a completed non-green run. It identifies the blocking
workflow without exposing the runner's output. Inspect or rerun the original
push check after its required runners are available; a successful scheduled run
or a run for a different commit cannot authorize this release.

Both required device workflows use a separate shared concurrency group per
workflow. Within each group, `queue: max` keeps waiting runs instead of replacing
the only pending slot on a later push, dispatch or scheduled event. Only one
run per group can use the authenticated device profiles at a time. GitHub caps
each waiting queue at 100; if it grows, restore the required runner capacity
rather than starting overlapping suites against the same profiles. A push
without file changes (including the deploy worker's result-only commit) does
not enter either queue. Every changed path still triggers the push check.
Neither setting substitutes for an available runner, restarts an already
cancelled run or relaxes the exact-SHA evidence requirements. Rerunning the
deploy after all device checks finish uses one release SHA for candidate
preparation, proof, archive, and deployed marker, even when main advances
solely through audit records. A non-audit commit or a changed tree stops
audit resolution and needs its own original push checks. Missing Git history
fails closed. This does not schedule a new deployment when checks finish.

### Confirming the running candidate

Authenticated diagnostics on the existing `/healthz` and `/readyz` probes
include `release_sha` for an immutable build. The process reads its own
validated marker identity at startup; moving the `current` symlink does
not change what an old process reports. Compare that field to the expected
candidate on the isolated staging or production target. Use the existing
protected diagnostics credentials; public health JSON is unchanged.
Missing `release_sha` is unverified, not evidence that the SHA matches.
This is runtime identity only; it does not replace the required authenticated
messenger journeys or the checked deployment proof.

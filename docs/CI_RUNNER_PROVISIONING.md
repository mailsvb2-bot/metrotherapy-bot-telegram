# Metrotherapy self-hosted CI runner provisioning

The canonical Metrotherapy production server is IPv4 `147.45.146.112`.

The repository's Linux CI workflows use the self-hosted label `metrotherapy-ci`. Historical evidence showed that runner `metrotherapy-ci-01` had been executing on a different machine (`7557405-me744613.twc1.net`). The canonical migration is therefore to replace that runner registration from the Metrotherapy server, not to keep another server carrying Metrotherapy CI state.

## Install on the canonical server

Run from a clean checkout of this repository on `147.45.146.112`:

```bash
sudo GITHUB_RUNNER_TOKEN='<short-lived registration token>' \
  bash scripts/install_ci_runner_on_canonical_server.sh
```

The registration token is short-lived and must never be committed, written to an env file, or copied into GitHub Actions logs.

The installer fails closed unless it can prove that the host public IPv4 is `147.45.146.112`. It registers the runner with the existing name `metrotherapy-ci-01` and `--replace`, which replaces the old GitHub registration and invalidates the previous runner credentials.

The runner receives both labels:

- `metrotherapy-ci` for compatibility with current workflows;
- `metrotherapy-prod-147-45-146-112` as the canonical host-specific identity.

It also installs the existing CPU/IO resource guard and writes a non-secret identity marker to `/etc/metrotherapy/ci-runner-identity.env`.

## Verify

```bash
sudo bash scripts/verify_ci_runner_identity.sh
```

Expected result:

```text
CI_RUNNER_IDENTITY_OK host_id=prod-147-45-146-112 ipv4=147.45.146.112 runner=metrotherapy-ci-01
```

After the canonical runner is online and verified, workflows may be tightened to require both `metrotherapy-ci` and `metrotherapy-prod-147-45-146-112`, preventing a generic Metrotherapy label on another server from accepting CI jobs.

## Safety

The installer does not contain or persist GitHub registration tokens. It refuses to overwrite an already configured runner unless `ALLOW_RECONFIGURE=1` is explicitly set after manual audit. Production application secrets under `/etc/metrotherapy/metrotherapy.env` are not read or modified.

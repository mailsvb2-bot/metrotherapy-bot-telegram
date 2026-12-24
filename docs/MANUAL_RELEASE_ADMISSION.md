# Explicit owner-authorized manual production release

Automatic deploys, recovery workflows and the normal deploy.sh invocation
still require both exact Windows and Android physical-device jobs plus all six
software quality jobs. The one-shot operator policy is not proof of those
physical journeys. It is an explicit, recorded owner decision for one exact
material main commit and the current main tip. Never report it as device proof.

## Local operator contract

Only the local root operator on the canonical production host, with a controlling
terminal and canonical entrypoint lock FD 8, may invoke the policy. There is no
GitHub workflow input, environment switch, webhook or remote recovery override.
The local operator must first establish the already-merged exact material SHA
and exact current main tip, obtain an explicit owner decision for that release
despite incomplete device evidence, and create a private one-shot authorization.
Use a fresh random 32-lowercase-hex approval ID, UNIX UTC integer timestamps
with a maximum 1800-second validity window, and a traceable non-secret owner
decision reference (letters/digits, underscore, dot, colon or hyphen).

The on-host location is fixed: /etc/metrotherapy/manual-release-approvals/pending.json.
The directory must be root-owned 0700, ancestors root-owned and not group/other
writable. The file must be a regular root-owned 0600 file, not a symlink or
hard link; no existing pending file should be overwritten. Required JSON schema:

```json
{
  "version": 1,
  "approval_id": "<fresh 32 lowercase hex characters>",
  "owner_decision_ref": "<the explicit owner decision reference>",
  "release_sha": "<exact new material main commit>",
  "main_tip": "<exact current main ref>",
  "issued_at": 0,
  "expires_at": 0,
  "decision": "authorize_release_without_completed_physical_device_evidence"
}
```

The example is intentionally invalid placeholders, not an authorization. From a
root terminal invoke the exact path:

```bash
bash /root/metrotherapy/deploy.sh --manual-release
```

The normal deploy lock and remote main topology check occur first. The policy
checks exact local material and latest GitHub main, obtains every required exact
SHA software CI result, rechecks main, then consumes pending.json before any
candidate recovery/production mutation. A durable, exclusive
consumed-APPROVAL_ID.json receipt is bound to the current wrapper's Linux boot,
PID and process start time. A restart, expired authorization, replayed approval,
changed main, incomplete software CI, missing credentials or noninteractive
worker cannot use it. If failed, diagnose and obtain a fresh owner decision for
the then-current SHA, never delete consumed receipts to reuse approval.

The same admission is rechecked before building and directly before switching.
All existing immutable artifact validation, migration/backward compatibility,
health/readiness, backup/restore, runtime SHA and rollback controls remain.
Deployment proof records release_admission=owner_approved_manual,
manual_approval_id and physical_device_evidence=NOT_PROVEN. Routine restarts
preserve this evidence; they cannot upgrade it to verified device evidence.
Only the full real candidate device path can constitute physical acceptance.

## Copyable operator command template

Replace all three placeholders **before** execution with the owner-approved
exact values, after the material SHA's required software CI is green. Run the
whole block in the genuine root server console. It refuses to overwrite an
existing pending authorization or insecure directory. The final deploy is only
invoked after successfully writing the explicit approval.

```bash
/usr/bin/python3 - '<material-sha>' '<current-main-tip>' '<owner-decision-reference>' <<'PY' &&
import json, os, re, stat, sys, time, uuid
sha, tip, decision_ref = sys.argv[1:]
if os.getuid() != 0 or os.geteuid() != 0:
    raise SystemExit("Local root required")
if any(not re.fullmatch(r"[0-9a-f]{40}", x) or x == "0"*40 for x in (sha, tip)):
    raise SystemExit("Exact SHA and main tip required")
if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", decision_ref):
    raise SystemExit("Owner decision reference required")
fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
try:
    for name in ("etc", "metrotherapy", "manual-release-approvals"):
        if name == "manual-release-approvals":
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                print("Existing approval directory; checking ownership and mode.")
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        os.close(fd)
        fd = child
        info = os.fstat(fd)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise SystemExit("Insecure approval directory ancestry")
    if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
        raise SystemExit("Expected private approval directory mode 0700")
    now = int(time.time())
    approval = dict(version=1, approval_id=uuid.uuid4().hex,
        owner_decision_ref=decision_ref, release_sha=sha, main_tip=tip,
        issued_at=now, expires_at=now+1800,
        decision="authorize_release_without_completed_physical_device_evidence")
    out = os.open("pending.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                  0o600, dir_fd=fd)
    with os.fdopen(out, "w", encoding="utf-8") as stream:
        json.dump(approval, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(fd)
    print("Owner authorization recorded for the exact release; device evidence NOT_PROVEN.")
finally:
    os.close(fd)
PY
bash /root/metrotherapy/deploy.sh --manual-release
```

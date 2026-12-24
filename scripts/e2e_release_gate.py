from __future__ import annotations

"""Fail-closed production release proof from real GitHub Actions live jobs.

The ordinary production policy requires authenticated browser and physical
device runs for the exact material SHA; no synthetic or skipped job is accepted.
The explicit, one-shot local owner policy records a distinct release admission
without asserting physical proof. Both policies require exact software CI.
"""

import argparse
import stat
import time
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO = "mailsvb2-bot/metrotherapy-bot-telegram"
REQUIRED: dict[str, dict[str, frozenset[str]]] = {
    "live-messenger-e2e.yml": {
        "live / Windows 10 x64 / Telegram VK MAX": frozenset(
            {"self-hosted", "windows", "x64", "metrotherapy-win10-candidate-live"},
        ),
    },
    "mobile-device-live-e2e.yml": {
        "required live / Android Phone / Telegram VK MAX": frozenset(
            {"self-hosted", "windows", "x64", "metrotherapy-android-phone-candidate-live"},
        ),
    },
}
# Owner-approved available-equipment release policy. Extended platforms are
# separately dispatched compatibility checks, never fabricated green proof.
QUEUE_GROUPS = {
    "live-messenger-e2e.yml": "live-messenger-candidate-v1",
    "mobile-device-live-e2e.yml": "mobile-device-candidate-v1",
}
QUALITY_JOBS = {
    "ci.yml": ("quality / py3.12", "static security / py3.12", "postgres / payment and concurrency"),
    "release-gate.yml": ("release-gate",),
    "critical-static.yml": ("expanded mypy, Bandit and deploy governance / py3.12",),
    "user-scenario-matrix.yml": ("all public journeys / py3.12",),
}
QUALITY_WORKFLOWS = tuple(QUALITY_JOBS)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class LiveReleaseBlocked(RuntimeError):
    """Missing, skipped or failed real-device evidence."""


_RESULT_PREFIXES = (
    "[deploy-failure-result] ",
    "[deploy-success-result] ",
    "[ops-live-proof-result] ",
    "_ops-live-proof-result_ ",
    "[max-trust-install-result] ",
    "[stars-provider-audit-result] ",
    "[max-provider-audit-result] ",
    "[vk-provider-audit-result] ",
)


def _git_output(source_dir: Path, *args: str) -> str:
    try:
        return subprocess.check_output(  # nosec B603
            ["/usr/bin/git", "--no-replace-objects", "-C", str(source_dir), *args],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
            encoding="utf-8", errors="replace",
        ).strip("\n")
    except (OSError, subprocess.SubprocessError) as exc:
        raise LiveReleaseBlocked("audit_history_unavailable") from exc


def resolve_release_sha(tip: str, source_dir: Path) -> str:
    """Keep the exact commit to build and test, excluding only the audit tail."""
    if SHA_RE.fullmatch(tip) is None or tip == "0" * 40:
        raise LiveReleaseBlocked("invalid_release_sha")
    candidate = tip
    for _ in range(129):
        fields = _git_output(source_dir, "show", "-s", "--format=%T%x00%P%x00%s", candidate).split("\0", 2)
        if len(fields) != 3 or not SHA_RE.fullmatch(fields[0]):
            raise LiveReleaseBlocked("audit_history_unavailable")
        tree, parent_list, subject = fields
        if not subject.startswith(_RESULT_PREFIXES):
            return candidate
        parents = parent_list.split()
        if not parents:
            raise LiveReleaseBlocked("audit_history_unavailable")
        if len(parents) != 1:
            return candidate
        parent = parents[0]
        if SHA_RE.fullmatch(parent) is None:
            raise LiveReleaseBlocked("audit_history_unavailable")
        if _git_output(source_dir, "rev-parse", parent + "^{tree}") != tree:
            return candidate
        candidate = parent
    raise LiveReleaseBlocked("audit_history_limit")


def _github_json(path: str) -> dict[str, Any]:
    if not path.startswith("/repos/" + REPO + "/"):
        raise LiveReleaseBlocked("unexpected_github_path")
    url = "https://api.github.com" + path
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "metrotherapy-required-live-release-gate",
    }
    token = os.environ.get("METRO_GITHUB_READ_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        # The repository is private: an anonymous GitHub API request returns
        # HTTP 404 even when its actions exist. Read-only Actions access is
        # required on the production server, never a write-capable token.
        if exc.code in (401, 403, 404):
            raise LiveReleaseBlocked("github_actions_read_credentials_required") from None
        raise LiveReleaseBlocked("github_evidence_http_failure") from None
    except urllib.error.URLError as exc:
        # Never expose auth headers, token-bearing exceptions or response body.
        raise LiveReleaseBlocked("github_evidence_unavailable") from exc
    except TimeoutError as exc:
        raise LiveReleaseBlocked("github_evidence_unavailable") from exc
    except OSError as exc:
        raise LiveReleaseBlocked("github_evidence_unavailable") from exc
    except ValueError as exc:
        raise LiveReleaseBlocked("github_evidence_unavailable") from exc
    if not isinstance(result, dict):
        raise LiveReleaseBlocked("github_response_invalid")
    return result


def verify_current_main_tip(sha: str, fetch: Any = _github_json) -> None:
    """A recovery request must not be sent from a superseded main event."""
    if SHA_RE.fullmatch(sha) is None or sha == "0" * 40:
        raise LiveReleaseBlocked("invalid_release_sha")
    ref = fetch(f"/repos/{REPO}/git/ref/heads/main")
    obj = ref.get("object")
    if (ref.get("ref") != "refs/heads/main" or not isinstance(obj, dict)
            or obj.get("type") != "commit" or obj.get("sha") != sha):
        raise LiveReleaseBlocked("recovery_main_advanced")


def _required_steps(workflow: str, job_name: str) -> tuple[str, ...]:
    if workflow == "live-messenger-e2e.yml":
        os_caption = job_name.split(" / ")[1].removesuffix(" x64")
        return (
            "Checkout",
            f"Prove persistent {os_caption} x64 runner",
            "Install pinned live E2E harness",
            "Run exact candidate Telegram VK MAX journeys",
        )
    return (
        "Checkout",
        "Resolve installed Android platform tools",
        "Prove real device and automation endpoint",
        "Run exact candidate Telegram VK MAX user journeys",
    )


def _steps_succeeded(job: dict[str, Any], required: tuple[str, ...]) -> bool:
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    previous = 0
    for name in required:
        matches = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
        if len(matches) != 1:
            return False
        step = matches[0]
        number = step.get("number")
        if (
            step.get("status") != "completed"
            or step.get("conclusion") != "success"
            or type(number) is not int
            or number <= previous
        ):
            return False
        previous = number
    return True


def _latest_green_push_run(sha: str, workflow: str, fetch: Any, *, missing_reason: str = "no_exact_sha_live_run") -> int:
    query = urllib.parse.urlencode({"head_sha": sha, "event": "push", "branch": "main", "per_page": 30})
    runs = fetch(f"/repos/{REPO}/actions/workflows/{workflow}/runs?{query}").get("workflow_runs")
    if not isinstance(runs, list):
        raise LiveReleaseBlocked(f"invalid_runs:{workflow}")
    exact = [
        run for run in runs
        if isinstance(run, dict)
        and run.get("head_sha") == sha
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("path") == f".github/workflows/{workflow}"
        and isinstance(run.get("head_repository"), dict)
        and run["head_repository"].get("full_name") == REPO
    ]
    if not exact:
        raise LiveReleaseBlocked(f"{missing_reason}:{workflow}")
    # An earlier green result cannot hide a newer failed/restarted run.
    # Run attempt only orders reruns of the same ID, not different runs
    # created within the same timestamp.
    if any(type(run.get("id")) is not int or run["id"] <= 0
           or type(run.get("run_attempt", 1)) is not int or run.get("run_attempt", 1) <= 0 for run in exact):
        raise LiveReleaseBlocked(f"invalid_run_id:{workflow}")
    latest = max(exact, key=lambda run: (str(run.get("created_at", "")), run["id"], run.get("run_attempt", 1)))
    status, conclusion = latest.get("status"), latest.get("conclusion")
    if status != "completed":
        reason = (
            "workflow_pending"
            if status in ("requested", "waiting", "pending", "queued", "in_progress")
            else "workflow_not_green"
        )
        raise LiveReleaseBlocked(f"{reason}:{workflow}")
    if conclusion != "success":
        reason = "workflow_cancelled" if conclusion == "cancelled" else "workflow_not_green"
        raise LiveReleaseBlocked(f"{reason}:{workflow}")
    run_id = latest.get("id")
    if type(run_id) is not int or run_id <= 0:
        raise LiveReleaseBlocked(f"invalid_run_id:{workflow}")
    return run_id


def evaluate(sha: str, fetch: Any = _github_json) -> list[str]:
    if SHA_RE.fullmatch(sha) is None or sha == "0" * 40:
        raise LiveReleaseBlocked("invalid_release_sha")
    verified: list[str] = []
    for workflow, required_jobs in REQUIRED.items():
        run_id = _latest_green_push_run(sha, workflow, fetch)
        jobs = fetch(f"/repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100").get("jobs")
        if not isinstance(jobs, list):
            raise LiveReleaseBlocked(f"invalid_jobs:{workflow}")
        for required, expected_labels in required_jobs.items():
            matching = [job for job in jobs if isinstance(job, dict) and job.get("name") == required]
            if len(matching) != 1:
                raise LiveReleaseBlocked(f"missing_or_duplicate_real_job:{workflow}:{required}")
            job = matching[0]
            if job.get("status") != "completed" or job.get("conclusion") != "success":
                raise LiveReleaseBlocked(f"real_job_not_green:{workflow}:{required}")
            labels = job.get("labels")
            runner = job.get("runner_name")
            runner_id = job.get("runner_id")
            if (
                job.get("head_sha") != sha
                or job.get("run_id") != run_id
                or type(runner_id) is not int
                or runner_id <= 0
                or not isinstance(runner, str)
                or not runner.strip()
                or not isinstance(labels, list)
                or not expected_labels <= {label.casefold() for label in labels if isinstance(label, str)}
                # Job success alone can include skipped conditional steps.
                or not _steps_succeeded(job, _required_steps(workflow, required))
            ):
                raise LiveReleaseBlocked(f"workflow_not_green:{workflow}")
            verified.append(required)
    evaluate_quality(sha, fetch=fetch)
    return verified


def evaluate_quality(sha: str, fetch: Any = _github_json) -> int:
    if SHA_RE.fullmatch(sha) is None or sha == "0" * 40:
        raise LiveReleaseBlocked("invalid_release_sha")
    # Exact software evidence is required by the server and manual recovery,
    # not just the automatic workflow. A green run with skipped mandatory
    # jobs is insufficient even when both physical paths passed.
    for workflow, required_jobs in QUALITY_JOBS.items():
        run_id = _latest_green_push_run(sha, workflow, fetch, missing_reason="no_exact_sha_quality_run")
        jobs = fetch(f"/repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100").get("jobs")
        if not isinstance(jobs, list):
            raise LiveReleaseBlocked(f"invalid_jobs:{workflow}")
        for required in required_jobs:
            matching = [job for job in jobs if isinstance(job, dict) and job.get("name") == required]
            if len(matching) != 1 or matching[0].get("head_sha") != sha or matching[0].get("run_id") != run_id or matching[0].get("status") != "completed" or matching[0].get("conclusion") != "success":
                raise LiveReleaseBlocked(f"quality_job_not_green:{workflow}:{required}")
    return sum(map(len, QUALITY_JOBS.values()))


def automatic_recovery_wait_reason(candidate: str, completed_sha: str, main_tip: str, fetch: Any = _github_json) -> str | None:
    """A completed main push is a wakeup, never release proof itself.

    Enqueue only today's exact material release after both independently
    checked live matrices are green. An earlier successful signed enqueue
    suppresses a duplicate automatic attempt; explicit recovery remains
    available if that server-side attempt failed.
    """
    if any(SHA_RE.fullmatch(value) is None or value == "0" * 40 for value in (candidate, completed_sha, main_tip)):
        raise LiveReleaseBlocked("invalid_release_sha")
    if completed_sha != candidate:
        return "superseded_or_audit_sha"
    try:
        evaluate(candidate, fetch=fetch)
        verify_current_main_tip(main_tip, fetch=fetch)
    except LiveReleaseBlocked as exc:
        reason = str(exc)
        if reason == "recovery_main_advanced" or reason.startswith(("workflow_pending:", "no_exact_sha_live_run:", "no_exact_sha_quality_run:")):
            return reason
        raise
    state = fetch(f"/repos/{REPO}/commits/{candidate}/status")
    statuses = state.get("statuses")
    if state.get("sha") != candidate or not isinstance(statuses, list):
        raise LiveReleaseBlocked("invalid_recovery_status")
    if any(isinstance(status, dict) and status.get("context") == "ops/production-deploy-recovery"
           and status.get("state") == "success" for status in statuses):
        return "already_queued"
    # The status read is not proof; do not allow a newer main to slip past.
    try:
        verify_current_main_tip(main_tip, fetch=fetch)
    except LiveReleaseBlocked as exc:
        if str(exc) == "recovery_main_advanced":
            return str(exc)
        raise
    return None


# Deliberate, one-shot local operator policy. This is NOT physical live proof
# and is never read by automatic recovery, webhook jobs or ordinary deployment.
MANUAL_APPROVAL_ROOT = Path("/etc/metrotherapy/manual-release-approvals")
MANUAL_SOURCE = Path("/root/metrotherapy")
MANUAL_MAX_SECONDS = 1800
MANUAL_ID = re.compile(r"[0-9a-f]{32}")
MANUAL_REF = re.compile(r"[A-Za-z0-9_.:-]{8,128}")
MANUAL_FIELDS = frozenset({"version", "approval_id", "owner_decision_ref", "release_sha",
                           "main_tip", "issued_at", "expires_at", "decision"})
MANUAL_DECISION = "authorize_release_without_completed_physical_device_evidence"


def _private_directory(path: Path) -> int:
    # Traverse each component with openat and O_NOFOLLOW; reject group/other
    # writers in the ancestry, even if the final file itself is private.
    if not path.is_absolute():
        raise LiveReleaseBlocked("manual_approval_directory_invalid")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    transferred = False
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                raise LiveReleaseBlocked("manual_approval_directory_not_private")
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise LiveReleaseBlocked("manual_approval_directory_not_private")
        transferred = True
        return fd
    finally:
        if not transferred:
            os.close(fd)


def _private_json(directory: int, name: str) -> dict[str, Any]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 8192):
            raise LiveReleaseBlocked("manual_approval_file_not_private")
        data = os.read(fd, 8193)
        if len(data) > 8192:
            raise LiveReleaseBlocked("manual_approval_file_not_private")
        # No duplicate JSON keys: consent cannot be parsed ambiguously.
        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise LiveReleaseBlocked("manual_approval_duplicate_key")
                result[key] = value
            return result
        parsed = json.loads(data, object_pairs_hook=unique)
        if not isinstance(parsed, dict):
            raise LiveReleaseBlocked("manual_approval_invalid")
        return parsed
    finally:
        os.close(fd)


def _operator_binding(source: Path, pid: int) -> str:
    if sys.platform != "linux":
        raise LiveReleaseBlocked("manual_approval_local_root_operator_required")
    import fcntl
    if (os.getuid() != 0 or os.geteuid() != 0 or not os.isatty(0)
            or os.environ.get("DEPLOY_TRIGGER_SHA") or source != MANUAL_SOURCE
            or pid <= 1):
        raise LiveReleaseBlocked("manual_approval_local_root_operator_required")
    # FD 8 is the canonical local deploy entrypoint lock, never the worker's
    # inherited FD 9. An environment sentinel alone is not lock evidence.
    expected = os.stat(source / "data/deploy/metrotherapy_deploy.lock", follow_symlinks=False)
    actual = os.fstat(8)
    if (not stat.S_ISREG(expected.st_mode) or expected.st_uid != 0
            or stat.S_IMODE(expected.st_mode) & 0o022
            or (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino)):
        raise LiveReleaseBlocked("manual_approval_canonical_lock_required")
    try:
        fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise LiveReleaseBlocked("manual_approval_canonical_lock_required") from None
    # The receipt is bound to the still-running wrapper process, not merely a
    # user-supplied PID. Include boot identity and monotonic process start time.
    ancestor = os.getppid()
    for _ in range(32):
        _, separator, process_fields = Path(f"/proc/{ancestor}/stat").read_text().rpartition(")")
        fields = process_fields.split()
        if not separator or len(fields) < 20 or not fields[1].isdigit() or not fields[19].isdigit():
            raise LiveReleaseBlocked("manual_approval_operator_process_mismatch")
        if ancestor == pid:
            invocation = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if invocation[-1:] == [b""]:
                invocation.pop()
            if (len(invocation) != 3 or Path(os.fsdecode(invocation[0])).name != "bash"
                    or invocation[1:] != [os.fsencode(source / "deploy.sh"), b"--manual-release"]):
                raise LiveReleaseBlocked("manual_approval_operator_process_mismatch")
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"{boot}:{pid}:{fields[19]}"
        ancestor = int(fields[1])
        if ancestor <= 1:
            break
    raise LiveReleaseBlocked("manual_approval_operator_process_mismatch")


def _validate_manual_approval(approval: dict[str, Any], sha: str, tip: str, now: int) -> None:
    if (set(approval) != MANUAL_FIELDS or type(approval["version"]) is not int
            or approval["version"] != 1 or approval["decision"] != MANUAL_DECISION
            or not isinstance(approval["approval_id"], str) or not MANUAL_ID.fullmatch(approval["approval_id"])
            or not isinstance(approval["owner_decision_ref"], str) or not MANUAL_REF.fullmatch(approval["owner_decision_ref"])):
        raise LiveReleaseBlocked("manual_approval_invalid")
    if approval["release_sha"] != sha or approval["main_tip"] != tip:
        raise LiveReleaseBlocked("manual_approval_sha_mismatch")
    issued, expires = approval["issued_at"], approval["expires_at"]
    if (type(issued) is not int or type(expires) is not int or not issued <= now < expires
            or not 0 < expires - issued <= MANUAL_MAX_SECONDS):
        raise LiveReleaseBlocked("manual_approval_expired_or_invalid_window")


def _manual_exact_identity(source: Path, sha: str, tip: str, fetch: Any) -> None:
    if (_git_output(source, "rev-parse", "HEAD") != tip
            or _git_output(source, "rev-parse", "refs/heads/main") != tip
            or _git_output(source, "rev-parse", "refs/remotes/origin/main") != tip
            or resolve_release_sha(tip, source) != sha):
        raise LiveReleaseBlocked("manual_approval_main_identity_mismatch")
    verify_current_main_tip(tip, fetch=fetch)


def manual_release_admission(sha: str, tip: str, source: Path, operator_pid: int,
                             *, receipt_id: str | None = None, fetch: Any = _github_json) -> str:
    if any(SHA_RE.fullmatch(value) is None or value == "0" * 40 for value in (sha, tip)):
        raise LiveReleaseBlocked("invalid_release_sha")
    try:
        binding = _operator_binding(source, operator_pid)
        directory = _private_directory(MANUAL_APPROVAL_ROOT)
        try:
            if receipt_id is None:
                approval = _private_json(directory, "pending.json")
            else:
                if not MANUAL_ID.fullmatch(receipt_id):
                    raise LiveReleaseBlocked("manual_approval_invalid_receipt")
                receipt = _private_json(directory, f"consumed-{receipt_id}.json")
                if (set(receipt) != {"approval", "operator_binding", "consumed_at"}
                        or receipt["operator_binding"] != binding or not isinstance(receipt["approval"], dict)
                        or type(receipt["consumed_at"]) is not int):
                    raise LiveReleaseBlocked("manual_approval_receipt_operator_mismatch")
                approval = receipt["approval"]
                if (approval.get("approval_id") != receipt_id
                        or not isinstance(approval.get("issued_at"), int)
                        or not approval["issued_at"] <= receipt["consumed_at"] <= int(time.time())):
                    raise LiveReleaseBlocked("manual_approval_invalid_receipt")
            _validate_manual_approval(approval, sha, tip, int(time.time()))
            _manual_exact_identity(source, sha, tip, fetch)
            quality_count = evaluate_quality(sha, fetch=fetch)
            _manual_exact_identity(source, sha, tip, fetch)
            now = int(time.time())
            _validate_manual_approval(approval, sha, tip, now)
            if receipt_id is None:
                receipt_id = approval["approval_id"]
                # O_EXCL is the atomic, durable replay barrier. A crash even
                # before unlink leaves an existing receipt and denies replay.
                try:
                    fd = os.open(f"consumed-{receipt_id}.json",
                                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                except FileExistsError:
                    raise LiveReleaseBlocked("manual_approval_already_consumed") from None
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump({"approval": approval, "operator_binding": binding, "consumed_at": now}, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.fsync(directory)
                os.unlink("pending.json", dir_fd=directory)
                os.fsync(directory)
            if not isinstance(receipt_id, str):
                raise LiveReleaseBlocked("manual_approval_invalid_receipt")
            print(f"OWNER_APPROVED_MANUAL_RELEASE sha={sha} tip={tip} approval_id={receipt_id} "
                  f"owner_decision_ref={approval['owner_decision_ref']} verified_quality_jobs={quality_count} "
                  "physical_device_evidence=NOT_PROVEN", file=sys.stderr)
            return receipt_id
        finally:
            os.close(directory)
    except (OSError, ValueError):
        raise LiveReleaseBlocked("manual_approval_unavailable_or_invalid") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha", required=True)
    parser.add_argument("--resolve-source-dir", type=Path)
    parser.add_argument("--expected-main-tip", help="For a recovery dispatch, reject a superseded main event")
    parser.add_argument("--automatic-trigger-sha", help="Completed main push SHA; independently check both exact live workflows")
    manual = parser.add_mutually_exclusive_group()
    manual.add_argument("--manual-consume", action="store_true")
    manual.add_argument("--manual-recheck", metavar="RECEIPT_ID")
    parser.add_argument("--manual-source-dir", type=Path)
    parser.add_argument("--manual-operator-pid", type=int)
    args = parser.parse_args()
    if args.manual_consume or args.manual_recheck is not None:
        try:
            if (args.resolve_source_dir is not None or args.automatic_trigger_sha is not None
                    or args.expected_main_tip is None or args.manual_source_dir is None
                    or args.manual_operator_pid is None):
                raise LiveReleaseBlocked("manual_approval_invalid_invocation")
            print(manual_release_admission(args.sha, args.expected_main_tip, args.manual_source_dir,
                                           args.manual_operator_pid, receipt_id=args.manual_recheck))
            return 0
        except LiveReleaseBlocked as exc:
            print(f"OWNER_APPROVED_MANUAL_RELEASE_BLOCKED reason={exc}", file=sys.stderr)
            return 1
    if args.manual_source_dir is not None or args.manual_operator_pid is not None:
        parser.error("manual fields require an explicit manual operator mode")
    if args.resolve_source_dir is not None:
        try:
            print(resolve_release_sha(args.sha, args.resolve_source_dir))
        except LiveReleaseBlocked as exc:
            print(f"IMMUTABLE_DEPLOY_FAILED release identity reason={exc}", file=sys.stderr)
            return 1
        return 0
    try:
        if args.automatic_trigger_sha is not None:
            if args.expected_main_tip is None:
                raise LiveReleaseBlocked("invalid_release_sha")
            reason = automatic_recovery_wait_reason(args.sha, args.automatic_trigger_sha, args.expected_main_tip)
            if reason is not None:
                print(f"MANDATORY_LIVE_E2E_DEFERRED reason={reason}")
                return 0
            print(f"MANDATORY_LIVE_E2E_OK sha={args.sha} verified_real_jobs={sum(map(len, REQUIRED.values()))}")
            return 0
        verified = evaluate(args.sha)
        if args.expected_main_tip is not None:
            verify_current_main_tip(args.expected_main_tip)
    except LiveReleaseBlocked as exc:
        print(f"MANDATORY_LIVE_E2E_BLOCKED reason={exc}", file=sys.stderr)
        if str(exc) == "recovery_main_advanced":
            print("Main advanced during release recovery; reselect the exact material SHA.", file=sys.stderr)
            return 1
        print(
            "Required: exact isolated candidate on Windows 10 and a physical Android phone, "
            "all three authenticated messenger audio journeys and software CI. "
            "Provision runners and authenticated test profiles; skipped, queued "
            "and synthetic runs cannot authorize deployment. "
            "Private GitHub repo: provision METRO_GITHUB_READ_TOKEN with "
            "Actions:read and Metadata:read on the production server.",
            file=sys.stderr,
        )
        return 1
    print(f"MANDATORY_LIVE_E2E_OK sha={args.sha} verified_real_jobs={len(verified)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

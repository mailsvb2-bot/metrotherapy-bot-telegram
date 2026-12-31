from __future__ import annotations

"""Remove only obsolete, never-started queue leases ahead of the material release.

This never issues release evidence, changes required devices, or deploys code.
Use the canonical release identity resolver and recheck all destructive inputs
immediately before requesting asynchronous GitHub cancellation.
"""

import argparse
import json
import os
import subprocess  # nosec B404 - fixed git executable and validated commit IDs
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from scripts import e2e_release_gate as gate

_GROUPS = gate.QUEUE_GROUPS
_ROOT = "/repos/" + gate.REPO
_WAITING = {"requested", "waiting", "pending", "queued"}
Fetch = Callable[[str], dict[str, Any]]
Cancel = Callable[[int], None]


def _get(path: str) -> dict[str, Any]:
    # This operation is intentionally separate from production's read token.
    return _request(path, "GET")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        # Never forward a scoped Actions token to another URL/domain.
        return None


def _request(path: str, method: str) -> dict[str, Any]:
    if method not in {"GET", "POST"}:
        raise gate.LiveReleaseBlocked("unexpected_queue_api_method")
    if not path.startswith(_ROOT + "/actions/") and path != _ROOT + "/git/ref/heads/main":
        raise gate.LiveReleaseBlocked("unexpected_queue_api_path")
    token = os.environ.get("METRO_GITHUB_QUEUE_TOKEN", "").strip()
    if method == "POST" and not token:
        raise gate.LiveReleaseBlocked("queue_actions_token_required")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10",
               "User-Agent": "metrotherapy-live-queue-recovery"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(
        "https://api.github.com" + path,
        headers=headers,
        method=method,
    )
    # Report only a fixed operation class and numeric HTTP status. Never include a
    # request URL, provider response body, token, or exception string.
    route = urllib.parse.urlsplit(path).path
    if route == _ROOT + "/git/ref/heads/main":
        phase = "main_ref"
    elif "/concurrency_groups/" in route:
        phase = "queue_order"
    elif "/workflows/" in route:
        phase = "current_runs"
    elif route.endswith("/jobs"):
        phase = "run_jobs"
    elif route.endswith("/cancel"):
        phase = "cancel"
    else:
        phase = "run_detail"
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=15) as response:
            if method == "POST":
                if response.status != 202:
                    raise gate.LiveReleaseBlocked("queue_cancel_not_accepted")
                return {}
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        code = exc.code if type(exc.code) is int and 300 <= exc.code <= 599 else 0
        raise gate.LiveReleaseBlocked(f"queue_api_unavailable phase={phase} http_status={code}") from None
    except (OSError, ValueError):
        # Authentication and provider response bodies must never be logged.
        raise gate.LiveReleaseBlocked(f"queue_api_unavailable phase={phase}") from None
    if not isinstance(data, dict):
        raise gate.LiveReleaseBlocked("queue_api_invalid_response")
    return data


def _cancel(run_id: int) -> None:
    if type(run_id) is not int or run_id <= 0:
        raise gate.LiveReleaseBlocked("queue_invalid_run_id")
    _request(f"{_ROOT}/actions/runs/{run_id}/cancel", "POST")


def _ancestor(old: str, tip: str, source: Path) -> bool:
    try:
        result = subprocess.run(  # nosec B603
            ["/usr/bin/git", "--no-replace-objects", "-C", str(source), "merge-base", "--is-ancestor", old, tip],
            capture_output=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _owned_run(run: dict[str, Any], workflow: str, run_id: int) -> bool:
    repository = run.get("head_repository")
    return (run.get("id") == run_id and run.get("head_branch") == "main"
            and run.get("path") == f".github/workflows/{workflow}"
            and isinstance(repository, dict) and repository.get("full_name") == gate.REPO
            and isinstance(run.get("head_sha"), str) and gate.SHA_RE.fullmatch(run["head_sha"]) is not None)


def _current_run(fetch: Fetch, workflow: str, candidate: str) -> int | None:
    query = urllib.parse.urlencode({"head_sha": candidate, "event": "push", "branch": "main", "per_page": 30})
    data = fetch(f"{_ROOT}/actions/workflows/{workflow}/runs?{query}")
    runs = data.get("workflow_runs")
    if not isinstance(runs, list) or type(data.get("total_count")) is not int or data["total_count"] != len(runs):
        raise gate.LiveReleaseBlocked("queue_current_runs_incomplete")
    matching = [r for r in runs if isinstance(r, dict) and type(r.get("id")) is int
                and _owned_run(r, workflow, r["id"]) and r["head_sha"] == candidate and r.get("event") == "push"]
    if len(matching) != 1 or matching[0].get("status") not in _WAITING:
        return None
    return matching[0]["id"]


def _prior_release(fetch: Fetch, workflow: str, run_id: int, tip: str, candidate: str, source: Path) -> str | None:
    run = fetch(f"{_ROOT}/actions/runs/{run_id}")
    if (not _owned_run(run, workflow, run_id) or run.get("status") not in _WAITING
            or run.get("event") not in {"push", "schedule"} or run.get("run_attempt") != 1
            or run.get("head_sha") in {candidate, tip}):
        return None
    sha = run["head_sha"]
    if not _ancestor(sha, tip, source):
        return None
    resolved = gate.resolve_release_sha(sha, source)
    kind = "obsolete_audit"
    if resolved == sha:
        # Only an exact older material main push is superseded. Never cancel
        # manual dispatch, reruns, or jobs for the candidate being admitted.
        if run.get("event") != "push" or not _ancestor(sha, candidate, source):
            return None
        kind = "superseded_material"
    data = fetch(f"{_ROOT}/actions/runs/{run_id}/jobs?per_page=100")
    jobs = data.get("jobs")
    if not isinstance(jobs, list) or type(data.get("total_count")) is not int or data["total_count"] != len(jobs):
        return None
    for job in jobs:
        if (not isinstance(job, dict) or job.get("run_id") != run_id or job.get("head_sha") != sha
                or job.get("runner_id") not in (0, None) or job.get("runner_name") not in ("", None)
                or job.get("steps") not in ([], None)):
            return None
        if job.get("status") not in _WAITING and not (kind == "obsolete_audit"
                and job.get("status") == "completed" and job.get("conclusion") == "skipped"):
            return None
    # Empty jobs are safe only before the workflow has entered its job stage.
    if not jobs and run.get("status") not in {"pending", "requested", "waiting"}:
        return None
    return kind


def _ahead(fetch: Fetch, workflow: str, current: int) -> list[int]:
    data = fetch(f"{_ROOT}/actions/concurrency_groups/{_GROUPS[workflow]}?ahead_of_run={current}")
    members = data.get("group_members")
    if (data.get("group_name") != _GROUPS[workflow] or not isinstance(members, list)
            or type(data.get("total_count")) is not int or data["total_count"] != len(members) or not members):
        raise gate.LiveReleaseBlocked("queue_members_incomplete")
    ids: list[int] = []
    for member in members:
        if (not isinstance(member, dict) or type(member.get("run_id")) is not int
                or member["run_id"] <= 0 or member.get("job_id") is not None):
            raise gate.LiveReleaseBlocked("queue_member_invalid")
        ids.append(member["run_id"])
    if ids[-1] != current or len(set(ids)) != len(ids):
        raise gate.LiveReleaseBlocked("queue_current_member_missing")
    return ids[:-1]


def recover(tip: str, source: Path, *, fetch: Fetch = _get, cancel: Cancel | None = None,
            report: Callable[[str], None] | None = None) -> list[tuple[str, int]]:
    if gate._git_output(source, "rev-parse", "HEAD") != tip:
        raise gate.LiveReleaseBlocked("queue_checkout_mismatch")
    gate.verify_current_main_tip(tip, fetch)
    candidate = gate.resolve_release_sha(tip, source)
    selected: list[tuple[str, int]] = []
    for workflow in _GROUPS:
        current = _current_run(fetch, workflow, candidate)
        if current is None:
            continue  # no exact current material push waiting; do nothing
        for run_id in _ahead(fetch, workflow, current):
            kind = _prior_release(fetch, workflow, run_id, tip, candidate, source)
            if report is not None:
                report(f"LIVE_QUEUE_BLOCKER workflow={workflow} current={current} run_id={run_id} classification={kind or 'protected'}")
            if kind is None:
                continue
            if cancel is not None:
                # Revalidate the exact release, ordered queue and runner state.
                gate.verify_current_main_tip(tip, fetch)
                if _current_run(fetch, workflow, candidate) != current:
                    raise gate.LiveReleaseBlocked("queue_current_run_changed")
                if run_id not in _ahead(fetch, workflow, current):
                    continue
                if _prior_release(fetch, workflow, run_id, tip, candidate, source) != kind:
                    continue
                cancel(run_id)
            selected.append((workflow, run_id))
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-tip", required=True)
    parser.add_argument("--source-dir", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true", help="Cancel only proved obsolete, never-started jobs; otherwise report")
    args = parser.parse_args()
    try:
        selected = recover(args.main_tip, args.source_dir, cancel=_cancel if args.apply else None, report=print)
    except gate.LiveReleaseBlocked as exc:
        if str(exc) == "recovery_main_advanced":
            # The newer main push has its own queue-maintenance run.
            print("LIVE_QUEUE_RECOVERY_SKIPPED reason=main_advanced")
            return 0
        print(f"LIVE_QUEUE_RECOVERY_BLOCKED reason={exc}")
        return 1
    for workflow, run_id in selected:
        print(f"LIVE_QUEUE_{'CANCEL_REQUESTED' if args.apply else 'OBSOLETE'} workflow={workflow} run_id={run_id}")
    print(f"LIVE_QUEUE_RECOVERY_COUNT={len(selected)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.probe_auto_audio_dry_run import _cleanup_probe_rows
from services.probe_safety import (
    ProbeMutationAuthorizationRequired,
    is_safe_probe_error_code,
    mutation_authorized,
    require_live_db_mutation,
    safe_probe_error_code,
)
from services.schema import init_db

DEFAULT_USERS = 150
DEFAULT_CONCURRENCY = 16
DEFAULT_WORKER_TIMEOUT_SECONDS = 45
BASE_SYNTHETIC_USER_ID = -910_001_000


class IsolatedProbeFailure(RuntimeError):
    def __init__(self, error_code: str) -> None:
        self.error_code = str(error_code)
        super().__init__(self.error_code)


def _bounded_worker_timeout() -> int:
    raw = str(os.getenv("AUTO_AUDIO_WORKER_TIMEOUT_SECONDS", DEFAULT_WORKER_TIMEOUT_SECONDS)).strip()
    try:
        value = int(raw)
    except ValueError:
        value = DEFAULT_WORKER_TIMEOUT_SECONDS
    return min(max(value, 5), 180)


def _isolated_probe_command(*, user_id: int, slot: str) -> list[str]:
    return [
        sys.executable,
        str(ROOT / "scripts" / "probe_auto_audio_dry_run.py"),
        "--user-id",
        str(int(user_id)),
        "--slot",
        str(slot),
        "--skip-schema-init",
        "--allow-live-db-mutation",
        "--json",
    ]


def _run_isolated_probe(*, user_id: int, slot: str, timeout_seconds: int) -> int:
    proc = subprocess.run(  # nosec B603
        _isolated_probe_command(user_id=user_id, slot=slot),
        cwd=str(ROOT),
        env=os.environ.copy(),
        text=True,
        capture_output=True,
        check=False,
        timeout=int(timeout_seconds),
    )
    payload: dict | None = None
    for raw_line in reversed((proc.stdout or "").splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break

    if proc.returncode != 0:
        error_code = str((payload or {}).get("error_code") or "")
        if is_safe_probe_error_code(error_code):
            raise IsolatedProbeFailure(error_code)
        raise RuntimeError(f"isolated_probe_exit_{int(proc.returncode)}")

    if not payload or payload.get("ok") is not True:
        raise RuntimeError("isolated_probe_invalid_result")
    return max(0, int(payload.get("rows_touched") or 0))


def _cleanup_failed_worker(user_id: int) -> None:
    try:
        _cleanup_probe_rows(user_id=int(user_id))
    except Exception:  # validator: allow-wide-except
        # Cleanup is best-effort evidence hygiene. The worker user id is synthetic,
        # and a cleanup failure must not hide the primary bounded probe failure.
        return


def run_load_probe(
    *,
    users: int = DEFAULT_USERS,
    concurrency: int = DEFAULT_CONCURRENCY,
    slot: str = "morning",
    allow_live_db_mutation: bool,
) -> dict:
    require_live_db_mutation(bool(allow_live_db_mutation))

    users = int(users)
    concurrency = max(1, int(concurrency))
    if users <= 0:
        raise SystemExit("AUTO_AUDIO_LOAD_DRY_RUN_FAILED users must be positive")
    if users > 500:
        raise SystemExit("AUTO_AUDIO_LOAD_DRY_RUN_FAILED users limit is 500")

    init_db()

    started = time.monotonic()
    user_ids = [BASE_SYNTHETIC_USER_ID - idx for idx in range(users)]
    rows_touched = 0
    failures: list[str] = []

    worker_timeout = _bounded_worker_timeout()
    with ThreadPoolExecutor(max_workers=min(concurrency, users)) as pool:
        futures = {
            pool.submit(
                _run_isolated_probe,
                user_id=user_id,
                slot=slot,
                timeout_seconds=worker_timeout,
            ): user_id
            for user_id in user_ids
        }
        for future in as_completed(futures):
            user_id = futures[future]
            try:
                rows_touched += int(future.result())
            except subprocess.TimeoutExpired as exc:
                _cleanup_failed_worker(user_id)
                failures.append(
                    f"user_id={user_id} error_code={safe_probe_error_code(exc)}"
                )
            except IsolatedProbeFailure as exc:
                _cleanup_failed_worker(user_id)
                failures.append(
                    f"user_id={user_id} error_code={exc.error_code}"
                )
            except Exception as exc:  # validator: allow-wide-except
                _cleanup_failed_worker(user_id)
                failures.append(
                    f"user_id={user_id} error_code={safe_probe_error_code(exc)}"
                )

    elapsed = round(time.monotonic() - started, 3)
    payload = {
        "ok": not failures,
        "probe": "auto_audio_load_dry_run",
        "users": users,
        "concurrency": min(concurrency, users),
        "worker_timeout_seconds": worker_timeout,
        "slot": slot,
        "elapsed_seconds": elapsed,
        "rows_touched": rows_touched,
        "failures": failures[:10],
    }
    if failures:
        raise SystemExit(
            "AUTO_AUDIO_LOAD_DRY_RUN_FAILED "
            + json.dumps(payload, ensure_ascii=False, sort_keys=True)
        )
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="No-send auto-audio dry-run load probe")
    parser.add_argument(
        "--users",
        type=int,
        default=int(os.getenv("AUTO_AUDIO_LOAD_USERS", str(DEFAULT_USERS))),
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=int(os.getenv("AUTO_AUDIO_LOAD_CONCURRENCY", str(DEFAULT_CONCURRENCY))),
    )
    parser.add_argument(
        "--slot",
        choices=("morning", "evening"),
        default=os.getenv("AUTO_AUDIO_LOAD_SLOT", "morning"),
    )
    parser.add_argument("--allow-live-db-mutation", action="store_true")
    args = parser.parse_args()

    try:
        payload = run_load_probe(
            users=int(args.users),
            concurrency=int(args.concurrency),
            slot=str(args.slot),
            allow_live_db_mutation=mutation_authorized(
                bool(args.allow_live_db_mutation)
            ),
        )
    except ProbeMutationAuthorizationRequired as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "applied": False,
                    "database_touched": False,
                    "error_code": str(exc),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2

    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

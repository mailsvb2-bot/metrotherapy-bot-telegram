from __future__ import annotations

"""Rehearse exact old -> new -> old schema startup in a fresh PostgreSQL DB.

Uses the existing local restore-drill database preparation owner. No production
rows are copied, no app network runtimes are started, and the DB name is checked
through each release's actual storage owner before that release can migrate.
"""
import argparse
import os
import re
import secrets
import signal
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.postgres_prepare_restore_drill_db import prepare_drill_db, _runuser_binary

_SCHEMA_ENTRY = """
import os
from pathlib import Path
from services.db import get_connection
with get_connection() as conn:
    current = conn.execute("SELECT current_database()").fetchone()
    if current is None or current[0] != os.environ["METRO_ROLLBACK_REHEARSAL_DB"]:
        raise RuntimeError("rollback rehearsal database identity mismatch")
from services.schema import init_db
init_db()
if os.environ["METRO_ROLLBACK_VALIDATE_STARTUP"] == "1":
    from core.startup_checks import run_startup_checks
    from services.validator import validate_prod_guardrails, validate_all
    validate_prod_guardrails(strict=True)
    run_startup_checks(Path.cwd())
    validate_all(strict=True)
    from services.db.schema.readiness import schema_readiness
    ok, error = schema_readiness()
    if not ok:
        raise RuntimeError("rollback rehearsal previous schema not ready")
"""


def _privacy_failure_reason(output: str) -> str:
    """Expose only validated schema identifiers, never arbitrary child output."""
    marker = "privacy_manifest_invalid"
    if marker not in output:
        return "strict_schema_startup_failed"
    for line in output.splitlines():
        if marker + ":" not in line:
            continue
        detail = line.split(marker + ":", 1)[1].strip()
        # The manifest emits only these structured fields and SQL identifiers.
        if len(detail) <= 2048 and re.fullmatch(
            r"(?:unknown|invalid|missing_required)=[a-zA-Z0-9_,:;=]+"
            r"(?:\|(?:unknown|invalid|missing_required)=[a-zA-Z0-9_,:;=]+)*",
            detail,
        ):
            return marker + ":" + detail
    return marker


def _run_release(release: Path, env: dict[str, str], *, validate: bool, stage: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", release.name) or not (release / ".release.json").is_file():
        raise RuntimeError("rollback rehearsal requires exact sealed release directory")
    child_env = dict(env, METRO_ROLLBACK_VALIDATE_STARTUP="1" if validate else "0")
    # Canonical release interpreter, its own working directory/modules, no
    # shell and no inherited PYTHONPATH. Never log DSNs or provider credentials.
    completed = subprocess.run(  # nosec B603
        [str(release / ".venv/bin/python"), "-B", "-c", _SCHEMA_ENTRY],
        cwd=release, env=child_env, capture_output=True, text=True, timeout=300, check=False,
    )
    if completed.returncode:
        # Keep only safe stage name and machine-readable privacy failure class.
        reason = _privacy_failure_reason(completed.stdout + "\n" + completed.stderr)
        raise RuntimeError(f"rollback rehearsal {stage}: {reason}")
    print(f"ROLLBACK_REHEARSAL_STAGE_OK stage={stage}", flush=True)


def rehearse(previous: Path, candidate: Path) -> None:
    engine = os.getenv("METRO_DB_ENGINE") or ("postgres" if os.getenv("DATABASE_URL") else "")
    if engine.strip().lower() not in {"postgres", "postgresql", "pg"}:
        raise RuntimeError("rollback rehearsal requires PostgreSQL engine")
    previous, candidate = previous.resolve(strict=True), candidate.resolve(strict=True)
    name = "metrotherapy_rollback_test_" + secrets.token_hex(12)
    # The canonical preparer explicitly refuses production DB names and returns
    # whether THIS call created the database. Never reuse an existing target.
    prepared = prepare_drill_db(target_db=name)
    if not prepared.ok or not prepared.created or prepared.existed or prepared.target_db != name:
        raise RuntimeError("rollback rehearsal could not prove newly created test database")
    try:
        if unquote(urlsplit(prepared.target_url).path.strip("/")) != name:
            raise RuntimeError("rollback rehearsal target mismatch")
        with tempfile.TemporaryDirectory(prefix="metro_rollback_rehearsal_") as folder:
            scratch = Path(folder)
            for part in ("data", "logs", "tmp", "cache"):
                (scratch / part).mkdir()
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            env.update(
                LOAD_DOTENV="0", PYTHONDONTWRITEBYTECODE="1",
                DATABASE_URL=prepared.target_url, METRO_DATABASE_URL=prepared.target_url,
                METRO_DB_ENGINE="postgres", METRO_ROLLBACK_REHEARSAL_DB=name,
                METRO_WRITABLE_ROOT=str(scratch), METRO_DATA_DIR=str(scratch / "data"),
                METRO_LOGS_DIR=str(scratch / "logs"), METRO_DB_PATH=str(scratch / "data/unused.db"),
                LOG_PATH=str(scratch / "logs/app.log"), STORE_LOG_PATH=str(scratch / "logs/store.log"),
                TMPDIR=str(scratch / "tmp"), PYTHONPYCACHEPREFIX=str(scratch / "cache"),
                XDG_CACHE_HOME=str(scratch / "cache"), MPLCONFIGDIR=str(scratch / "cache"),
                VALIDATOR_RELEASE_MODE="1", VALIDATOR_STRICT="1", VALIDATOR_GUARDRAILS_STRICT="1",
            )
            _run_release(previous, env, validate=False, stage="previous_schema")
            _run_release(candidate, env, validate=False, stage="candidate_expansion")
            _run_release(previous, env, validate=True, stage="previous_strict_startup")
        print("ROLLBACK_REHEARSAL_OK", flush=True)
    finally:
        # Only this invocation's fresh, random, explicitly disposable DB.
        # No --force and no target from operator input; never drop production.
        cleanup = subprocess.run(  # nosec B603
            [_runuser_binary(), "-u", "postgres", "--", "dropdb", "--", name],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if cleanup.returncode:
            raise RuntimeError("rollback rehearsal disposable database cleanup failed")
        print("ROLLBACK_REHEARSAL_CLEANUP_OK", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--previous", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    args = parser.parse_args()
    def interrupted(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        rehearse(args.previous, args.candidate)
    except RuntimeError as exc:
        # Suppress arbitrary subprocess error text/credentials from operator logs.
        if str(exc).startswith("rollback rehearsal"):
            print(f"ROLLBACK_REHEARSAL_BLOCKED {exc}", file=sys.stderr)
        else:
            print("ROLLBACK_REHEARSAL_BLOCKED local rehearsal unavailable", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("ROLLBACK_REHEARSAL_BLOCKED local rehearsal unavailable", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("ROLLBACK_REHEARSAL_BLOCKED local rehearsal timeout", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations


import ast
import time
from pathlib import Path
from typing import Any, Optional

from services.db import execute
from services.db_writer import enqueue


def _now_ts() -> int:
    return int(time.time())


def get_flag(key: str) -> bool:
    row = execute("SELECT value FROM engine_state WHERE key=?", (key,), fetchone=True)
    if not row:
        return False
    return str(row["value"] or "0") == "1"


async def acquire_lock(key: str, *, ttl_sec: int = 60) -> bool:
    """Acquire a coarse lock stored in SQLite.

    Uses a single UPSERT with a conditional UPDATE and RETURNING.
    If lock cannot be acquired, returns False.
    """
    now = _now_ts()
    expires_before = now - int(ttl_sec)

    sql = (
        "INSERT INTO engine_state(key, value, updated_at) VALUES(?, '1', ?) "
        "ON CONFLICT(key) DO UPDATE SET value='1', updated_at=? "
        "WHERE engine_state.value='0' OR engine_state.updated_at < ? "
        "RETURNING key"
    )

    row = await enqueue(sql, (key, now, now, expires_before), fetchone=True)
    return bool(row)


async def release_lock(key: str) -> None:
    now = _now_ts()
    await enqueue(
        "INSERT INTO engine_state(key, value, updated_at) VALUES(?, '0', ?) "
        "ON CONFLICT(key) DO UPDATE SET value='0', updated_at=?",
        (key, now, now),
    )


# This immutable source capability is consumed by the canonical release
# compatibility checker. A prior runtime without this generation cannot own
# the newly exposed payment/egress state machine.
PAYMENT_RUNTIME_GENERATION = 2
_PAYMENT_RUNTIME_FLOOR_KEY = "payment_runtime_floor_v2"


def mark_payment_runtime_floor_in_conn(conn: Any) -> None:
    """Monotonic release fence in the SAME transaction as first exposure."""
    conn.execute(
        "INSERT INTO engine_state(key,value,updated_at) VALUES(?,'1',?) "
        "ON CONFLICT(key) DO NOTHING",
        (_PAYMENT_RUNTIME_FLOOR_KEY, _now_ts()),
    )


def payment_runtime_floor_required(conn: Any) -> bool:
    row = conn.execute("SELECT value FROM engine_state WHERE key=?", (_PAYMENT_RUNTIME_FLOOR_KEY,)).fetchone()
    if row is not None:
        if row[0] != "1":
            raise RuntimeError("payment_runtime_floor_marker_invalid")
        return True
    # Also recognize concrete state in a reader-bridge snapshot or interrupted
    # earlier writer. Missing legacy columns are fine; unreadable tables are not.
    from services.db.runtime import is_postgres_enabled

    def columns(table: str) -> set[str]:
        query = ("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?"
                 if is_postgres_enabled() else "SELECT name FROM pragma_table_info(?)")
        return {str(row[0]) for row in conn.execute(query, (table,)).fetchall()}

    payments, refunds, outbox = (columns(name) for name in ("payments", "telegram_stars_refunds", "premium_delivery_outbox"))
    if not {"user_id", "processing_status"} <= payments or "status" not in refunds or "status" not in outbox:
        raise RuntimeError("payment_runtime_floor_schema_unreadable")
    if "telegram_payer_external_id" in payments:
        if conn.execute(
            "SELECT 1 FROM payments WHERE telegram_payer_external_id IS NOT NULL LIMIT 1"
        ).fetchone() is not None:
            return True
    if "stars_fulfillment_admitted_at_utc" in payments:
        if conn.execute(
            "SELECT 1 FROM payments WHERE stars_fulfillment_admitted_at_utc IS NOT NULL LIMIT 1"
        ).fetchone() is not None:
            return True
    if "telegram_payer_external_id" in refunds:
        if conn.execute(
            "SELECT 1 FROM telegram_stars_refunds WHERE telegram_payer_external_id IS NOT NULL LIMIT 1"
        ).fetchone() is not None:
            return True
    if conn.execute(
        "SELECT 1 FROM telegram_stars_refunds WHERE status IN ('provider_inflight','provider_unknown') LIMIT 1"
    ).fetchone() is not None:
        return True
    if conn.execute(
        "SELECT 1 FROM premium_delivery_outbox WHERE status IN ('sending','delivery_unknown') LIMIT 1"
    ).fetchone() is not None:
        return True
    for sql_column in ("claim_token", "receipt_digest"):
        if sql_column in outbox and conn.execute(
            f"SELECT 1 FROM premium_delivery_outbox WHERE {sql_column} IS NOT NULL LIMIT 1"
        ).fetchone() is not None:
            return True
    return False


def _release_payment_runtime_generation(release: Path) -> int:
    # The caller already validates the exact immutable release. Read the
    # capability statically, never execute a target whose DB compatibility is
    # still unknown, and reject a malformed/ambiguous capability.
    source = release / "services" / "engine_state.py"
    if not source.is_file() or source.is_symlink():
        return 0
    return _source_payment_runtime_generation(source.read_text(encoding="utf-8"))


def _source_payment_runtime_generation(source: str) -> int:
    values = [
        item.value.value for item in ast.parse(source).body
        if isinstance(item, ast.Assign) and len(item.targets) == 1
        and isinstance(item.targets[0], ast.Name) and item.targets[0].id == "PAYMENT_RUNTIME_GENERATION"
        and isinstance(item.value, ast.Constant) and type(item.value.value) is int
    ]
    return values[0] if len(values) == 1 else 0


def assert_payment_runtime_compatible(release: Path, *, recovery_source: str | None = None) -> None:
    """Read-only release downgrade fence; no schema initialization or provider."""
    from services.db.read_only import get_db_ro

    with get_db_ro() as conn:
        required = payment_runtime_floor_required(conn)
    target = _release_payment_runtime_generation(release)
    current = _source_payment_runtime_generation(recovery_source) if recovery_source is not None else 0
    if (required and target < PAYMENT_RUNTIME_GENERATION) or target < current:
        raise RuntimeError("payment_runtime_floor_incompatible_release")

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from core.runtime_env import env_int
from services.db import db

log = logging.getLogger(__name__)

TECHNICAL_EVENT_NAMES = (
    "auto_audio_error",
    "auto_audio_telegram_delivery_error",
    "auto_audio_quiet_hours_block",
    "auto_audio_stale_lock_reclaimed",
    "idempotency_skip",
)


@dataclass(frozen=True)
class EventRetentionResult:
    expired_deleted: int = 0
    capped_deleted: int = 0

    @property
    def total_deleted(self) -> int:
        return int(self.expired_deleted) + int(self.capped_deleted)


def _delete_batch(conn: Any, sql: str, params: tuple[object, ...]) -> int:
    cursor = conn.execute(sql, params)
    return max(0, int(getattr(cursor, "rowcount", 0) or 0))


def _prune_with_conn(
    conn: Any,
    *,
    cutoff_iso: str,
    batch_size: int,
    max_batches: int,
    max_rows_per_name: int,
) -> EventRetentionResult:
    placeholders = ",".join("?" for _ in TECHNICAL_EVENT_NAMES)
    expired_deleted = 0
    capped_deleted = 0

    expired_sql = f"""
        DELETE FROM events
        WHERE id IN (
            SELECT id
            FROM events
            WHERE name IN ({placeholders})
              AND COALESCE(NULLIF(created_at,''), NULLIF(ts,'')) < ?
            ORDER BY id
            LIMIT ?
        )
    """
    for _ in range(max_batches):
        deleted = _delete_batch(
            conn,
            expired_sql,
            (*TECHNICAL_EVENT_NAMES, cutoff_iso, batch_size),
        )
        expired_deleted += deleted
        if deleted < batch_size:
            break

    # TTL protects normal growth. The hard per-name cap protects the server from
    # a future regression that emits a same-day telemetry storm faster than TTL
    # can help.
    for name in TECHNICAL_EVENT_NAMES:
        row = conn.execute("SELECT COUNT(*) FROM events WHERE name=?", (name,)).fetchone()
        count = int((row[0] if row else 0) or 0)
        excess = max(0, count - max_rows_per_name)
        batches = 0
        while excess > 0 and batches < max_batches:
            limit = min(batch_size, excess)
            deleted = _delete_batch(
                conn,
                """
                DELETE FROM events
                WHERE id IN (
                    SELECT id
                    FROM events
                    WHERE name=?
                    ORDER BY COALESCE(NULLIF(created_at,''), NULLIF(ts,''), ''), id
                    LIMIT ?
                )
                """,
                (name, limit),
            )
            capped_deleted += deleted
            batches += 1
            if deleted <= 0:
                break
            excess -= deleted

    return EventRetentionResult(
        expired_deleted=expired_deleted,
        capped_deleted=capped_deleted,
    )


def prune_technical_events(
    *,
    conn: Any | None = None,
    now: datetime | None = None,
    retention_days: int | None = None,
    batch_size: int | None = None,
    max_batches: int | None = None,
    max_rows_per_name: int | None = None,
) -> EventRetentionResult:
    days = retention_days if retention_days is not None else env_int(
        "TECHNICAL_EVENT_RETENTION_DAYS", 7, minimum=1, maximum=90
    )
    batch = batch_size if batch_size is not None else env_int(
        "TECHNICAL_EVENT_RETENTION_BATCH", 5000, minimum=100, maximum=50_000
    )
    batches = max_batches if max_batches is not None else env_int(
        "TECHNICAL_EVENT_RETENTION_MAX_BATCHES", 20, minimum=1, maximum=200
    )
    max_rows = max_rows_per_name if max_rows_per_name is not None else env_int(
        "TECHNICAL_EVENT_MAX_ROWS_PER_NAME", 20_000, minimum=1000, maximum=1_000_000
    )
    current = now or datetime.now(timezone.utc)
    cutoff = (current - timedelta(days=int(days))).replace(microsecond=0).isoformat()

    if conn is not None:
        result = _prune_with_conn(
            conn,
            cutoff_iso=cutoff,
            batch_size=int(batch),
            max_batches=int(batches),
            max_rows_per_name=int(max_rows),
        )
    else:
        with db() as managed:
            result = _prune_with_conn(
                managed,
                cutoff_iso=cutoff,
                batch_size=int(batch),
                max_batches=int(batches),
                max_rows_per_name=int(max_rows),
            )

    if result.total_deleted:
        log.info(
            "Technical event retention deleted=%s expired=%s capped=%s",
            result.total_deleted,
            result.expired_deleted,
            result.capped_deleted,
        )
    return result
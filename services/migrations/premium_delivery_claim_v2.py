"""Extend the existing premium outbox and fence old ambiguous Stars refunds."""
from __future__ import annotations

import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied

NAME = "premium_delivery_claim_v2"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("SAVEPOINT premium_delivery_claim")
    try:
        if is_postgres_enabled():
            conn.execute("LOCK TABLE payments, telegram_stars_refunds, premium_delivery_outbox IN ACCESS EXCLUSIVE MODE")
            if migration_applied(conn, NAME):
                conn.execute("RELEASE SAVEPOINT premium_delivery_claim")
                return
        # A prepared old refund had no durable provider-call claim; it may
        # already have reached Telegram. Require verified operator recovery
        # before admitting the new attempt state machine, never replay it.
        old = conn.execute(
            "SELECT 1 FROM telegram_stars_refunds WHERE status IN ('preparing','prepared') LIMIT 1"
        ).fetchone()
        if old is not None:
            raise RuntimeError("premium_claim_migration_old_stars_refund_requires_recovery")
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(premium_delivery_outbox)").fetchall()}
        additions = {
            "canonical_route_required": "INTEGER NOT NULL DEFAULT 0 CHECK(canonical_route_required IN (0,1))",
            "claim_token": "TEXT CHECK(claim_token IS NULL OR LENGTH(claim_token)=32)",
            "receipt_digest": "TEXT CHECK(receipt_digest IS NULL OR LENGTH(receipt_digest)=64)",
            "provider": "TEXT",
            "provider_payment_id": "TEXT",
        }
        if not {"id","user_id","idempotency_key","status"} <= columns or columns.intersection(additions):
            raise RuntimeError("premium_claim_migration_unexpected_outbox_shape")
        for column, ddl in additions.items():
            conn.execute(f"ALTER TABLE premium_delivery_outbox ADD COLUMN {column} {ddl}")
        mark_migration(conn, NAME)
    except Exception:  # validator: allow-wide-except
        conn.execute("ROLLBACK TO SAVEPOINT premium_delivery_claim")
        conn.execute("RELEASE SAVEPOINT premium_delivery_claim")
        raise
    conn.execute("RELEASE SAVEPOINT premium_delivery_claim")

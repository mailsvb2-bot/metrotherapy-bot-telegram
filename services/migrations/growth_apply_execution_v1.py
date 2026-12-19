from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

MIGRATION_NAME = "growth_apply_execution_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, MIGRATION_NAME):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS growth_apply_executions (
            request_id BIGINT PRIMARY KEY REFERENCES growth_apply_requests(id),
            executor_id BIGINT NOT NULL,
            target_key TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('claimed','verified','blocked','unknown')),
            evidence_json TEXT NOT NULL DEFAULT '{}',
            claimed_at TEXT NOT NULL,
            finished_at TEXT
        )
        """
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_growth_apply_campaign_claim "
                 "ON growth_apply_executions(target_key) WHERE status IN ('claimed','unknown')")
    mark_migration(conn, MIGRATION_NAME)

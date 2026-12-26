"""Extend the existing messenger outbox with a typed one-shot warning origin."""
from __future__ import annotations

from services.migrations._helpers import mark_migration, migration_applied

NAME = "messenger_funding_warning_delivery_v1"


def apply(conn):
    if migration_applied(conn, NAME):
        return
    for table, additions in (
        ("messenger_delivery_outbox", {
            "origin": "TEXT NOT NULL DEFAULT 'inbound_reply' CHECK(origin IN ('inbound_reply','funding_warning'))",
        }),
        ("growth_funding_warning_evidence", {
            "dispatch_state": "TEXT NOT NULL DEFAULT 'NOT_ENQUEUED' CHECK(dispatch_state IN ('NOT_ENQUEUED','QUEUED','ATTEMPTING','ACCEPTED','UNKNOWN','BLOCKED'))",
            "dispatch_receipt_digest": "TEXT CHECK((dispatch_state='ACCEPTED' AND dispatch_receipt_digest IS NOT NULL) OR (dispatch_state!='ACCEPTED' AND dispatch_receipt_digest IS NULL))",
        }),
    ):
        columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}  # nosec B608 - fixed table
        for column, ddl in additions.items():
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")  # nosec B608 - fixed DDL
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_messenger_funding_warning_episode
        ON messenger_delivery_outbox(event_key) WHERE origin='funding_warning'""")
    mark_migration(conn, NAME)

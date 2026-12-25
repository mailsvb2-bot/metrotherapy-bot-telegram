"""Local opt-in and blocked warning evidence; never a messenger queue."""
from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_funding_notification_preference_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_funding_notification_preference (
        account_digest TEXT NOT NULL, provider_account_id BIGINT NOT NULL CHECK(provider_account_id>0),
        version BIGINT NOT NULL CHECK(version>0), actor_id BIGINT NOT NULL CHECK(actor_id>0),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), platform TEXT,
        recipient_digest TEXT, source_digest TEXT NOT NULL, changed_at TEXT NOT NULL,
        PRIMARY KEY(account_digest,provider_account_id,version),
        CHECK ((enabled=0 AND platform IS NULL AND recipient_digest IS NULL)
            OR (enabled=1 AND platform IN ('telegram','vk','max') AND recipient_digest IS NOT NULL)))""")
    # Keep one intent attached to the existing warning episode. This is
    # diagnostic metadata, not a delivery status or another outbox.
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_funding_warning_evidence)").fetchall()}
    if "notification_state" not in columns:
        conn.execute("""ALTER TABLE growth_funding_warning_evidence ADD COLUMN notification_state TEXT
            NOT NULL DEFAULT 'NOT_REQUESTED' CHECK(notification_state IN
            ('NOT_REQUESTED','RECIPIENT_UNVERIFIED','TRANSPORT_UNPROVEN'))""")
    if "notification_version" not in columns:
        conn.execute("""ALTER TABLE growth_funding_warning_evidence ADD COLUMN notification_version BIGINT
            CHECK((notification_state='NOT_REQUESTED' AND notification_version IS NULL)
            OR (notification_state!='NOT_REQUESTED' AND notification_version IS NOT NULL AND notification_version>0))""")
    mark_migration(conn, NAME)

"""Local planning-only request, not a financial capability or payment."""
from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_funding_planning_intent_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_funding_requests)").fetchall()}
    if "planning_observation_digest" not in columns:
        conn.execute("ALTER TABLE growth_funding_requests ADD COLUMN planning_observation_digest TEXT")
    if "planning_handoff_digest" not in columns:
        conn.execute("ALTER TABLE growth_funding_requests ADD COLUMN planning_handoff_digest TEXT")
    if "request_kind" not in columns:
        conn.execute("""ALTER TABLE growth_funding_requests ADD COLUMN request_kind TEXT NOT NULL DEFAULT 'provider_validated'
            CHECK ((request_kind='provider_validated' AND planning_observation_digest IS NULL AND planning_handoff_digest IS NULL)
            OR (request_kind='planning_only' AND planning_observation_digest IS NOT NULL
                AND status IN ('created','expired','cancelled','failed') AND manual_provider_url IS NULL
                AND external_transaction_digest IS NULL AND evidence_digest IS NULL AND credited_at IS NULL
                AND ((confirmed_at IS NULL AND planning_handoff_digest IS NULL)
                    OR (confirmed_at IS NOT NULL AND planning_handoff_digest IS NOT NULL))))""")
    observations = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_direct_balance_observation)").fetchall()}
    if "credential_digest" not in observations:
        # Legacy snapshots retain their historical display but may not
        # authorize a local planning handoff after a credential rotation.
        conn.execute("ALTER TABLE growth_direct_balance_observation ADD COLUMN credential_digest TEXT CHECK(length(credential_digest)=64)")
    mark_migration(conn, NAME)

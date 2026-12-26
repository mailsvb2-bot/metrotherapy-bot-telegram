"""Bind new weekly provider evidence to the exact credential, never backfill."""
from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_budget_observation_identity_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_budget_weekly_observation)").fetchall()}
    if "credential_digest" not in columns:
        conn.execute("ALTER TABLE growth_budget_weekly_observation ADD COLUMN credential_digest TEXT")
    mark_migration(conn, NAME)

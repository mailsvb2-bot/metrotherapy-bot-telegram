from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_budget_limits_v3"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_limits (
        selector TEXT PRIMARY KEY, limit_minor BIGINT NOT NULL CHECK(limit_minor>0),
        changed_version BIGINT NOT NULL CHECK(changed_version>0))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_limits_history (
        version BIGINT PRIMARY KEY, selector TEXT NOT NULL, previous_limit_minor BIGINT,
        new_limit_minor BIGINT CHECK(new_limit_minor>0))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_scope_observation (
        id INTEGER PRIMARY KEY CHECK(id=1), account_digest TEXT NOT NULL, observed_at TEXT NOT NULL,
        evidence_digest TEXT NOT NULL, campaign_exposures_json TEXT NOT NULL)""")
    mark_migration(conn, NAME)

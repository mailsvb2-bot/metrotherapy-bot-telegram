from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_budget_reservations_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    # The canonical execution row owns claimed/unknown/verified/blocked.
    # This immutable admission receipt owns only the monetary envelope.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS growth_budget_reservations (
            request_id BIGINT PRIMARY KEY REFERENCES growth_apply_executions(request_id),
            provider TEXT NOT NULL,
            account_digest TEXT NOT NULL,
            scope TEXT NOT NULL CHECK(scope IN ('global','direct_only')),
            observed_day TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            reserved_at TEXT NOT NULL,
            month_spent_minor BIGINT NOT NULL CHECK(month_spent_minor >= 0),
            day_spent_minor BIGINT CHECK(day_spent_minor >= 0),
            month_required_minor BIGINT NOT NULL CHECK(month_required_minor >= 0),
            day_required_minor BIGINT CHECK(day_required_minor >= 0),
            weekly_gross_minor BIGINT NOT NULL CHECK(weekly_gross_minor >= 0),
            month_cap_minor BIGINT NOT NULL CHECK(month_cap_minor > 0),
            day_cap_minor BIGINT CHECK(day_cap_minor > 0),
            provider_evidence_digest TEXT NOT NULL,
            CHECK(month_required_minor <= month_cap_minor),
            CHECK(day_required_minor IS NULL OR day_required_minor <= day_cap_minor),
            CHECK((scope='global' AND day_spent_minor IS NOT NULL AND day_required_minor IS NOT NULL AND day_cap_minor IS NOT NULL)
               OR (scope='direct_only' AND day_spent_minor IS NULL AND day_required_minor IS NULL AND day_cap_minor IS NULL))
        )
    """)
    mark_migration(conn, NAME)

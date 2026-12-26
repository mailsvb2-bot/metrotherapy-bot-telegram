from __future__ import annotations

from datetime import datetime, timezone
import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_budget_weekly_v2"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_policy (
        id INTEGER PRIMARY KEY CHECK(id=1), weekly_limit_minor BIGINT NOT NULL CHECK(weekly_limit_minor>0),
        monthly_limit_minor BIGINT CHECK(monthly_limit_minor>0), currency TEXT NOT NULL CHECK(currency='RUB'),
        timezone TEXT NOT NULL CHECK(timezone='Europe/Moscow'), automatic_reallocation INTEGER NOT NULL CHECK(automatic_reallocation IN (0,1)),
        automatic_budget_increase INTEGER NOT NULL CHECK(automatic_budget_increase=0), emergency_stop INTEGER NOT NULL CHECK(emergency_stop IN (0,1)),
        version BIGINT NOT NULL CHECK(version>0))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_change_history (
        version BIGINT PRIMARY KEY, weekly_limit_minor BIGINT NOT NULL, emergency_stop INTEGER NOT NULL,
        actor_id BIGINT NOT NULL, changed_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_weekly_observation (
        id INTEGER PRIMARY KEY CHECK(id=1), account_digest TEXT NOT NULL, observed_at TEXT NOT NULL,
        week_start TEXT NOT NULL, confirmed_expenses_minor BIGINT NOT NULL CHECK(confirmed_expenses_minor>=0),
        active_commitments_minor BIGINT NOT NULL CHECK(active_commitments_minor>=0), evidence_digest TEXT NOT NULL,
        proposed_commitments_minor BIGINT CHECK(proposed_commitments_minor>=0))""")
    # Additive columns: historical receipts remain distinguishable (NULL, never
    # interpreted as weekly evidence), and outstanding legacy claims still block.
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(growth_budget_reservations)").fetchall()}
    for col, definition in (("policy_version", "BIGINT"), ("week_start", "TEXT"), ("week_spent_minor", "BIGINT"),
                            ("week_commitments_minor", "BIGINT"), ("week_required_minor", "BIGINT"), ("week_evidence_digest", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE growth_budget_reservations ADD COLUMN {col} {definition}")  # nosec B608 – internal fixed fields
    conn.execute("""INSERT INTO growth_budget_policy VALUES(1,500000,NULL,'RUB','Europe/Moscow',1,0,0,1)
                    ON CONFLICT(id) DO NOTHING""")
    conn.execute("""INSERT INTO growth_budget_change_history VALUES(1,500000,0,0,?)
                    ON CONFLICT(version) DO NOTHING""", (datetime.now(timezone.utc).isoformat(),))
    mark_migration(conn, NAME)

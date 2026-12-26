"""Last verified read-only Direct cabinet observation, not a balance owner."""
from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_direct_balance_observation_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_direct_balance_observation (
        account_digest TEXT PRIMARY KEY, provider_account_id BIGINT NOT NULL CHECK(provider_account_id>0),
        amount_minor BIGINT NOT NULL, currency TEXT NOT NULL CHECK(currency IN ('RUB','CHF','EUR','KZT','TRY','UAH','USD','BYN')),
        observed_at TEXT NOT NULL, observed_by BIGINT NOT NULL CHECK(observed_by>0),
        evidence_digest TEXT NOT NULL, identity_conflict INTEGER NOT NULL DEFAULT 0 CHECK(identity_conflict IN (0,1)))""")
    mark_migration(conn, NAME)

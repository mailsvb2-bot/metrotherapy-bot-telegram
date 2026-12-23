from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "yookassa_checkout_quotes_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS yookassa_checkout_quotes (
            intent_id TEXT PRIMARY KEY NOT NULL,
            user_id BIGINT NOT NULL CHECK (user_id > 0),
            package_id TEXT NOT NULL,
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            currency TEXT NOT NULL CHECK (currency = 'RUB'),
            source TEXT NOT NULL,
            gift_token_digest TEXT NOT NULL,
            provider_payment_id TEXT UNIQUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    mark_migration(conn, NAME)

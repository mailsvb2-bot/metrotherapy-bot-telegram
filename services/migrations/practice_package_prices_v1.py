from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "practice_package_prices_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS practice_package_price_history (
            package_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision > 0),
            old_rub INTEGER NOT NULL,
            old_xtr INTEGER NOT NULL,
            price_rub INTEGER NOT NULL CHECK (price_rub BETWEEN 1 AND 1000000),
            price_xtr INTEGER NOT NULL CHECK (price_xtr BETWEEN 1 AND 100000),
            changed_by BIGINT NOT NULL CHECK (changed_by > 0),
            changed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (package_id, revision)
        )
        """
    )
    mark_migration(conn, NAME)

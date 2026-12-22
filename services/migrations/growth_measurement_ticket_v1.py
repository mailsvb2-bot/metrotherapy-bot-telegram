from __future__ import annotations

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_measurement_ticket_v1"


def apply(conn) -> None:
    if migration_applied(conn, NAME):
        return
    # Short-lived, anonymous bearer capabilities. No user/account identity,
    # IP address, external advertising click ID or raw capability is stored.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS growth_measurement_tickets(
            token_hash TEXT PRIMARY KEY,
            platform TEXT NOT NULL CHECK(platform IN ('telegram','vk','max')),
            attribution_json TEXT NOT NULL,
            expires_at BIGINT NOT NULL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_growth_measurement_ticket_expiry ON growth_measurement_tickets(expires_at)")
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_conversion_outbox)").fetchall()}
    if "measurement_scope" not in columns:
        conn.execute("ALTER TABLE growth_conversion_outbox ADD COLUMN measurement_scope TEXT NOT NULL DEFAULT ''")
    mark_migration(conn, NAME)

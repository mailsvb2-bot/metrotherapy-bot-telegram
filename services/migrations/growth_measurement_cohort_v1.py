from __future__ import annotations

from services.migrations._helpers import mark_migration, migration_applied, table_exists

NAME = "growth_measurement_cohort_v1"


def apply(conn) -> None:
    if migration_applied(conn, NAME):
        return
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_conversion_outbox)").fetchall()}
    if "measurement_receipt" not in columns:
        conn.execute("ALTER TABLE growth_conversion_outbox ADD COLUMN measurement_receipt TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_growth_conversion_measurement_receipt ON growth_conversion_outbox(measurement_receipt,conversion_type) WHERE measurement_receipt<>''")
    if table_exists(conn, "events"):
        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(events)").fetchall()}
        if {"correlation_id", "name", "source"}.issubset(cols):
            conn.execute("CREATE INDEX IF NOT EXISTS idx_growth_measurement_events ON events(correlation_id,name,source)")
    mark_migration(conn, NAME)

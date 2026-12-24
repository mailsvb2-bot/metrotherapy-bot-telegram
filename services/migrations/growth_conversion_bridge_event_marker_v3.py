from __future__ import annotations

from services.migrations._helpers import mark_migration, migration_applied, table_exists

NAME = "growth_conversion_bridge_event_marker_v3"
COLUMN = "growth_conversion_processed"


def apply(conn) -> None:
    """A per-event durable projection marker; existing rows replay from pending.

    Never initialize it from the cursor: PostgreSQL sequence allocation order is
    not commit visibility order. Stable conversion keys make legacy replay safe.
    """
    if migration_applied(conn, NAME):
        return
    if not table_exists(conn, "events"):
        raise RuntimeError("events_schema_not_migrated")
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(events)").fetchall()}
    if COLUMN not in columns:
        conn.execute("ALTER TABLE events ADD COLUMN growth_conversion_processed INTEGER NOT NULL DEFAULT 0")
    # The pending predicate and canonical normalized name are also used by the
    # worker/read model. This indexes work without inventing a second queue.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_growth_conversion_pending_events "
                 "ON events(COALESCE(NULLIF(name,''),event,''),id) WHERE growth_conversion_processed=0")
    mark_migration(conn, NAME)

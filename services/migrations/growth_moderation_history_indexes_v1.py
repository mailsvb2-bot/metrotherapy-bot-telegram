from __future__ import annotations

import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_moderation_history_indexes_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    postgres = is_postgres_enabled()
    if postgres:
        previous = conn.execute("SELECT current_setting('lock_timeout') AS value").fetchone()["value"]
        conn.execute("SELECT set_config('lock_timeout', '5s', true)")
    # The keyset list scopes by the verified execution target and request ID;
    # the latest observation lookup uses the existing append-only audit owner.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_growth_apply_verified_target "
                 "ON growth_apply_executions(target_key, request_id DESC) WHERE status='verified'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_growth_apply_audit_request_event "
                 "ON growth_apply_audit(request_id, event_type, id DESC)")
    if postgres:
        conn.execute("SELECT set_config('lock_timeout', ?, true)", (previous,))
    mark_migration(conn, NAME)

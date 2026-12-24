from __future__ import annotations

import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied
from services.migrations.postgres_account_width_v1 import widen_postgres_reference_columns

NAME = "postgres_growth_identity_width_v1"

# All references to a Growth approval actor or request must use the same
# width as the canonical Telegram/PG BIGSERIAL identifiers. Existing
# confirmation/execution rows and their foreign keys remain untouched.
GROWTH_REFERENCES = {
    "growth_apply_requests": ("requested_by", "decided_by"),
    "growth_apply_audit": ("request_id", "actor_id"),
    "growth_apply_confirmations": ("request_id", "admin_id"),
    "growth_apply_executions": ("request_id", "executor_id"),
}


def apply(conn: sqlite3.Connection) -> None:
    if not is_postgres_enabled() or migration_applied(conn, NAME):
        return
    widen_postgres_reference_columns(conn, GROWTH_REFERENCES)
    mark_migration(conn, NAME)

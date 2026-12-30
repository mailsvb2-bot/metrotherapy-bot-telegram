from __future__ import annotations

import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied
from services.migrations.postgres_account_width_v1 import widen_postgres_reference_columns

NAME = "postgres_legacy_gift_identity_width_v1"

# Duration vouchers can refer to platform-scoped canonical accounts. Preserve
# historical rows (including ambiguous raw recipients) without remapping them.
GIFT_REFERENCES = {"gift_codes": ("created_by", "recipient_id", "claimed_by", "redeemed_by")}


def apply(conn: sqlite3.Connection) -> None:
    if not is_postgres_enabled() or migration_applied(conn, NAME):
        return
    widen_postgres_reference_columns(conn, GIFT_REFERENCES)
    mark_migration(conn, NAME)

from __future__ import annotations

import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied
from services.migrations.postgres_account_width_v1 import widen_postgres_reference_columns

NAME = "postgres_referral_identity_width_v1"

# Both endpoints refer to canonical accounts, including platform-scoped
# identities larger than signed int32. The original referral table predates
# these identities; keep its rows, key, reward flags and indexes intact.
REFERRAL_REFERENCES = {"referrals": ("referred_id", "referrer_id")}


def apply(conn: sqlite3.Connection) -> None:
    if not is_postgres_enabled() or migration_applied(conn, NAME):
        return
    widen_postgres_reference_columns(conn, REFERRAL_REFERENCES)
    mark_migration(conn, NAME)

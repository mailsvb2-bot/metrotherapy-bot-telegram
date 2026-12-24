from __future__ import annotations

import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied

NAME = "postgres_account_width_v1"

# These columns store the same canonical ID as accounts.account_id. The old
# user/chat ID migration did not include account references.
ACCOUNT_REFERENCES = {
    "account_audio_completions": ("account_id",),
    "account_audio_deliveries": ("account_id",),
    "account_audio_progress": ("account_id",),
    "account_channel_identities": ("account_id",),
    "account_merge_log": ("source_account_id", "target_account_id"),
    "user_channel_bridge_tokens": ("account_id", "consumed_account_id"),
}


def apply(conn: sqlite3.Connection) -> None:
    # SQLite INTEGER already stores signed 64-bit values. Do not write a
    # Postgres-only migration marker when initializing a SQLite database.
    if not is_postgres_enabled() or migration_applied(conn, NAME):
        return

    widen_postgres_reference_columns(conn, ACCOUNT_REFERENCES)
    mark_migration(conn, NAME)


def widen_postgres_reference_columns(conn: sqlite3.Connection, references: dict[str, tuple[str, ...]]) -> None:
    """Widen explicit repository-owned identifiers with a bounded schema lock.

    Call only from PostgreSQL migrations with a static table/column mapping.
    Any unexpected column type aborts the startup transaction and marker.
    """
    previous_lock_timeout = conn.execute("SELECT current_setting('lock_timeout') AS value").fetchone()["value"]
    conn.execute("SELECT set_config('lock_timeout', '5s', true)")
    for table, columns in references.items():
        rows = conn.execute(
            """SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name=?""".strip(),
            (table,),
        ).fetchall()
        types = {row["column_name"]: row["data_type"] for row in rows}
        clauses: list[str] = []
        for column in columns:
            kind = types.get(column)
            if kind not in {"smallint", "integer", "bigint"}:
                raise RuntimeError(f"Identity reference has unexpected schema: {table}.{column}")
            if kind != "bigint":
                clauses.append(f'ALTER COLUMN "{column}" TYPE BIGINT')
        if clauses:
            conn.execute(f'ALTER TABLE "{table}" ' + ", ".join(clauses))
    conn.execute("SELECT set_config('lock_timeout', ?, true)", (previous_lock_timeout,))

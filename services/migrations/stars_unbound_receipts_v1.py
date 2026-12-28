"""Reader-first Stars ownership migration. No invoice or provider authorization."""
from __future__ import annotations

import logging
import re
import sqlite3

from services.db.runtime import is_postgres_enabled
from services.migrations._helpers import mark_migration, migration_applied

NAME = "stars_unbound_receipts_v1"
MAX_TELEGRAM_PAYER = (1 << 52) - 1
_PAYMENTS = "payments"
_REFUNDS = "telegram_stars_refunds"
# Canonical current schema from schema/_parts/part_03.py and
# telegram_stars_refunds_v1. Refuse an unknown deployment shape rather than
# dropping any custom columns, constraints, indexes, views or triggers.
_PAYMENT_COLUMNS = (
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT", "INTEGER", 0, None, 1),
    ("user_id", "INTEGER", "INTEGER", 1, None, 0),
    ("telegram_charge_id", "TEXT NOT NULL UNIQUE", "TEXT", 1, None, 0),
    ("provider_charge_id", "TEXT", "TEXT", 0, None, 0),
    ("payload", "TEXT", "TEXT", 0, None, 0),
    ("amount", "INTEGER", "INTEGER", 0, None, 0),
    ("currency", "TEXT", "TEXT", 0, None, 0),
    ("created_at", "TEXT", "TEXT", 0, None, 0),
    ("decision_id", "TEXT", "TEXT", 0, None, 0),
    ("correlation_id", "TEXT", "TEXT", 0, None, 0),
    ("processing_status", "TEXT DEFAULT 'received'", "TEXT", 0, "'received'", 0),
    ("granted_at_utc", "TEXT", "TEXT", 0, None, 0),
    ("side_effects_done_at_utc", "TEXT", "TEXT", 0, None, 0),
    ("notified_at_utc", "TEXT", "TEXT", 0, None, 0),
    ("processing_error", "TEXT", "TEXT", 0, None, 0),
    ("provider_status", "TEXT", "TEXT", 0, None, 0),
    ("provider_event_id", "TEXT", "TEXT", 0, None, 0),
    ("provider_raw", "TEXT", "TEXT", 0, None, 0),
    ("reconciled_at", "TEXT", "TEXT", 0, None, 0),
    ("problem", "TEXT", "TEXT", 0, None, 0),
)
_REFUND_COLUMNS = (
    ("telegram_charge_id", "TEXT PRIMARY KEY", "TEXT", 0, None, 1),
    ("payment_user_id", "INTEGER", "INTEGER", 1, None, 0),
    ("beneficiary_user_id", "INTEGER", "INTEGER", 0, None, 0),
    ("package_id", "TEXT NOT NULL DEFAULT ''", "TEXT", 1, "''", 0),
    ("gift_token", "TEXT NOT NULL DEFAULT ''", "TEXT", 1, "''", 0),
    ("tokens_held", "INTEGER NOT NULL DEFAULT 0", "INTEGER", 1, "0", 0),
    ("status", "TEXT NOT NULL DEFAULT 'new'", "TEXT", 1, "'new'", 0),
    ("attempts", "INTEGER NOT NULL DEFAULT 0", "INTEGER", 1, "0", 0),
    ("requested_by", "INTEGER NOT NULL DEFAULT 0", "INTEGER", 1, "0", 0),
    ("last_error", "TEXT NOT NULL DEFAULT ''", "TEXT", 1, "''", 0),
    ("provider_refunded_at", "TEXT", "TEXT", 0, None, 0),
    ("completed_at", "TEXT", "TEXT", 0, None, 0),
    ("created_at", "TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP", "TEXT", 1, "CURRENT_TIMESTAMP", 0),
    ("updated_at", "TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP", "TEXT", 1, "CURRENT_TIMESTAMP", 0),
)
_INDEXES = {
    _PAYMENTS: {
        "idx_payments_provider_charge_id": "provider_charge_id",
        "idx_payments_provider_status": "provider_status",
        "idx_payments_problem": "problem",
        "idx_payments_processing_status": "processing_status",
    },
    _REFUNDS: {"idx_stars_refunds_status": "status"},
}


def _payer_check(*, sqlite: bool) -> str:
    integer = "typeof(telegram_payer_external_id)='integer' AND " if sqlite else ""
    return f"{integer}telegram_payer_external_id BETWEEN 1 AND {MAX_TELEGRAM_PAYER}"


def _payment_check(*, sqlite: bool) -> str:
    owner = "typeof(user_id)='integer' AND " if sqlite else ""
    return (
        "(telegram_payer_external_id IS NULL AND user_id IS NOT NULL "
        "AND stars_fulfillment_admitted_at_utc IS NULL) OR "
        f"(telegram_payer_external_id IS NOT NULL AND {_payer_check(sqlite=sqlite)} AND ("
        "(user_id IS NULL AND stars_fulfillment_admitted_at_utc IS NULL) OR "
        f"(user_id IS NOT NULL AND {owner}user_id>0 AND user_id<>telegram_payer_external_id "
        "AND stars_fulfillment_admitted_at_utc IS NOT NULL AND stars_fulfillment_admitted_at_utc<>'')))"
    )


def _refund_check(*, sqlite: bool) -> str:
    owner = "typeof(payment_user_id)='integer' AND " if sqlite else ""
    return (
        "(telegram_payer_external_id IS NULL AND payment_user_id IS NOT NULL) OR "
        f"(telegram_payer_external_id IS NOT NULL AND {_payer_check(sqlite=sqlite)} AND ("
        "(payment_user_id IS NULL AND beneficiary_user_id IS NULL AND package_id='' AND gift_token='' AND tokens_held=0) OR "
        f"(payment_user_id IS NOT NULL AND {owner}payment_user_id>0 "
        "AND payment_user_id<>telegram_payer_external_id)))"
    )


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_dependencies(conn: sqlite3.Connection) -> None:
    relation = re.compile(r"\b(?:payments|telegram_stars_refunds)\b", re.IGNORECASE)
    for name, kind, sql in conn.execute(
        "SELECT name,type,sql FROM sqlite_master WHERE type IN ('table','view','trigger')"
    ):
        if kind in {"view", "trigger"} and relation.search(str(sql or "")):
            raise RuntimeError("stars_migration_unknown_dependency")
        if kind == "table":
            for fk in conn.execute(f"PRAGMA foreign_key_list({_quote(name)})"):
                if name in {_PAYMENTS, _REFUNDS} or str(fk[2]).lower() in {_PAYMENTS, _REFUNDS}:
                    raise RuntimeError("stars_migration_unknown_foreign_key")


def _sqlite_shape(conn: sqlite3.Connection, table: str, columns: tuple) -> None:
    expected = {name: (typ, notnull, default, pk, 0) for name, _ddl, typ, notnull, default, pk in columns}
    actual = {
        str(row[1]): (str(row[2]).upper(), row[3], row[4], row[5], row[6])
        for row in conn.execute(f"PRAGMA table_xinfo({_quote(table)})")
    }
    source = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    ddl = str(source[0]) if source else ""
    unknown = re.search(
        r"\b(?:CHECK|COLLATE|REFERENCES|GENERATED|STRICT|CONFLICT|FOREIGN|DEFERRABLE)\b|\bWITHOUT\s+ROWID\b",
        ddl, re.IGNORECASE,
    )
    if actual != expected or unknown or ("AUTOINCREMENT" in ddl.upper()) != (table == _PAYMENTS):
        raise RuntimeError(f"stars_migration_unknown_table_shape:{table}")
    known = _INDEXES[table]
    seen = set()
    automatic = 0
    for _seq, name, unique, origin, partial in conn.execute(f"PRAGMA index_list({_quote(table)})"):
        if partial:
            raise RuntimeError(f"stars_migration_unknown_index:{table}")
        key = [(row[2], row[3], row[4]) for row in conn.execute(f"PRAGMA index_xinfo({_quote(name)})") if row[5]]
        if origin == "c" and name in known and not unique and key == [(known[name], 0, "BINARY")]:
            seen.add(name)
        elif origin == ("u" if table == _PAYMENTS else "pk") and unique and key == [("telegram_charge_id", 0, "BINARY")]:
            automatic += 1
        else:
            raise RuntimeError(f"stars_migration_unknown_index:{table}")
    if seen != set(known) or automatic != 1:
        raise RuntimeError(f"stars_migration_index_set:{table}")


def _sqlite_rebuild(conn: sqlite3.Connection, table: str, columns: tuple) -> None:
    tmp = table + "__stars_unbound_v1"
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (tmp,)).fetchone():
        raise RuntimeError("stars_migration_temporary_table_exists")
    sequence = None
    if table == _PAYMENTS:
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        sequence = row[0] if row else None
        highest = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]
        if highest is not None and (sequence is None or sequence < highest):
            raise RuntimeError("stars_migration_invalid_sequence")
    definitions = [f"{_quote(name)} {ddl}" for name, ddl, *_rest in columns]
    definitions.append("telegram_payer_external_id BIGINT")
    if table == _PAYMENTS:
        definitions.append("stars_fulfillment_admitted_at_utc TEXT")
        definitions.append(f"CONSTRAINT stars_payment_owner_v1 CHECK({_payment_check(sqlite=True)})")
    else:
        definitions.append(f"CONSTRAINT stars_refund_owner_v1 CHECK({_refund_check(sqlite=True)})")
    conn.execute(f"CREATE TABLE {_quote(tmp)}({', '.join(definitions)})")
    names = ", ".join(_quote(name) for name, *_rest in columns)
    conn.execute(f"INSERT INTO {_quote(tmp)}({names}) SELECT {names} FROM {_quote(table)}")
    exact = names + ", " + ", ".join(f"typeof({_quote(name)})" for name, *_rest in columns)
    if (
        conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0]
        != conn.execute(f"SELECT COUNT(*) FROM {_quote(tmp)}").fetchone()[0]
        or conn.execute(f"SELECT {exact} FROM {_quote(table)} EXCEPT SELECT {exact} FROM {_quote(tmp)} LIMIT 1").fetchone()
        or conn.execute(f"SELECT {exact} FROM {_quote(tmp)} EXCEPT SELECT {exact} FROM {_quote(table)} LIMIT 1").fetchone()
    ):
        raise RuntimeError("stars_migration_copy_mismatch")
    conn.execute(f"DROP TABLE {_quote(table)}")
    conn.execute(f"ALTER TABLE {_quote(tmp)} RENAME TO {_quote(table)}")
    for idx, col in _INDEXES[table].items():
        conn.execute(f"CREATE INDEX {_quote(idx)} ON {_quote(table)}({_quote(col)})")
    if table == _PAYMENTS:
        conn.execute("DELETE FROM sqlite_sequence WHERE name IN (?,?)", (table, tmp))
        if sequence is not None:
            conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (table, sequence))


def _sqlite_apply(conn: sqlite3.Connection) -> None:
    _sqlite_dependencies(conn)
    _sqlite_shape(conn, _PAYMENTS, _PAYMENT_COLUMNS)
    _sqlite_shape(conn, _REFUNDS, _REFUND_COLUMNS)
    _sqlite_rebuild(conn, _PAYMENTS, _PAYMENT_COLUMNS)
    _sqlite_rebuild(conn, _REFUNDS, _REFUND_COLUMNS)
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("stars_migration_foreign_key_check")
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise RuntimeError("stars_migration_integrity_check")


def _postgres_apply(conn: sqlite3.Connection) -> None:
    # Preserve all old rows/indexes in place; table locks prevent a concurrent
    # startup or charge writer from observing only half the owner contract.
    conn.execute("ALTER TABLE payments ADD COLUMN telegram_payer_external_id BIGINT")
    conn.execute("ALTER TABLE payments ADD COLUMN stars_fulfillment_admitted_at_utc TEXT")
    conn.execute("ALTER TABLE payments ALTER COLUMN user_id DROP NOT NULL")
    conn.execute(f"ALTER TABLE payments ADD CONSTRAINT stars_payment_owner_v1 CHECK({_payment_check(sqlite=False)})")
    conn.execute("ALTER TABLE telegram_stars_refunds ADD COLUMN telegram_payer_external_id BIGINT")
    conn.execute("ALTER TABLE telegram_stars_refunds ALTER COLUMN payment_user_id DROP NOT NULL")
    conn.execute(f"ALTER TABLE telegram_stars_refunds ADD CONSTRAINT stars_refund_owner_v1 CHECK({_refund_check(sqlite=False)})")


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("SAVEPOINT stars_unbound_receipts")
    try:
        if is_postgres_enabled():
            conn.execute("LOCK TABLE payments, telegram_stars_refunds IN ACCESS EXCLUSIVE MODE")
            if not migration_applied(conn, NAME):
                _postgres_apply(conn)
                mark_migration(conn, NAME)
        else:
            _sqlite_apply(conn)
            mark_migration(conn, NAME)
    except Exception:  # validator: allow-wide-except
        conn.execute("ROLLBACK TO SAVEPOINT stars_unbound_receipts")
        conn.execute("RELEASE SAVEPOINT stars_unbound_receipts")
        raise
    conn.execute("RELEASE SAVEPOINT stars_unbound_receipts")
    logging.getLogger(__name__).info("Migration applied: %s", NAME)

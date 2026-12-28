from __future__ import annotations

import sqlite3

import pytest

from services.db.schema._parts import part_03
from services.migrations import stars_unbound_receipts_v1 as migration
from services.migrations import telegram_stars_refunds_v1 as refund_schema


def _legacy_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    part_03.ensure(conn)
    refund_schema.apply(conn)
    conn.execute(
        "INSERT INTO payments(id,user_id,telegram_charge_id,provider_charge_id,payload,amount,currency,created_at,"
        "decision_id,correlation_id,processing_status,granted_at_utc,side_effects_done_at_utc,notified_at_utc,"
        "processing_error,provider_status,provider_event_id,provider_raw,reconciled_at,problem) "
        "VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (74101,"legacy-stars","provider","xtr:v1:synthetic",1500,"XTR","2025-01-01",
         "decision","correlation","side_effects_done","granted","done","notified","","succeeded",
         "legacy-stars","{}", "reconciled", ""),
    )
    conn.execute("INSERT INTO payments(id,user_id,telegram_charge_id) VALUES(999,74102,'deleted-high-id')")
    conn.execute("DELETE FROM payments WHERE id=999")
    conn.execute(
        "INSERT INTO telegram_stars_refunds(telegram_charge_id,payment_user_id,beneficiary_user_id,package_id,"
        "gift_token,tokens_held,status,attempts,requested_by,last_error,provider_refunded_at,completed_at) "
        "VALUES('legacy-stars',74101,74102,'practice_start_7','legacy-gift',7,'completed',2,3,'','first','second')"
    )
    conn.commit()
    return conn


def _old_rows(conn):
    return [dict(conn.execute(f"SELECT * FROM {table}").fetchone()) for table in ("payments","telegram_stars_refunds")]


def _marker(conn):
    return conn.execute("SELECT 1 FROM schema_migrations WHERE name=?", (migration.NAME,)).fetchone()


def test_stars_unbound_migration_copies_existing_values_and_preserves_sequence_indexes():
    with _legacy_conn() as conn:
        old = _old_rows(conn)
        indexes = {
            table: {tuple(row)[1:] for row in conn.execute(f"PRAGMA index_list({table})")}
            for table in ("payments","telegram_stars_refunds")
        }
        migration.apply(conn)
        assert _marker(conn)
        for actual, before in zip(_old_rows(conn), old):
            assert {k:actual[k] for k in before} == before
            assert actual["telegram_payer_external_id"] is None
        assert _old_rows(conn)[0]["stars_fulfillment_admitted_at_utc"] is None
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='payments'").fetchone()[0] == 999
        # The old schema owner remains compatible after migration.
        part_03.ensure(conn)
        refund_schema.apply(conn)
        migration.apply(conn)
        for table in indexes:
            assert {tuple(row)[1:] for row in conn.execute(f"PRAGMA index_list({table})")} == indexes[table]
        conn.execute("INSERT INTO payments(user_id,telegram_charge_id) VALUES(74101,'old-writer-after-migration')")
        assert conn.execute("SELECT id FROM payments WHERE telegram_charge_id='old-writer-after-migration'").fetchone()[0] == 1000
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_stars_unbound_migration_enforces_explicit_null_and_payer_constraints():
    with _legacy_conn() as conn:
        migration.apply(conn)
        for owner,payer,admitted in [
            (None,None,None), (None,0,None), (None,4.2,None), (None,1<<52,None),
            (None,74101,"not-admitted"), (74101,74101,"same"), (74102,74101,None),
            (74102,74101,""), (74102,None,"legacy-cannot-have-admission"),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO payments(user_id,telegram_charge_id,telegram_payer_external_id,"
                    "stars_fulfillment_admitted_at_utc) VALUES(?,'invalid',?,?)", (owner,payer,admitted),
                )
        conn.execute("INSERT INTO payments(user_id,telegram_charge_id,telegram_payer_external_id) VALUES(NULL,'raw',74101)")
        conn.execute(
            "INSERT INTO payments(user_id,telegram_charge_id,telegram_payer_external_id,stars_fulfillment_admitted_at_utc)"
            " VALUES(74102,'admitted',74101,'utc')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO payments(user_id,telegram_charge_id) VALUES(74102,'raw')")
        for raw, beneficiary, package, gift, tokens in [
            (None,None,"","",0),(0,None,"","",0),(74101,74102,"","",0),
            (74101,None,"practice_start_7","",0),(74101,None,"","gift",0),(74101,None,"","",1),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO telegram_stars_refunds(telegram_charge_id,payment_user_id,telegram_payer_external_id,"
                    "beneficiary_user_id,package_id,gift_token,tokens_held) VALUES('invalid',NULL,?,?,?,?,?)",
                    (raw,beneficiary,package,gift,tokens),
                )
        conn.execute(
            "INSERT INTO telegram_stars_refunds(telegram_charge_id,payment_user_id,telegram_payer_external_id)"
            " VALUES('raw',NULL,74101)"
        )
        conn.execute(
            "INSERT INTO telegram_stars_refunds(telegram_charge_id,payment_user_id,telegram_payer_external_id)"
            " VALUES('admitted',74102,74101)"
        )


def test_stars_unbound_migration_rolls_back_both_tables_after_second_copy_failure(monkeypatch):
    with _legacy_conn() as conn:
        old = _old_rows(conn)
        rebuild = migration._sqlite_rebuild

        def fail_second(db, table, columns):
            if table == "telegram_stars_refunds":
                raise RuntimeError("synthetic-second-table-failure")
            return rebuild(db,table,columns)

        monkeypatch.setattr(migration,"_sqlite_rebuild",fail_second)
        with pytest.raises(RuntimeError, match="synthetic-second"):
            migration.apply(conn)
        assert _old_rows(conn) == old
        assert not _marker(conn)
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='payments'").fetchone()[0] == 999
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE '%__stars_unbound_v1'").fetchone()
        monkeypatch.setattr(migration,"_sqlite_rebuild",rebuild)
        migration.apply(conn)
        assert _marker(conn)


@pytest.mark.parametrize("unknown", [
    "ALTER TABLE payments ADD COLUMN extra TEXT",
    "CREATE INDEX extra_payment_index ON payments(currency)",
    "CREATE VIEW extra_payment_view AS SELECT id FROM payments",
    "CREATE TRIGGER extra_payment_trigger AFTER INSERT ON payments BEGIN SELECT NEW.id; END",
    "CREATE TABLE extra_payment_fk(id INTEGER REFERENCES payments(id))",
])
def test_stars_unbound_migration_refuses_unknown_deployment_shape(unknown):
    with _legacy_conn() as conn:
        conn.execute(unknown)
        conn.commit()
        old = _old_rows(conn)
        with pytest.raises(RuntimeError, match="stars_migration_unknown"):
            migration.apply(conn)
        assert _old_rows(conn) == old
        assert not _marker(conn)

def test_stars_unbound_migration_on_fresh_empty_legacy_tables():
    with sqlite3.connect(":memory:") as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        part_03.ensure(conn)
        refund_schema.apply(conn)
        migration.apply(conn)
        assert _marker(conn)
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_stars_refunds").fetchone()[0] == 0
        conn.execute("INSERT INTO payments(user_id,telegram_charge_id) VALUES(74201,'first')")
        assert conn.execute("SELECT id FROM payments").fetchone()[0] == 1

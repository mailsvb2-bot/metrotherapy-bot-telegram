from __future__ import annotations

from services.db.core import translate_sql_for_postgres
from services.migrations.postgres_identity_bigint_v1 import _IDENTITY_COLUMN


def test_postgres_ddl_promotes_telegram_identity_columns_to_bigint() -> None:
    translated = translate_sql_for_postgres(
        """
        CREATE TABLE sample(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER PRIMARY KEY,
            buyer_user_id INTEGER NOT NULL,
            recipient_user_id INT,
            chat_id INTEGER,
            requested_by INTEGER,
            amount INTEGER
        )
        """
    )

    assert "id BIGSERIAL PRIMARY KEY" in translated
    assert "user_id BIGINT PRIMARY KEY" in translated
    assert "buyer_user_id BIGINT NOT NULL" in translated
    assert "recipient_user_id BIGINT" in translated
    assert "chat_id BIGINT" in translated
    assert "requested_by BIGINT" in translated
    assert "amount INTEGER" in translated


def test_identity_migration_column_filter_is_narrow() -> None:
    assert _IDENTITY_COLUMN.fullmatch("user_id")
    assert _IDENTITY_COLUMN.fullmatch("buyer_user_id")
    assert _IDENTITY_COLUMN.fullmatch("telegram_chat_id")
    assert _IDENTITY_COLUMN.fullmatch("admin_id")
    assert _IDENTITY_COLUMN.fullmatch("requested_by")
    assert not _IDENTITY_COLUMN.fullmatch("payment_id")
    assert not _IDENTITY_COLUMN.fullmatch("amount")


def test_account_width_migration_never_runs_postgres_ddl_on_sqlite(monkeypatch) -> None:
    from services.migrations import postgres_account_width_v1 as migration

    monkeypatch.setattr(migration, "is_postgres_enabled", lambda: False)
    migration.apply(object())  # type: ignore[arg-type]


def test_account_width_migration_only_widens_existing_narrow_references(monkeypatch) -> None:
    from services.migrations import postgres_account_width_v1 as migration

    statements = []
    marked = set()

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchone(self):
            return self.rows[0]

        def fetchall(self):
            return self.rows

    class Conn:
        def execute(self, sql, params=()):
            statements.append((sql, params))
            if "current_setting(" in sql:
                return Result([{"value": "0"}])
            if "information_schema.columns" in sql:
                return Result([
                    {"column_name": name, "data_type": "integer" if name == "account_id" else "bigint"}
                    for name in migration.ACCOUNT_REFERENCES[params[0]]
                ] + [{"column_name": "audio_no", "data_type": "integer"}])
            return Result([])

    monkeypatch.setattr(migration, "is_postgres_enabled", lambda: True)
    monkeypatch.setattr(migration, "migration_applied", lambda _conn, name: name in marked)
    monkeypatch.setattr(migration, "mark_migration", lambda _conn, name: marked.add(name))
    conn = Conn()
    migration.apply(conn)  # type: ignore[arg-type]
    actual = [sql for sql, _ in statements if sql.startswith("ALTER TABLE")]
    expected = [
        f'ALTER TABLE "{table}" ALTER COLUMN "account_id" TYPE BIGINT'
        for table, columns in migration.ACCOUNT_REFERENCES.items()
        if "account_id" in columns
    ]
    assert actual == expected
    assert ("SELECT set_config('lock_timeout', ?, true)", ("0",)) in statements
    statements.clear()
    migration.apply(conn)  # type: ignore[arg-type]
    assert statements == []


def test_growth_width_migration_widens_only_canonical_actor_and_request_references(monkeypatch) -> None:
    from services.migrations import postgres_growth_identity_width_v1 as migration

    migration.apply(object())  # SQLite no-op, even when application schema has been initialized.
    marked, statements = set(), []
    monkeypatch.setattr(migration, "is_postgres_enabled", lambda: True)
    monkeypatch.setattr(migration, "migration_applied", lambda _conn, name: name in marked)
    monkeypatch.setattr(migration, "mark_migration", lambda _conn, name: marked.add(name))

    class Conn:
        def execute(self, sql, params=()):
            statements.append((sql, params))
            if "current_setting(" in sql:
                return type("Result", (), {"fetchone": lambda _: {"value": "0"}})()
            if "information_schema.columns" in sql:
                cols = migration.GROWTH_REFERENCES[params[0]]
                rows = [{"column_name": key, "data_type": "bigint" if key in ("requested_by", "admin_id", "executor_id")
                         or params[0] == "growth_apply_executions" else "integer"} for key in cols]
                rows.append({"column_name": "dispatch_allowed", "data_type": "integer"})
                return type("Result", (), {"fetchall": lambda _: rows})()
            return None

    conn = Conn()
    migration.apply(conn)  # type: ignore[arg-type]
    assert [sql for sql, _ in statements if sql.startswith("ALTER TABLE")] == [
        'ALTER TABLE "growth_apply_requests" ALTER COLUMN "decided_by" TYPE BIGINT',
        'ALTER TABLE "growth_apply_audit" ALTER COLUMN "request_id" TYPE BIGINT, ALTER COLUMN "actor_id" TYPE BIGINT',
        'ALTER TABLE "growth_apply_confirmations" ALTER COLUMN "request_id" TYPE BIGINT',
    ]
    assert ("SELECT set_config('lock_timeout', ?, true)", ("0",)) in statements
    assert marked == {migration.NAME}
    statements.clear()
    migration.apply(conn)  # type: ignore[arg-type]
    assert statements == []


def test_referral_width_migration_is_postgres_only_and_idempotent(monkeypatch) -> None:
    from services.migrations import postgres_referral_identity_width_v1 as migration

    migration.apply(object())  # SQLite INTEGER is already 64-bit.
    marked, calls = set(), []
    monkeypatch.setattr(migration, "is_postgres_enabled", lambda: True)
    monkeypatch.setattr(migration, "migration_applied", lambda _conn, name: name in marked)
    monkeypatch.setattr(migration, "mark_migration", lambda _conn, name: marked.add(name))
    monkeypatch.setattr(migration, "widen_postgres_reference_columns", lambda conn, refs: calls.append((conn, refs)))
    conn = object()
    migration.apply(conn)  # type: ignore[arg-type]
    migration.apply(conn)  # type: ignore[arg-type]
    assert calls == [(conn, {"referrals": ("referred_id", "referrer_id")})]
    assert marked == {migration.NAME}



def test_legacy_gift_identity_width_migration_is_postgres_only_and_idempotent(monkeypatch) -> None:
    from services.migrations import postgres_legacy_gift_identity_width_v1 as migration

    migration.apply(object())  # SQLite INTEGER is already 64-bit.
    marked, calls = set(), []
    monkeypatch.setattr(migration, "is_postgres_enabled", lambda: True)
    monkeypatch.setattr(migration, "migration_applied", lambda _conn, name: name in marked)
    monkeypatch.setattr(migration, "mark_migration", lambda _conn, name: marked.add(name))
    monkeypatch.setattr(migration, "widen_postgres_reference_columns", lambda conn, refs: calls.append((conn, refs)))
    conn = object()
    migration.apply(conn)  # type: ignore[arg-type]
    migration.apply(conn)  # type: ignore[arg-type]
    assert calls == [(conn, {"gift_codes": ("created_by", "recipient_id", "claimed_by", "redeemed_by")})]
    assert marked == {migration.NAME}

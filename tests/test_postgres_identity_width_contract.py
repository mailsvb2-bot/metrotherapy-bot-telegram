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

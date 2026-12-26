from __future__ import annotations

import sqlite3
from pathlib import Path

from services import growth_conversion_hub
from services.migrations.growth_measurement_cohort_v1 import apply as apply_measurement_cohort
from services.migrations.growth_measurement_ticket_v1 import apply as apply_measurement_ticket


class _DbCtx:
    def __init__(self, path: Path):
        self.path = path
        self.conn: sqlite3.Connection | None = None

    def __enter__(self):
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        assert self.conn is not None
        if exc_type is None:
            self.conn.commit()
        self.conn.close()
        return False


def test_conversion_hub_report_degrades_without_breaking_admin_callback(tmp_path, monkeypatch):
    path = tmp_path / "missing_conversion_schema.db"
    monkeypatch.setattr(growth_conversion_hub, "db", lambda: _DbCtx(path))

    text = growth_conversion_hub.build_conversion_hub_report("today")

    assert "Conversion Hub" in text
    assert "DEGRADED" in text
    assert "schema_not_migrated" in text
    assert "dispatch_allowed=False" in text


def test_conversion_report_reads_only_local_aggregates(tmp_path, monkeypatch):
    from services.migrations.growth_conversion_outbox_v1 import apply

    path = tmp_path / "aggregate_conversions.db"
    with _DbCtx(path) as conn:
        apply(conn)
        apply_measurement_ticket(conn)
        apply_measurement_cohort(conn)
        conn.executemany(
            """INSERT INTO growth_conversion_outbox(
                conversion_type, user_id, amount_minor, external_event_id, idempotency_key,
                status, dispatch_allowed
            ) VALUES('payment_success', 123456789, 98765432, 'private-provider-ref', ?, ?, ?)""",
            [("preview", "planned", 0), ("not-preview", "sent", 0), ("unexpected", "planned", 1)],
        )

    sensitive = {"user_id", "amount_minor", "external_event_id", "payload_json", "attribution_json", "idempotency_key"}

    class _AggregateDbCtx(_DbCtx):
        def __enter__(self):
            conn = super().__enter__()

            def authorize(action, table, column, _db, _source):
                if action == sqlite3.SQLITE_READ and table == "growth_conversion_outbox" and column in sensitive:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            return conn

    monkeypatch.setattr(growth_conversion_hub, "db", lambda: _AggregateDbCtx(path))
    text = growth_conversion_hub.build_conversion_hub_report("all")
    assert "Всего подготовлено локально: 1" in text
    assert "Payment success: 1" in text
    assert "Подготовленные строки — диагностика, не покупки" in text
    assert "Доказательства платежей недоступны; не считать нулём" in text
    assert "не отправляются в рекламные кабинеты" in text
    assert "dispatch_allowed=False" in text
    assert all(value not in text for value in ("123456789", "98765432", "private-provider-ref"))



def test_today_report_accepts_legacy_space_and_iso_utc_timestamps(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from services.migrations.growth_conversion_outbox_v1 import apply
    path = tmp_path / "today_conversions.db"
    today = datetime.now(timezone.utc).date().isoformat()
    with _DbCtx(path) as conn:
        apply(conn)
        apply_measurement_ticket(conn)
        apply_measurement_cohort(conn)
        for key, stamp in (("space", today+" 00:01:00"), ("iso", today+"T00:02:00+00:00"), ("old","2000-01-01 09:00:00")):
            conn.execute("INSERT INTO growth_conversion_outbox(conversion_type,source_platform,idempotency_key,created_at) VALUES('payment_success','yookassa',?,?)", (key,stamp))
    monkeypatch.setattr(growth_conversion_hub, "db", lambda: _DbCtx(path))
    assert growth_conversion_hub.conversion_hub_snapshot("today")["counts"] == {"payment_success":2}

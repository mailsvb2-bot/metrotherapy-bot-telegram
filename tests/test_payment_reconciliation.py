from __future__ import annotations

import sqlite3

from services.payments import reconciliation


class _Tx:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        return False


class _DbCtx:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        self.conn.close()
        return False


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            telegram_charge_id TEXT NOT NULL UNIQUE,
            provider_charge_id TEXT,
            payload TEXT,
            amount INTEGER,
            currency TEXT,
            created_at TEXT,
            provider_status TEXT,
            provider_event_id TEXT,
            provider_raw TEXT,
            reconciled_at TEXT,
            problem TEXT,
            processing_status TEXT DEFAULT 'received',
            granted_at_utc TEXT,
            side_effects_done_at_utc TEXT,
            notified_at_utc TEXT,
            processing_error TEXT,
            telegram_payer_external_id BIGINT
        )
        """
    )
    conn.commit()


def _connect(path):
    conn = sqlite3.connect(path)
    _ensure_schema(conn)
    return conn


def test_yookassa_reconciliation_is_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "payments.db"

    def fake_db():
        return _DbCtx(_connect(db_path))

    monkeypatch.setattr(reconciliation, "db", fake_db)
    monkeypatch.setattr(reconciliation, "tx", lambda conn: _Tx(conn))

    payload = {
        "event": "payment.succeeded",
        "object": {
            "id": "provider-1",
            "status": "succeeded",
            "amount": {"value": "990.00", "currency": "RUB"},
            "metadata": {"external_user_id": "123", "kind": "subscription"},
        },
    }

    first = reconciliation.record_yookassa_webhook(payload)
    second = reconciliation.record_yookassa_webhook(payload)

    assert first.ok is True
    assert first.inserted is True
    assert first.processing_status == "provider_succeeded"
    assert first.side_effects_done is True
    assert second.ok is True
    assert second.inserted is False
    assert second.processing_status == "provider_succeeded"
    assert second.side_effects_done is True


def test_yookassa_reconciliation_marks_missing_user(tmp_path, monkeypatch):
    db_path = tmp_path / "payments.db"

    def fake_db():
        return _DbCtx(_connect(db_path))

    monkeypatch.setattr(reconciliation, "db", fake_db)
    monkeypatch.setattr(reconciliation, "tx", lambda conn: _Tx(conn))

    result = reconciliation.record_yookassa_webhook({
        "event": "payment.waiting_for_capture",
        "object": {"id": "provider-2", "status": "waiting_for_capture"},
    })

    assert result.ok is True
    assert result.problem == "missing_user_id"
    assert result.processing_status == "action_required"
    assert result.side_effects_done is False
    rows = reconciliation.payment_problem_summary()
    assert rows
    assert rows[0]["problem"] == "missing_user_id"
    assert rows[0]["processing_status"] == "action_required"


def test_payment_problem_scope_filters_before_limit(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "payment-scopes.db"

    def fake_db():
        return _DbCtx(_connect(db_path))

    monkeypatch.setattr(reconciliation, "db", fake_db)
    with fake_db() as conn:
        for uid, charge in [
            (123, "real-old"),
            (-910_000_001, "synthetic-newer"),
            (-910_000_002, "synthetic-newest"),
        ]:
            conn.execute(
                "INSERT INTO payments (user_id,telegram_charge_id,provider_status,problem) "
                "VALUES (?,?,?,?)",
                (uid, charge, "succeeded", "needs_attention"),
            )

    # Synthetic rows are newer than the real row. A Python-side filter after
    # LIMIT would silently lose the real incident.
    real = reconciliation.payment_problem_summary(limit=1, account_scope="real")
    synthetic = reconciliation.payment_problem_summary(limit=1, account_scope="synthetic")
    all_rows = reconciliation.payment_problem_summary(limit=3)

    assert len(real) == 1 and real[0]["user_id"] == 123
    assert len(synthetic) == 1 and -999_999_999 <= synthetic[0]["user_id"] <= -900_000_000
    assert len(all_rows) == 3


def test_payment_problem_scope_rejects_unknown_filter() -> None:
    import pytest

    with pytest.raises(ValueError, match="account_scope"):
        reconciliation.payment_problem_summary(account_scope="unknown")

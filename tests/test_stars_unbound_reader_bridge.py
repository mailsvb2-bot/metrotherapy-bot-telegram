from __future__ import annotations

import csv
import io
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from services import admin_growth_ops, admin_money_clients, admin_payment_path, admin_payment_report
from services.payments import reconciliation, telegram_stars, telegram_stars_refunds


@pytest.fixture
def future_nullable_payment_snapshot(monkeypatch):
    """Read-only bridge fixture, not a production schema migration.

    SQLite snapshot models the later nullable owner shape. Actual PostgreSQL
    and complete migration/old-runtime rollback are separate release gates.
    """
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, telegram_charge_id TEXT UNIQUE,
                provider_charge_id TEXT, payload TEXT, amount INTEGER, currency TEXT, created_at TEXT,
                provider_status TEXT, provider_event_id TEXT, provider_raw TEXT, reconciled_at TEXT,
                problem TEXT, processing_status TEXT, processing_error TEXT, granted_at_utc TEXT,
                side_effects_done_at_utc TEXT, decision_id TEXT, correlation_id TEXT,
                telegram_payer_external_id BIGINT, stars_fulfillment_admitted_at_utc TEXT
            );
            CREATE TABLE telegram_stars_refunds(
                telegram_charge_id TEXT PRIMARY KEY, payment_user_id INTEGER, beneficiary_user_id INTEGER,
                status TEXT, provider_refunded_at TEXT, last_error TEXT, updated_at TEXT
            );
            CREATE TABLE users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, joined_at TEXT);
            CREATE TABLE subscriptions(user_id INTEGER PRIMARY KEY, scope TEXT, plan_type TEXT, status TEXT,
                used_morning INTEGER, used_evening INTEGER,total_morning INTEGER,total_evening INTEGER,
                started_at TEXT,paid_at TEXT);
            CREATE TABLE events(id INTEGER PRIMARY KEY,user_id INTEGER,name TEXT,meta TEXT,created_at TEXT);
            """
        )
        today = datetime.now(timezone.utc).isoformat()
        # A real bound row, unresolved unbound captured receipt and completed
        # unbound refund. Encoded private payload must never appear in reports.
        conn.executemany(
            "INSERT INTO payments(user_id,telegram_charge_id,payload,amount,currency,created_at,provider_status,"
            "processing_status,problem,telegram_payer_external_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (74101,"bound-charge","xtr:v1:bound",1500,"XTR",today,"succeeded","action_required","review",None),
                (None,"unbound-charge","private-gift-token",99999,"XTR",today,"succeeded","action_required","review",74102),
                (None,"unbound-refunded","private-raw-payer",88888,"XTR",today,"refunded","refunded","",74103),
            ],
        )
        conn.execute("INSERT INTO users VALUES(74101,'bound','Bound',?)", (today,))
        conn.execute("INSERT INTO telegram_stars_refunds VALUES('unbound-charge',NULL,NULL,'prepared',NULL,NULL,NULL)")
        conn.commit()

        @contextmanager
        def isolated_db():
            yield conn

        @contextmanager
        def isolated_tx(_conn):
            with _conn:
                yield

        for module in (admin_growth_ops, admin_money_clients, admin_payment_path,
                       reconciliation, telegram_stars, telegram_stars_refunds):
            monkeypatch.setattr(module, "db", isolated_db)
        # Report projection tests retain actual SQL, with the independent
        # economics owner stubbed only because this small fixture lacks its
        # unrelated gift/token/lot schema. Full suite covers it separately.
        from services import db as db_package
        from services import growth_unit_economics
        monkeypatch.setattr(db_package, "db", isolated_db)
        monkeypatch.setattr(growth_unit_economics, "read_commercial_economics_in_conn", lambda *_a, **_kw: {})
        monkeypatch.setattr(admin_payment_report, "consultation_requests_summary", lambda **_kw: [])
        monkeypatch.setattr(telegram_stars, "tx", isolated_tx)
        monkeypatch.setattr(telegram_stars_refunds, "tx", isolated_tx)
        yield conn


@pytest.mark.parametrize("period", ["all", "today"])
def test_unbound_receipts_are_absent_from_customer_money_and_path_lists(
    future_nullable_payment_snapshot, period,
):
    money = admin_money_clients.money_period_summary(period, limit=1)
    assert money["count"] == 1 and money["paid_users"] == 1 and money["problems"] == 1
    assert [row["user_id"] for row in money["rows"]] == [74101]
    csv_rows = list(csv.DictReader(io.StringIO(admin_growth_ops.money_csv(period, limit=1))))
    assert [row["user_id"] for row in csv_rows] == ["74101"]
    path = admin_payment_path.payment_path_report(period, limit=1)
    assert path["count"] == 1 and [row["user_id"] for row in path["rows"]] == [74101]
    assert admin_money_clients.payment_client_card(2) == {
        "ok": False, "payment_id": 2, "reason": "payment_not_found",
    }


def test_unbound_receipt_has_separate_operator_queue_without_raw_payload(future_nullable_payment_snapshot):
    assert [row["user_id"] for row in reconciliation.payment_problem_summary(limit=1)] == [74101]
    assert [row["user_id"] for row in reconciliation.payment_problem_summary(limit=1,account_scope="real")] == [74101]
    assert reconciliation.payment_problem_summary(user_id=0) == []
    assert reconciliation.payment_problem_summary(user_id=74101)[0]["user_id"] == 74101
    rows = reconciliation.unbound_payment_problem_summary(limit=1)
    assert len(rows) == 1 and rows[0]["telegram_charge_id"] == "unbound-charge"
    assert not ({"user_id","payload","provider_raw"} & rows[0].keys())
    global_report = admin_payment_report.build_admin_payment_report(limit=1)
    assert [row["user_id"] for row in global_report.payment_problems] == [74101]
    assert global_report.unbound_payment_problems == tuple(rows)
    per_user = admin_payment_report.build_admin_payment_report(limit=1,user_id=74101)
    assert not per_user.unbound_payment_problems
    rendered = admin_payment_report.render_admin_payment_report_text(global_report)
    assert "unbound-charge" in rendered and "private-gift-token" not in rendered
    assert "unbound-refunded" not in rendered


def test_stars_reader_and_legacy_refund_do_not_convert_null_owner_to_zero_or_mutate(
    future_nullable_payment_snapshot,
):
    conn = future_nullable_payment_snapshot
    with pytest.raises(telegram_stars.StarsPaymentError, match="stars_payment_payer_invalid"):
        telegram_stars._record_received_payment_fact(
            user_id=0,charge_id="unbound-charge",provider_charge_id="",payload="private-gift-token",
            amount=99999,currency="XTR",
        )
    with pytest.raises(telegram_stars.StarsPaymentError, match="stars_payment_payer_conflict"):
        telegram_stars._record_received_payment_fact(
            user_id=74103,charge_id="unbound-charge",provider_charge_id="",payload="private-gift-token",
            amount=99999,currency="XTR",
        )
    result = telegram_stars._record_received_payment_fact(
        user_id=74102,charge_id="unbound-charge",provider_charge_id="",payload="private-gift-token",
        amount=99999,currency="XTR",
    )
    assert result == "prepared"
    for operation in (lambda: telegram_stars_refunds.preview_stars_refund("unbound-charge"),
                      lambda: telegram_stars_refunds.cancel_prepared_stars_refund("unbound-charge",error="synthetic"),
                      lambda: telegram_stars_refunds.mark_stars_refund_provider_succeeded("unbound-charge", attempt=1),
                      lambda: telegram_stars_refunds.complete_stars_refund("unbound-charge")):
        with pytest.raises(telegram_stars_refunds.StarsRefundError, match="stars_refund_provider_payer_conflict"):
            operation()
    row = conn.execute("SELECT user_id,processing_status FROM payments WHERE telegram_charge_id='unbound-charge'").fetchone()
    assert tuple(row) == (None,"action_required")
    refund = conn.execute("SELECT payment_user_id,status FROM telegram_stars_refunds WHERE telegram_charge_id='unbound-charge'").fetchone()
    assert tuple(refund) == (None,"prepared")

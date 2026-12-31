from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest

from services.migrations.sales_desk_v5 import apply as apply_sales_desk_migration
from services.migrations.sales_desk_revenue_v6 import apply as apply_sales_revenue_migration


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT,
            created_at TEXT,
            meta TEXT,
            payload TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            amount INTEGER,
            currency TEXT,
            provider_status TEXT,
            created_at TEXT
        )
        """
    )
    apply_sales_desk_migration(conn)
    apply_sales_revenue_migration(conn)
    conn.commit()
    return conn


def _patch_db(monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection) -> None:
    import services.sales_desk_repository as repository
    import services.sales_desk_sync as sync

    @contextmanager
    def fake_db():
        yield conn

    monkeypatch.setattr(repository, "db", fake_db)
    monkeypatch.setattr(sync, "db", fake_db)


def test_legacy_payment_without_fulfillment_schema_does_not_promote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.sales_desk as sales_desk

    conn = _connection()
    _patch_db(monkeypatch, conn)
    conn.execute(
        "INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)",
        (101, "anna", "Анна"),
    )
    conn.execute(
        """
        INSERT INTO events(user_id, name, created_at, meta, payload)
        VALUES(?,?,?,?,?)
        """.strip(),
        (
            101,
            "sub_menu_open",
            "2026-07-14T10:00:00+00:00",
            '{"source":"tgads","campaign":"summer"}',
            "{}",
        ),
    )
    conn.commit()

    result = sales_desk.sync_sales_leads()
    assert result["inserted"] == 1
    lead = sales_desk.sales_desk_snapshot(sync=False)["leads"][0]
    assert lead["stage"] == "qualified"
    assert lead["source"] == "unknown"
    assert not lead["campaign"]
    assert lead["display_name"] == "Анна (@anna)"

    conn.execute(
        """
        INSERT INTO payments(
            user_id, amount, currency, provider_status, created_at
        ) VALUES(?,?,?,?,?)
        """.strip(),
        (101, 12900, "RUB", "succeeded", "2026-07-14T11:00:00+00:00"),
    )
    conn.commit()

    sales_desk.sync_sales_leads()
    after = sales_desk.get_lead(int(lead["id"]))
    assert after["stage"] == "qualified"
    assert after["revenue_minor"] is None
    assert after["revenue_by_currency"] == {}
    assert after["revenue_evidence_complete"] is False
    assert not any(item["event_type"] == "stage_auto_advanced" for item in after["audit"])


def test_assignment_stage_follow_up_and_notes_are_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.sales_desk as sales_desk

    conn = _connection()
    _patch_db(monkeypatch, conn)
    conn.execute(
        "INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)",
        (202, "ivan", "Иван"),
    )
    conn.execute(
        """
        INSERT INTO events(user_id, name, created_at, meta, payload)
        VALUES(?,?,?,?,?)
        """.strip(),
        (202, "funnel_start_command", "2026-07-14T10:00:00+00:00", "{}", "{}"),
    )
    conn.commit()
    sales_desk.sync_sales_leads()
    lead_id = int(sales_desk.sales_desk_snapshot(sync=False)["leads"][0]["id"])

    claimed = sales_desk.claim_lead(lead_id=lead_id, actor_id=9001)
    assert claimed["assigned_to"] == 9001

    contacted = sales_desk.set_lead_stage(
        lead_id=lead_id,
        target_stage="contacted",
        actor_id=9001,
    )
    assert contacted["stage"] == "contacted"
    assert contacted["stage_source"] == "manual"

    scheduled = sales_desk.set_next_contact(
        lead_id=lead_id,
        days=3,
        actor_id=9001,
    )
    assert scheduled["next_contact_at"] is not None

    noted = sales_desk.add_note(
        lead_id=lead_id,
        actor_id=9001,
        note_text="Перезвонить после работы",
    )
    assert noted["notes"][0]["note_text"] == "Перезвонить после работы"
    event_types = {item["event_type"] for item in noted["audit"]}
    assert {
        "lead_assigned",
        "stage_changed",
        "follow_up_changed",
        "note_added",
    }.issubset(event_types)

    with pytest.raises(
        PermissionError,
        match="sales_lead_owned_by_another_admin",
    ):
        sales_desk.add_note(
            lead_id=lead_id,
            actor_id=9002,
            note_text="Нельзя тихо перехватить лид",
        )


def test_sync_does_not_rewrite_unchanged_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.sales_desk as sales_desk

    conn = _connection()
    _patch_db(monkeypatch, conn)
    conn.execute(
        "INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)",
        (303, "maria", "Мария"),
    )
    conn.execute(
        """
        INSERT INTO events(user_id, name, created_at, meta, payload)
        VALUES(?,?,?,?,?)
        """.strip(),
        (303, "demo_ack", "2026-07-14T10:00:00+00:00", "{}", "{}"),
    )
    conn.commit()

    first = sales_desk.sync_sales_leads()
    second = sales_desk.sync_sales_leads()
    assert first["inserted"] == 1
    assert second == {"inserted": 0, "updated": 0, "promoted": 0}


def test_migration_is_idempotent_and_locks_stage_values() -> None:
    conn = sqlite3.connect(":memory:")
    apply_sales_desk_migration(conn)
    apply_sales_desk_migration(conn)
    conn.execute(
        """
        INSERT INTO sales_leads(
            lead_key, user_id, display_name, stage, stage_source,
            revenue_minor, currency, version, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        ("user:1", 1, "Lead", "new", "auto", 0, "RUB", 1, "now", "now"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO sales_leads(
                lead_key, user_id, display_name, stage, stage_source,
                revenue_minor, currency, version, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "user:2",
                2,
                "Bad",
                "invented",
                "auto",
                0,
                "RUB",
                1,
                "now",
                "now",
            ),
        )


def test_legacy_mixed_currency_amounts_remain_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.sales_desk as sales_desk

    conn = _connection()
    _patch_db(monkeypatch, conn)
    conn.execute("INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)", (404, "mix", "Микс"))
    conn.execute("INSERT INTO events(user_id, name, created_at, meta, payload) VALUES(?,?,?,?,?)", (404, "payment_success", "2026-07-14T10:00:00+00:00", "{}", "{}"))
    conn.execute("INSERT INTO payments(user_id, amount, currency, provider_status, created_at) VALUES(?,?,?,?,?)", (404, 190000, "RUB", "succeeded", "2026-07-14T11:00:00+00:00"))
    conn.execute("INSERT INTO payments(user_id, amount, currency, provider_status, created_at) VALUES(?,?,?,?,?)", (404, 1226, "XTR", "succeeded", "2026-07-14T12:00:00+00:00"))
    conn.commit()

    sales_desk.sync_sales_leads()
    lead = sales_desk.sales_desk_snapshot(sync=False)["leads"][0]
    assert lead["stage"] != "won"
    assert lead["revenue_by_currency"] == {}
    assert lead["revenue_evidence_complete"] is False
    card = sales_desk.format_lead_card(lead)
    assert "Не подтверждено полностью" in card
    assert "1 900.00 ₽" not in card and "1226 ⭐" not in card


def test_legacy_refund_status_without_receipt_never_proves_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.sales_desk as sales_desk

    conn = _connection()
    _patch_db(monkeypatch, conn)
    conn.execute("INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)", (505, "refund", "Возврат"))
    conn.execute("INSERT INTO events(user_id, name, created_at, meta, payload) VALUES(?,?,?,?,?)", (505, "payment_success", "2026-07-14T10:00:00+00:00", "{}", "{}"))
    conn.execute("INSERT INTO payments(user_id, amount, currency, provider_status, created_at) VALUES(?,?,?,?,?)", (505, 790000, "RUB", "succeeded", "2026-07-14T11:00:00+00:00"))
    conn.commit()
    sales_desk.sync_sales_leads()
    assert sales_desk.get_lead(1)["revenue_minor"] is None

    conn.execute("UPDATE payments SET provider_status='refunded' WHERE user_id=505")
    conn.commit()
    sales_desk.sync_sales_leads()
    lead = sales_desk.get_lead(1)
    assert lead["revenue_by_currency"] == {}
    assert lead["revenue_minor"] is None
    assert lead["revenue_evidence_complete"] is False


def test_revenue_reset_preserves_manual_stage_but_not_unverified_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.sales_desk as sales_desk

    conn = _connection()
    _patch_db(monkeypatch, conn)
    conn.execute(
        "INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)",
        (606, "preserve", "Сохранить"),
    )
    conn.execute(
        """
        INSERT INTO events(user_id, name, created_at, meta, payload)
        VALUES(?,?,?,?,?)
        """.strip(),
        (
            606,
            "payment_success",
            "2026-07-14T10:00:00+00:00",
            '{"source":"vkads","campaign":"protected"}',
            "{}",
        ),
    )
    conn.execute(
        """
        INSERT INTO payments(user_id, amount, currency, provider_status, created_at)
        VALUES(?,?,?,?,?)
        """.strip(),
        (606, 190000, "RUB", "succeeded", "2026-07-14T11:00:00+00:00"),
    )
    conn.commit()
    sales_desk.sync_sales_leads()

    conn.execute(
        """
        UPDATE sales_leads
        SET stage='contacted', stage_source='manual', assigned_to=9001
        WHERE user_id=606
        """.strip()
    )
    conn.execute("DELETE FROM events WHERE user_id=606")
    conn.execute("UPDATE payments SET provider_status='refunded' WHERE user_id=606")
    conn.commit()

    sales_desk.sync_sales_leads()
    lead = sales_desk.get_lead(1)
    assert lead["revenue_by_currency"] == {}
    assert lead["revenue_minor"] is None
    assert lead["revenue_evidence_complete"] is False
    assert lead["source"] == "unknown"
    assert not lead["campaign"]
    assert lead["stage"] == "contacted"
    assert lead["stage_source"] == "manual"
    assert int(lead["assigned_to"]) == 9001


def test_anonymous_and_probe_actors_never_appear_in_operational_sales(monkeypatch):
    from services import sales_desk
    from services.probe_ledger import SYNTHETIC_USER_ID_MIN

    conn = _connection()
    _patch_db(monkeypatch, conn)
    for uid in (0, SYNTHETIC_USER_ID_MIN, 707):
        conn.execute("INSERT INTO events(user_id,name,created_at,meta,payload) VALUES(?,?,?,?,?)",
                     (uid, "sub_menu_open", "2026-07-14T10:00:00+00:00", "{}", "{}"))
    for uid in (0, SYNTHETIC_USER_ID_MIN):
        conn.execute("INSERT INTO sales_leads(lead_key,user_id,display_name,stage,stage_source,revenue_minor,currency,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (f"old:{uid}", uid, "Legacy probe", "won", "auto", 123, "RUB", 1, "now", "now"))
        conn.execute("INSERT INTO sales_lead_revenue(user_id,currency,amount_units,updated_at) VALUES(?,?,?,?)", (uid,"RUB",123,"now"))
    conn.commit()
    assert sales_desk.sync_sales_leads()["inserted"] == 1
    snapshot = sales_desk.sales_desk_snapshot(sync=False)
    assert [row["user_id"] for row in snapshot["leads"]] == [707]
    assert snapshot["counts"]["won"] == 0
    assert snapshot["won_revenue_by_currency"] == {}
    for lead_id in (1, 2):
        with pytest.raises(ValueError, match="sales_lead_not_found"):
            sales_desk.get_lead(lead_id)


def test_canonical_sales_desk_pending_fulfillment_then_confirmed_net_and_refunds(monkeypatch):
    from services import sales_desk
    from services.events import log_event
    from services.payments import reconciliation
    from services.payments.telegram_stars import build_stars_payload, record_successful_stars_payment
    from services.practice_package_prices import telegram_stars_price
    from test_growth_unit_economics import _pay, _refund

    uid = 885141
    log_event(uid, "sub_menu_open")
    sales_desk.sync_sales_leads()
    lead = next(row for row in sales_desk.sales_desk_snapshot(sync=False)["leads"] if row["user_id"] == uid)
    lead_id = lead["id"]
    assert lead["stage"] == "qualified"
    sales_desk.set_lead_stage(lead_id=lead_id, target_stage="checkout", actor_id=9001)
    sales_desk.add_note(lead_id=lead_id, actor_id=9001, note_text="Ожидаем подтверждения")

    # A legitimate provider capture whose local grant temporarily fails is not
    # a confirmed sale. The exact same synthetic receipt is retried normally.
    def temporary_grant_failure(**kwargs):
        raise RuntimeError("local grant temporarily unavailable")

    with monkeypatch.context() as transient:
        transient.setattr(reconciliation, "grant_tokens_for_payment", temporary_grant_failure)
        assert not _pay("sales-desk-canonical-rub", uid).side_effects_done
    sales_desk.sync_sales_leads()
    pending = sales_desk.get_lead(lead_id)
    assert pending["stage"] == "checkout" and pending["stage_source"] == "manual"
    assert pending["revenue_minor"] is None and not pending["revenue_evidence_complete"]
    assert pending["verified_purchases"] == 0
    assert "Не подтверждено полностью" in sales_desk.format_lead_card(pending)

    assert _pay("sales-desk-canonical-rub", uid).side_effects_done
    sales_desk.sync_sales_leads()
    paid = sales_desk.get_lead(lead_id)
    assert paid["stage"] == "won" and paid["stage_source"] == "auto"
    assert paid["assigned_to"] == 9001 and paid["notes"][0]["note_text"] == "Ожидаем подтверждения"
    assert paid["revenue_by_currency"] == {"RUB": 249900}
    assert paid["verified_purchases"] == 1 and paid["revenue_evidence_complete"]
    assert any(item["event_type"] == "stage_auto_advanced" for item in paid["audit"])

    stars_price = telegram_stars_price("practice_start_7")
    accepted = record_successful_stars_payment(
        user_id=uid, payload=build_stars_payload(buyer_user_id=uid, package_id="practice_start_7"),
        total_amount=stars_price, currency="XTR", telegram_charge_id="sales-desk-canonical-stars",
    )
    assert accepted.completed
    # Readbacks must reflect current canonical evidence even before next sync.
    mixed = sales_desk.get_lead(lead_id)
    assert mixed["revenue_by_currency"] == {"RUB": 249900, "XTR": stars_price}
    assert mixed["verified_purchases"] == 2 and mixed["revenue_evidence_complete"]
    assert "2 499.00 ₽" in sales_desk.format_lead_card(mixed)
    assert f"{stars_price} ⭐" in sales_desk.format_lead_card(mixed)
    report = sales_desk.sales_desk_snapshot(filter_name="won", sync=False)
    assert report["won_revenue_by_currency"] == {"RUB": 249900, "XTR": stars_price}
    assert report["won_revenue_evidence_complete"]
    assert "2 499.00 ₽" in sales_desk.format_sales_overview(report)

    assert _refund("sales-desk-canonical-rub", "sales-desk-canonical-partial", "499.00").ok
    partial = sales_desk.get_lead(lead_id)
    assert partial["revenue_by_currency"] == {"RUB": 200000, "XTR": stars_price}
    assert partial["revenue_evidence_complete"] and partial["stage"] == "won"
    assert "2 000.00 ₽" in sales_desk.format_lead_card(partial)
    partial_report = sales_desk.sales_desk_snapshot(filter_name="won", sync=False)
    assert partial_report["won_revenue_by_currency"] == {"RUB": 200000, "XTR": stars_price}

    assert _refund("sales-desk-canonical-rub", "sales-desk-canonical-full", "2000.00").ok
    final = sales_desk.get_lead(lead_id)
    assert final["revenue_minor"] == 0 and final["revenue_evidence_complete"]
    assert final["revenue_by_currency"] == {"XTR": stars_price}
    assert final["verified_purchases"] == 2 and final["stage"] == "won"
    sales_desk.sync_sales_leads()
    final_report = sales_desk.sales_desk_snapshot(filter_name="won", sync=False)
    assert final_report["won_revenue_by_currency"] == {"XTR": stars_price}
    assert final_report["won_revenue_evidence_complete"]


def test_manual_won_stage_is_not_payment_evidence():
    from services import sales_desk
    from services.events import log_event

    uid = 885142
    log_event(uid, "sub_menu_open")
    sales_desk.sync_sales_leads()
    lead = next(row for row in sales_desk.sales_desk_snapshot(sync=False)["leads"] if row["user_id"] == uid)
    won = sales_desk.set_lead_stage(lead_id=lead["id"], target_stage="won", actor_id=9001)
    assert won["stage"] == "won" and won["stage_source"] == "manual"
    assert won["verified_purchases"] == 0 and won["revenue_evidence_complete"]
    assert won["revenue_minor"] == 0 and won["revenue_by_currency"] == {}
    overview = sales_desk.format_sales_overview(sales_desk.sales_desk_snapshot(filter_name="won", sync=False))
    assert "Этап «Оплатили»: 1" in overview
    assert "Подтверждённые чистые поступления" in overview

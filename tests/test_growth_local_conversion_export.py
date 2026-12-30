from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from handlers.admin_reports import growth_autopilot as ui
from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.events import log_runtime_event
from services.growth_autopilot import _verified_acquisition_snapshot
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.growth_conversion_runtime_report import build_local_conversion_export
from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote
from services.roles import grant_role, revoke_role

MARKETER = 876001
BUYER = 876002


def _entry(campaign: str, *, platform: str, buyer: int, mature: bool = True):
    link = create_ad_link("yandex_direct", campaign=campaign, creative="one")
    ticket = growth.issue_measurement_ticket(link["payload"], platform=platform)
    assert growth.redeem_measurement_ticket(buyer, platform=platform, token=ticket)
    if mature:
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        with db() as conn:
            conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND meta LIKE ?",
                         (old, f'%"{campaign}"%'))
    return ticket


def _rows(data: bytes):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))


def test_owner_local_export_payment_journey_and_withdrawal():
    grant_role(MARKETER, "marketing")
    ticket = _entry("paid_visit", platform="telegram", buyer=BUYER)
    _entry("recent_only", platform="vk", buyer=BUYER + 1, mature=False)
    _entry("other_channel", platform="max", buyer=BUYER + 2)
    log_runtime_event(BUYER, event_type="sub_menu_open", source="telegram", payload={})
    log_runtime_event(BUYER, event_type="sub_menu_open", source="telegram", payload={})
    assert not run_event_conversion_bridge_once(batch_size=500).error
    quote = CheckoutQuote("export-intent", BUYER, "practice_start_7", 12300, "RUB", "telegram", "")
    assert reserve_checkout_quote(quote)
    payment = "private-synthetic-payment"
    assert bind_checkout_payment(quote, {"id": payment, "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id, "user_id":str(BUYER), "external_user_id":str(BUYER),
                    "kind":"tokens", "source":"telegram", "package_id":"practice_start_7", "quote_version":"1"}})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='funnel_start_command'",
                     ((now-timedelta(seconds=10)).isoformat(),BUYER))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(),quote.intent_id))
    from growth_payment_fixture import fulfill_bound_quote
    assert fulfill_bound_quote(quote, payment).inserted
    assert not fulfill_bound_quote(quote, payment).inserted

    raw = build_local_conversion_export("all", staff_id=MARKETER)
    assert ticket.encode() not in raw and payment.encode() not in raw and str(BUYER).encode() not in raw
    rows = {r["campaign"]: r for r in _rows(raw)}
    assert set(rows) == {"paid_visit","other_channel"}
    row = rows["paid_visit"]
    assert row["choices"] == row["starts"] == row["tariff_open"] == row["gross_paid_visits"] == "1"
    assert row["gross_yookassa_visits_rub"] == "1" and row["gross_stars_visits_xtr"] == "0"
    assert all(r["provider_import_allowed"] == "false" and r["scope"] == "local_first_party_only" for r in rows.values())

    # A reset removes earlier receipt from this downloadable evidence even
    # though its historical gross payment remains in the normal report.
    growth.record_measured_start_safe(BUYER, platform="telegram", payload="acq_none")
    assert {r["campaign"] for r in _rows(build_local_conversion_export("all", staff_id=MARKETER))} == {"other_channel"}
    revoke_role(MARKETER, "marketing")
    with pytest.raises(PermissionError):
        build_local_conversion_export("all", staff_id=MARKETER)


@pytest.mark.parametrize("corrupt", ["campaign", "platform", "receipt_order"])
def test_export_fails_closed_on_corrupt_choice_entry_binding(corrupt):
    grant_role(MARKETER, "marketing")
    _entry("bound", platform="telegram", buyer=BUYER)
    with db() as conn:
        row = conn.execute("SELECT id,meta FROM events WHERE user_id=? AND name='funnel_start_command'", (BUYER,)).fetchone()
        meta = json.loads(row["meta"])
        if corrupt == "campaign":
            meta["campaign"] = "foreign"
        elif corrupt == "platform":
            meta["platform"] = "max"
        else:
            conn.execute("UPDATE events SET id=0 WHERE id=?", (row["id"],))
        if corrupt != "receipt_order":
            conn.execute("UPDATE events SET meta=? WHERE id=?", (json.dumps(meta), row["id"]))
    summary = _verified_acquisition_snapshot("all")
    assert not summary["complete"] and summary["starts"] == 0
    with pytest.raises(ValueError, match="Доказательства неполны"):
        build_local_conversion_export("all", staff_id=MARKETER)


def test_empty_or_invalid_export_and_spreadsheet_labels(monkeypatch):
    grant_role(MARKETER, "marketing")
    with pytest.raises(ValueError, match="Нет подтверждённых"):
        build_local_conversion_export("all", staff_id=MARKETER)
    with pytest.raises(ValueError, match="Некорректный период"):
        build_local_conversion_export("tomorrow", staff_id=MARKETER)
    _entry("legacy_label", platform="telegram", buyer=BUYER)
    with db() as conn:
        # A legacy registered label may contain a spreadsheet formula.
        # Keep the registration and events consistent; tampering only with
        # the event metadata is now correctly rejected before export.
        conn.execute("UPDATE admin_ad_links SET campaign='=unsafe' WHERE campaign='legacy_label'")
        for row in conn.execute("SELECT id,meta FROM events WHERE name IN ('messenger_choice','funnel_start_command')").fetchall():
            meta = json.loads(row["meta"])
            meta["campaign"] = "=unsafe"
            conn.execute("UPDATE events SET meta=? WHERE id=?", (json.dumps(meta),row["id"]))
    assert _rows(build_local_conversion_export("all", staff_id=MARKETER))[0]["campaign"] == "'=unsafe"

    from services import growth_autopilot
    read = growth_autopilot._verified_acquisition_snapshot
    def revoked(period):
        result = read(period)
        revoke_role(MARKETER, "marketing")
        return result
    monkeypatch.setattr(growth_autopilot, "_verified_acquisition_snapshot", revoked)
    with pytest.raises(PermissionError):
        build_local_conversion_export("all", staff_id=MARKETER)


@pytest.mark.asyncio
async def test_admin_csv_callback_private_authorized_document_and_denials(monkeypatch):
    grant_role(MARKETER, "marketing")
    _entry("ui", platform="telegram", buyer=BUYER)
    callback = next(button.callback_data for row in ui._conversion_kb("all").inline_keyboard
                    for button in row if "conversioncsv" in button.callback_data)
    msg = MagicMock(spec=Message)
    msg.chat = SimpleNamespace(type="private")
    msg.answer_document = AsyncMock()
    safe = AsyncMock()
    monkeypatch.setattr(ui, "safe_answer_callback", safe)
    cb = SimpleNamespace(data=callback, message=msg, from_user=SimpleNamespace(id=MARKETER))
    ctx = SimpleNamespace(uid=MARKETER)
    assert await ui.run(cb, None, ctx, None)
    file = msg.answer_document.call_args.args[0]
    assert file.filename.endswith(".csv") and _rows(file.data)[0]["campaign"] == "ui"
    assert "Не загружайте" in msg.answer_document.call_args.kwargs["caption"]
    msg.chat.type = "group"
    assert await ui.run(cb, None, ctx, None)
    assert safe.await_count == 1
    msg.chat.type = "private"
    cb.from_user.id = MARKETER+1
    assert await ui.run(cb, None, ctx, None)
    cb.from_user.id = MARKETER
    revoke_role(MARKETER, "marketing")
    assert await ui.run(cb, None, ctx, None)
    assert msg.answer_document.await_count == 1 and safe.await_count == 3


@pytest.mark.parametrize("conversion_type", ["demo_ack", "tariff_open"])
def test_direct_enqueue_cannot_fabricate_measured_engagement(conversion_type):
    from services.growth_conversion_event_bridge_core import trusted_start_attribution
    from services.growth_conversion_hub import enqueue_conversion_dry_run

    grant_role(MARKETER, "marketing")
    _entry("verified_only", platform="telegram", buyer=BUYER)
    with db() as conn:
        row = conn.execute("SELECT meta,source,correlation_id FROM events WHERE user_id=? AND name='funnel_start_command'",
                           (BUYER,)).fetchone()
        proof = trusted_start_attribution(row["meta"], source=row["source"], correlation_id=row["correlation_id"])
    item = enqueue_conversion_dry_run(conversion_type=conversion_type, source_platform="telegram",
                                      source_event="demo_ack" if conversion_type == "demo_ack" else "sub_menu_open",
                                      external_event_id="events:99999999", user_id=BUYER, attribution=proof)
    assert item.inserted
    with db() as conn:
        row = conn.execute("SELECT measurement_scope,measurement_receipt FROM growth_conversion_outbox WHERE id=?",
                           (item.row_id,)).fetchone()
        assert tuple(row) == ("","")
        # A stale pre-fix row containing an asserted receipt still cannot
        # appear as engagement in the exported readback.
        conn.execute("UPDATE growth_conversion_outbox SET measurement_scope='first_party_link_v2',measurement_receipt=? WHERE id=?",
                     (proof["measurement_receipt"],item.row_id))
    with pytest.raises(ValueError, match="Доказательства неполны"):
        build_local_conversion_export("all", staff_id=MARKETER)
    cohort = _verified_acquisition_snapshot("all")
    assert not cohort["complete"]
    row, = cohort["items"]
    assert row[conversion_type] == 0
    # Remove only this deliberately corrupted fixture row to test recovery.
    with db() as conn:
        conn.execute("DELETE FROM growth_conversion_outbox WHERE id=?", (item.row_id,))
    log_runtime_event(BUYER, event_type="demo_ack" if conversion_type == "demo_ack" else "sub_menu_open",
                      source="telegram", payload={})
    assert not run_event_conversion_bridge_once(batch_size=500).error
    assert _rows(build_local_conversion_export("all", staff_id=MARKETER))[0][conversion_type] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (OSError("internal path"), "Не удалось прочитать"),
    (RuntimeError("internal detail"), "Выгрузка временно недоступна"),
    (TimeoutError("provider detail"), "Доставка выгрузки не подтверждена"),
])
async def test_csv_creation_and_transport_failures_are_distinguished(monkeypatch, error, expected):
    from services import growth_conversion_runtime_report

    msg = MagicMock(spec=Message)
    msg.chat = SimpleNamespace(type="private")
    msg.answer_document = AsyncMock(side_effect=error if isinstance(error, TimeoutError) else None)
    if not isinstance(error, TimeoutError):
        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(growth_conversion_runtime_report, "build_local_conversion_export", fail)
    else:
        monkeypatch.setattr(growth_conversion_runtime_report, "build_local_conversion_export", lambda *args, **kwargs: b"local")
    safe = AsyncMock()
    monkeypatch.setattr(ui, "safe_answer_callback", safe)
    cb = SimpleNamespace(data="admin:growth:autopilot:conversioncsv:all", message=msg,
                         from_user=SimpleNamespace(id=MARKETER))
    assert await ui.run(cb, None, SimpleNamespace(uid=MARKETER), None)
    assert expected in safe.call_args.args[1] and str(error) not in safe.call_args.args[1]
    assert msg.answer_document.await_count == int(isinstance(error, TimeoutError))


def test_chooser_csv_freezes_actual_utc_period_and_observation_cutoff(monkeypatch):
    from services import growth_autopilot

    grant_role(MARKETER, "marketing")
    _entry("timed", platform="telegram", buyer=BUYER)
    run_event_conversion_bridge_once()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    before_midnight = (now + timedelta(days=1)).replace(hour=23, minute=59, second=59)
    clocks = []
    def clock():
        clocks.append(True)
        return before_midnight if len(clocks) == 1 else before_midnight+timedelta(seconds=1)
    monkeypatch.setattr(growth_autopilot, "_utc_now", clock)
    row, = _rows(build_local_conversion_export("week", staff_id=MARKETER, horizon_hours=24))
    assert len(clocks) == 1
    assert row["period"] == "week"
    assert row["period_choice_utc"] == (before_midnight-timedelta(days=7)).isoformat()
    assert row["observed_through_utc"] == before_midnight.isoformat()
    assert row["first_hours_from_choice"] == "24"

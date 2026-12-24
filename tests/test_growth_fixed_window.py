from __future__ import annotations

import csv
import io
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
from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
from services.growth_conversion_runtime_report import build_local_conversion_export, build_local_creative_review
from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote
from services.roles import grant_role, revoke_role

OWNER = 887000


def _journey(creative, user_id, *, choice, start_delay, tariff_delay=None):
    link = create_ad_link("yandex_direct", campaign="fixed_window", creative=creative)
    token = growth.issue_measurement_ticket(link["payload"], platform="vk")
    assert token and growth.redeem_measurement_ticket(user_id, platform="vk", token=token)
    with db() as conn:
        receipt = conn.execute("SELECT correlation_id FROM events WHERE user_id=? AND name='funnel_start_command'", (user_id,)).fetchone()[0]
        conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='messenger_choice'", (choice.isoformat(), receipt))
        conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='funnel_start_command'",
                     ((choice+start_delay).isoformat(), receipt))
    if tariff_delay is not None:
        log_runtime_event(user_id, event_type="sub_menu_open", source="vk", payload={})
        with db() as conn:
            conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='sub_menu_open'",
                         ((choice+tariff_delay).isoformat(), user_id))
    return token, link


def _csv(period, hours):
    return {row["creative"]: row for row in csv.DictReader(io.StringIO(
        build_local_conversion_export(period, staff_id=OWNER, horizon_hours=hours).decode("utf-8-sig")))}


def test_real_fixed_horizon_comparison_and_aggregate_export_exclude_late_outcomes_and_withdrawals():
    grant_role(OWNER, "marketing")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now-timedelta(days=10)
    token, link = _journey("early", OWNER+1, choice=old, start_delay=timedelta(minutes=1), tariff_delay=timedelta(hours=24))
    _journey("late", OWNER+2, choice=old, start_delay=timedelta(hours=25), tariff_delay=timedelta(days=2))
    _journey("young", OWNER+3, choice=now-timedelta(hours=30), start_delay=timedelta(minutes=1))
    _journey("pending", OWNER+4, choice=now-timedelta(hours=1), start_delay=timedelta(minutes=1))
    _journey("withdraw", OWNER+5, choice=old, start_delay=timedelta(minutes=1))
    growth.record_measured_start_safe(OWNER+5, platform="vk", payload="acq_none")
    assert not run_event_conversion_bridge_once(batch_size=500).error
    # Fulfilled payment recorded now, not at immutable quote issuance.
    quote = CheckoutQuote("window-intent", OWNER+1, "p10", 12300, "RUB", "vk", "")
    assert reserve_checkout_quote(quote)
    payment = "synthetic-fixed-payment"
    assert bind_checkout_payment(quote, {"id":payment, "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id, "user_id":str(OWNER+1), "external_user_id":str(OWNER+1),
                    "kind":"tokens", "source":"vk", "package_id":"p10", "quote_version":"1"}})
    with db() as conn:
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((old+timedelta(hours=2)).isoformat(), quote.intent_id))
    assert record_payment_conversion_dry_run_safe(source_platform="yookassa", source_event="payment.succeeded",
        external_event_id=payment, user_id=OWNER+1, amount_minor=12300, currency="RUB").inserted
    # Synthetic fulfillment occurred after 24h but before 168h.
    with db() as conn:
        conn.execute("UPDATE growth_conversion_outbox SET created_at=? WHERE external_event_id=?",
                     ((old+timedelta(hours=26)).isoformat(), payment))
    first = _csv("all", 24)
    assert set(first) == {"early", "late", "young"}
    assert first["early"]["choices"] == first["early"]["starts"] == first["early"]["tariff_open"] == "1"
    assert first["early"]["gross_paid_visits"] == "0" and first["late"]["starts"] == first["late"]["tariff_open"] == "0"
    assert first["early"]["first_hours_from_choice"] == "24"
    later = _csv("all", 168)
    assert set(later) == {"early", "late"} and later["early"]["gross_paid_visits"] == later["late"]["tariff_open"] == "1"
    assert later["early"]["first_hours_from_choice"] == "168"
    assert all(row["provider_import_allowed"] == "false" for row in later.values())
    raw = build_local_conversion_export("all", staff_id=OWNER, horizon_hours=168)
    assert token.encode() not in raw and payment.encode() not in raw and str(OWNER+1).encode() not in raw
    report, _ = build_local_creative_review("all", staff_id=OWNER, horizon_hours=24)
    assert "Равное окно первых 24 ч" in report and "незрелых переходов: 1" in report
    assert "не время списания у провайдера" in report and "withdraw" not in report
    scoped = _verified_acquisition_snapshot("all", link=link, horizon_hours=24)
    assert scoped["complete"] and scoped["items"][0]["mature_paid"] == 0
    assert _verified_acquisition_snapshot("all", link=link)["items"][0]["mature_paid"] == 1
    revoke_role(OWNER, "marketing")
    with pytest.raises(PermissionError):
        build_local_creative_review("all", staff_id=OWNER, horizon_hours=24)


@pytest.mark.parametrize("bad", ["", "not-a-time", "2026-01-01T00:00:00+03:00", "2000-01-01T00:00:00+00:00"])
def test_missing_or_noncausal_time_blocks_fixed_report_and_export(bad):
    grant_role(OWNER, "marketing")
    old = datetime.now(timezone.utc)-timedelta(days=2)
    _journey("private_label", OWNER+1, choice=old, start_delay=timedelta(minutes=1))
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='funnel_start_command'", (bad,OWNER+1))
    report, _ = build_local_creative_review("all", staff_id=OWNER, horizon_hours=24)
    assert "заблокированы" in report and "private_label" not in report
    with pytest.raises(ValueError, match="Доказательства неполны"):
        _csv("all", 24)


@pytest.mark.asyncio
async def test_fixed_window_owner_ui_review_switch_and_csv(monkeypatch):
    grant_role(OWNER, "marketing")
    old = datetime.now(timezone.utc)-timedelta(days=10)
    _journey("ui", OWNER+1, choice=old, start_delay=timedelta(hours=25))
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(type="private")
    message.answer_document = AsyncMock()
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    button = next(b for row in ui._conversion_kb("all").inline_keyboard for b in row if "creativewindow" in b.callback_data)
    cb = SimpleNamespace(data=button.callback_data, message=message, from_user=SimpleNamespace(id=OWNER))
    ctx = SimpleNamespace(uid=OWNER)
    assert await ui.run(cb, None, ctx, None)
    assert "вход 0" in edit.call_args.args[1] and "первых 24 ч" in edit.call_args.args[1]
    buttons = [b for row in edit.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)
    cb.data = next(b.callback_data for b in buttons if b.text == "Первые 7 дней")
    assert await ui.run(cb, None, ctx, None)
    assert "вход 1" in edit.call_args.args[1] and "первых 168 ч" in edit.call_args.args[1]
    cb.data = next(b.callback_data for row in edit.call_args.kwargs["reply_markup"].inline_keyboard for b in row if "windowcsv" in b.callback_data)
    assert await ui.run(cb, None, ctx, None)
    file = message.answer_document.call_args.args[0]
    assert file.filename.endswith("-168h.csv")
    assert _csv("all", 168)["ui"]["starts"] == "1"
    assert b"first_hours_from_choice" in file.data
    cb.data = "admin:growth:autopilot:creativewindow:all:0:999"
    assert await ui.run(cb, None, ctx, None)
    assert "Некорректная" in answer.call_args.args[1]
    cb.data = "admin:growth:autopilot:windowcsv:all:999"
    assert await ui.run(cb, None, ctx, None)
    assert "Некорректное" in answer.call_args.args[1]
    cb.data = button.callback_data
    message.chat.type = "group"
    assert await ui.run(cb, None, ctx, None)
    assert edit.call_count == 2 and "личном чате" in answer.call_args.args[1]


def test_unprocessed_qualifying_event_never_appears_as_zero():
    grant_role(OWNER, "marketing")
    old = datetime.now(timezone.utc)-timedelta(days=2)
    _journey("bridge", OWNER+1, choice=old, start_delay=timedelta(minutes=1), tariff_delay=timedelta(hours=1))
    report, _ = build_local_creative_review("all", staff_id=OWNER, horizon_hours=24)
    assert "Ещё не обработаны" in report and "bridge" not in report
    assert not run_event_conversion_bridge_once(batch_size=500).error
    assert _csv("all", 24)["bridge"]["tariff_open"] == "1"

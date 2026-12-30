from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

import pytest

from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.growth_autopilot import _verified_acquisition_snapshot
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
from services.growth_conversion_runtime_report import build_local_conversion_export, build_local_creative_review
from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote
from services.roles import grant_role
from test_growth_direct_evidence_readback import direct_settings  # noqa:F401
from test_growth_direct_diagnosis import _direct_receipt


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_chooser_quote_and_projection_without_fulfilled_payment_cannot_create_paid(channel, direct_settings):
    buyer = 853200
    actor = 853201
    grant_role(actor, "marketing")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="plausible-unfulfilled", creative="one")
    assert growth.redeem_measurement_ticket(buyer, platform=channel,
        token=growth.issue_measurement_ticket(link["payload"], platform=channel))
    quote = CheckoutQuote("unfulfilled-chooser", buyer, "practice_start_7", 12300, "RUB", channel, "")
    assert reserve_checkout_quote(quote)
    provider = {"id": "synthetic-unfulfilled-chooser", "amount":{"value":"123.00","currency":"RUB"},
                "metadata":{"intent_id":quote.intent_id, "user_id":str(buyer), "external_user_id":str(buyer),
                            "kind":"tokens", "source":channel, "package_id":quote.package_id, "quote_version":"1"}}
    assert bind_checkout_payment(quote, provider)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? OR name='messenger_choice'",
                     ((now-timedelta(hours=48)).isoformat(), buyer))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(hours=47)).isoformat(), quote.intent_id))
        conn.commit()
    assert record_payment_conversion_dry_run_safe(source_platform="yookassa", source_event="payment.succeeded",
        external_event_id=provider["id"], user_id=buyer, amount_minor=12300, currency="RUB").inserted
    run_event_conversion_bridge_once()
    report = _verified_acquisition_snapshot("all")
    assert report["starts"] == 1
    assert report["paid"] == 0
    assert not report["complete"]
    with pytest.raises(ValueError, match="Доказательства неполны"):
        build_local_conversion_export("all", staff_id=actor)


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_direct_only_csv_and_creative_review_have_own_start_denominator(channel, direct_settings):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="direct-only", creative="one")
    actor = 853202
    grant_role(actor, "marketing")
    _direct_receipt(link, channel, 853203, now-timedelta(hours=192), demo_age=10, tariff_age=25)
    run_event_conversion_bridge_once()
    assert _verified_acquisition_snapshot("all")["choices"] == 0
    raw = build_local_conversion_export("all", staff_id=actor, horizon_hours=168, entry_kind="direct")
    row, = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    assert row["scope"] == "local_direct_first_party_only"
    assert row["first_hours_from_start"] == "168"
    assert row["starts"] == row["demo_ack"] == row["tariff_open"] == "1"
    assert row["provider_import_allowed"] == "false"
    assert "choices" not in row and "853203" not in raw.decode()
    text, has_next = build_local_creative_review("all", staff_id=actor, horizon_hours=168, entry_kind="direct")
    assert not has_next and "Прямые входы" in text and "168 ч" in text and "без сайта" in text
    assert "Расход и CAC не подтверждены" in text


def test_direct_receipt_cannot_be_counted_as_site_choice(direct_settings):
    from services.events import log_runtime_event
    from services.funnel_analytics import direct_entry_breakdown
    from services.growth_conversion_event_bridge_core import parse_event_meta

    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="cross-lane", creative="one")
    uid = _direct_receipt(link, "telegram", 853204, now-timedelta(hours=48))
    with db() as conn:
        raw = conn.execute("SELECT meta,correlation_id FROM events WHERE user_id=? AND name='growth_direct_consent'", (uid,)).fetchone()
        meta, receipt = parse_event_meta(raw[0]), raw[1]
    log_runtime_event(0, event_type="messenger_choice", source="growth_redirect", correlation_id=receipt, payload=meta)
    assert not direct_entry_breakdown()["complete"]
    chooser = _verified_acquisition_snapshot("all")
    assert not chooser["complete"] and chooser["starts"] == 0


def test_chooser_stars_needs_real_fulfillment_and_optout_removes_only_ad_link(direct_settings, monkeypatch):
    from services.messenger.entrypoints import register_user_entry
    from services.payments import telegram_stars as stars

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    buyer = int(register_user_entry(853205, platform="telegram", external_user_id="853205").user_id)
    link = create_ad_link("organic", campaign="stars-site", creative="one")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram",
        token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    payload = stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = stars.parse_stars_payload(payload)
    stars.reserve_invoice_measurement(order)
    fake = record_payment_conversion_dry_run_safe(source_platform="telegram_stars", source_event="payment.succeeded",
        external_event_id="xtr:"+"a"*64, user_id=buyer, amount_minor=order.amount_xtr,
        currency="XTR", stars_invoice_reference=order.invoice_reference)
    assert fake.inserted
    report = _verified_acquisition_snapshot("all")
    assert not report["complete"] and report["paid_stars"] == 0
    with db() as conn:
        conn.execute("DELETE FROM growth_conversion_outbox WHERE id=?", (fake.row_id,))
        conn.commit()
    payment = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                   currency="XTR", telegram_charge_id="synthetic-site-stars")
    assert stars.record_successful_stars_payment(**payment).completed
    assert stars.record_successful_stars_payment(**payment).duplicate
    run_event_conversion_bridge_once()
    report = _verified_acquisition_snapshot("all")
    assert report["complete"] and report["paid_stars"] == report["paid"] == 1
    growth.withdraw_local_measurement(buyer, platform="telegram")
    new = create_ad_link("organic", campaign="new-consent", creative="one")
    # Explicit fresh consent must not inherit the previous fulfilled payment.
    assert growth.redeem_measurement_ticket(buyer, platform="telegram",
        token=growth.issue_measurement_ticket(new["payload"], platform="telegram"))
    report = _verified_acquisition_snapshot("all")
    assert report["complete"] and report["paid"] == 0 and report["withdrawn"] == 1
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE user_id=? AND processing_status='side_effects_done'", (buyer,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_real_private_conversion_hub_direct_csv_button_and_permission_revocation(direct_settings, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.types import Message
    from handlers.admin_reports import growth_autopilot as ui
    from services.roles import revoke_role

    actor = 853206
    grant_role(actor, "marketing")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="direct-callback", creative="one")
    _direct_receipt(link, "max", 853207, now-timedelta(hours=48), demo_age=10)
    run_event_conversion_bridge_once()
    button = next(b.callback_data for row in ui._conversion_kb("month").inline_keyboard
                  for b in row if "directwindow" in b.callback_data)
    msg = MagicMock(spec=Message)
    msg.chat = SimpleNamespace(type="private")
    msg.answer_document = AsyncMock()
    safe = AsyncMock()
    edit = AsyncMock()
    monkeypatch.setattr(ui, "safe_answer_callback", safe)
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    cb = SimpleNamespace(data=button, message=msg, from_user=SimpleNamespace(id=actor))
    ctx = SimpleNamespace(uid=actor)
    assert await ui.run(cb, None, ctx, None)
    assert "Прямые входы без сайта" in edit.await_args.args[1]
    markup = edit.await_args.kwargs["reply_markup"]
    cb.data = next(b.callback_data for row in markup.inline_keyboard for b in row if "directcsv" in b.callback_data)
    assert await ui.run(cb, None, ctx, None)
    file = msg.answer_document.call_args.args[0]
    assert file.filename.startswith("metro-local-direct-starts")
    row, = csv.DictReader(io.StringIO(file.data.decode("utf-8-sig")))
    assert row["starts"] == row["demo_ack"] == "1" and row["provider_import_allowed"] == "false"
    revoke_role(actor, "marketing")
    assert await ui.run(cb, None, ctx, None)
    assert msg.answer_document.await_count == 1 and safe.await_count


@pytest.mark.asyncio
async def test_native_private_direct_review_three_messengers(direct_settings, monkeypatch):
    from unittest.mock import AsyncMock
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services.admin_permissions import set_perm
    from services.messenger import admin_growth_budget
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    from services.roles import ROLE_ADMIN

    def no_provider_calls(*args, **kwargs):
        raise AssertionError("local review cannot contact providers")

    monkeypatch.setattr("requests.post", no_provider_calls)
    monkeypatch.setattr("requests.get", no_provider_calls)
    actor = 853208
    register_user_entry(actor, platform="telegram", external_user_id=str(actor))
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, "admin:growth:autopilot", True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="native-review", creative="one")
    _direct_receipt(link, "vk", 853209, now-timedelta(hours=192), demo_age=10)
    run_event_conversion_bridge_once()
    text = "/adfunding direct-review month 168"
    mount = AsyncMock()
    monkeypatch.setattr(Message, "answer", mount)
    message = Message(message_id=7, date=now, chat=Chat(id=actor, type="private"),
                      from_user=User(id=actor, is_bot=False, first_name="fixture"), text=text)
    await ad_funding_cmd(message)
    tg_text = "\n".join(call.args[0] for call in mount.await_args_list)
    assert "Прямые входы без сайта" in tg_text and "VK: прямых входов 1" in tg_text
    for channel, external in (("vk", actor+3), ("max", actor+4)):
        bridge = issue_bridge_token(actor, target_platform=channel, created_from_platform="telegram",
                                    created_from_external_user_id=str(actor))
        register_user_entry(external, platform=channel, external_user_id=str(external), start_payload="bridge_"+bridge)
        payload = ({"object": {"message": {"from_id": external, "peer_id": external, "text": text}}}
                   if channel == "vk" else {"message": {"sender": {"user_id": external},
                    "recipient": {"chat_type": "dialog"}, "body": {"text": text}}})
        actual, pages = admin_growth_budget.handle_native_budget_command(
            platform=channel, payload=payload, extracted={"external_user_id": str(external)}, text=text)
        assert actual == actor
        report = "\n".join(page.text for page in pages)
        assert "Прямые входы без сайта" in report and "VK: прямых входов 1" in report
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0] == 0


def test_native_review_safe_errors_and_permission(monkeypatch):
    import sqlite3
    from services import growth_conversion_runtime_report as reports

    for error in (sqlite3.OperationalError("private path"), OSError("private path"), RuntimeError("private detail")):
        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(reports, "build_local_creative_review", fail)
        assert reports.build_native_direct_review(staff_id=1, parameters=("month", 168, 0)) == "Данные недоступны, никаких изменений."
    def denied(*args, **kwargs):
        raise PermissionError("revoked")
    monkeypatch.setattr(reports, "build_local_creative_review", denied)
    with pytest.raises(PermissionError):
        reports.build_native_direct_review(staff_id=1, parameters=("month", 168, 0))


@pytest.mark.parametrize("changes", [
    {"mature_starts": 5}, {"items": [{}]}, {"items": [None]}, {"complete": False},
    {"horizon_hours": 7}, {"pending_starts": -1},
])
def test_direct_csv_review_refuses_malformed_aggregate(changes):
    from services.growth_creative_diagnostics import direct_review_items

    summary = {"complete": True, "horizon_hours": 24, "mature_starts": 0, "pending_starts": 0, "items": []}
    assert direct_review_items(summary) == []
    assert direct_review_items({**summary, **changes}) is None


def test_direct_csv_counts_same_receipt_paid_once_with_overlapping_rub_and_xtr(direct_settings, monkeypatch):
    from growth_payment_fixture import fulfill_bound_quote
    from services import growth_conversion_hub
    from services.payments import telegram_stars as stars

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    actor = 853220
    grant_role(actor, "marketing")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now-timedelta(hours=192)
    buyer = _direct_receipt(create_ad_link("organic", campaign="two-providers", creative="one"),
                            "telegram", 853221, start)
    invoice_at = start+timedelta(hours=1)
    monkeypatch.setattr(growth_conversion_hub, "_utc_now", lambda: invoice_at)
    monkeypatch.setattr("services.events._now_utc_iso", lambda: invoice_at.isoformat())
    payload = stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = stars.parse_stars_payload(payload)
    stars.reserve_invoice_measurement(order)
    monkeypatch.setattr(stars, "_utc_iso", lambda: (start+timedelta(hours=10)).isoformat())
    args = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                currency="XTR", telegram_charge_id="csv-direct-stars")
    assert stars.record_successful_stars_payment(**args).completed
    assert stars.record_successful_stars_payment(**args).duplicate
    quote = CheckoutQuote("csv-direct-quote", buyer, "practice_start_7", 12300, "RUB", "telegram", "")
    assert reserve_checkout_quote(quote)
    assert bind_checkout_payment(quote, {"id":"csv-direct-yookassa", "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id, "user_id":str(buyer), "external_user_id":str(buyer),
                    "kind":"tokens", "source":"telegram", "package_id":quote.package_id, "quote_version":"1"}})
    with db() as conn:
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((start+timedelta(hours=2)).isoformat(), quote.intent_id))
    assert fulfill_bound_quote(quote, "csv-direct-yookassa", completed_at=start+timedelta(hours=20)).inserted
    run_event_conversion_bridge_once()
    raw = build_local_conversion_export("all", staff_id=actor, horizon_hours=24, entry_kind="direct")
    row, = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    assert row["starts"] == row["gross_paid_starts"] == row["gross_yookassa_starts_rub"] == row["gross_stars_starts_xtr"] == "1"
    assert row["provider_import_allowed"] == "false"
    assert "csv-direct-yookassa" not in raw.decode() and "csv-direct-stars" not in raw.decode()


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_direct_csv_uses_one_real_utc_window_even_when_clock_rolls_over(channel, direct_settings, monkeypatch):
    from services import growth_autopilot

    now = datetime.now(timezone.utc).replace(microsecond=0)
    before_midnight = (now+timedelta(days=1)).replace(hour=23, minute=59, second=59)
    link = create_ad_link("organic", campaign="timed-direct", creative="one")
    actor = 853222
    grant_role(actor, "marketing")
    _direct_receipt(link, channel, 853223, now-timedelta(hours=48), demo_age=10, tariff_age=25)
    run_event_conversion_bridge_once()
    clocks = []
    def clock():
        clocks.append(True)
        return before_midnight if len(clocks) == 1 else before_midnight+timedelta(seconds=1)
    monkeypatch.setattr(growth_autopilot, "_utc_now", clock)
    raw = build_local_conversion_export("week", staff_id=actor, horizon_hours=24, entry_kind="direct")
    row, = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    assert len(clocks) == 1 and row["period"] == "week"
    assert row["period_start_utc"] == (before_midnight-timedelta(days=7)).isoformat()
    assert row["observed_through_utc"] == before_midnight.isoformat()
    assert row["starts"] == row["demo_ack"] == "1"
    assert row["provider_import_allowed"] == "false"

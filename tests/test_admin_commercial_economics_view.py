from __future__ import annotations

import re

from services.admin_commercial_economics_view import format_commercial_economics
from services.admin_money_clients import money_period_summary, format_money_period, payment_client_card, format_payment_client_card
from services.admin_payment_path import payment_path_report, format_payment_path_report
from services.db import db


def test_maturity_and_cost_render_only_actual_currency_facts():
    data = {"evidence_available": True, "missing_inputs": ["provider_fees", "cohort_cost_and_retention"],
            "currencies": {"RUB": {"gross_captured_minor": 125000, "confirmed_refund_minor": 25000,
                              "net_receipts_before_fees_minor": 100000, "ad_spend_minor": 10001,
                              "provider_fees_minor": None, "cost_minor": 0, "profit_minor": None,
                              "contribution_after_ads_minor": None,
                              "ltv_minor": {"7": "25000.1250", "14": "999999"},
                              "ltv_evidence": {"7": {"status": "verified", "mature_buyers": 4,
                                                     "immature_buyers": 3, "ambiguous_buyers": 0},
                                               "14": {"status": "not_mature", "mature_buyers": 0,
                                                      "immature_buyers": 7, "ambiguous_buyers": 0}}},
                         "XTR": {"gross_captured_minor": 100, "confirmed_refund_minor": 0,
                                 "net_receipts_before_fees_minor": 100,
                                 "ltv_minor": {"7": "25.0000"},
                                 "ltv_evidence": {"7": {"status": "verified", "mature_buyers": 4}}}}}
    text = "\n".join(format_commercial_economics(data))
    assert "Рекламный расход: 100.01 ₽" in text
    assert "переменные затраты: 0 ₽" in text
    assert "Вклад после рекламы: не подтверждено; прибыль: не подтверждено" in text
    assert "7 д: 250.00 ₽, зрелых 4, незрелых 3" in text
    assert "7 д: 25.00 XTR, зрелых 4" in text
    assert "14 д: когорта ещё не созрела, зрелых 0, незрелых 7" in text
    assert "999999" not in text and "не хватает" in text.lower()
    assert "неизвестное не равно нулю" in text
    hidden = "\n".join(format_commercial_economics({"evidence_available": False, "currencies":data["currencies"]}))
    assert "250.00" not in hidden and "100.01" not in hidden


def test_real_local_direct_stars_payment_visible_in_existing_admin_reports(monkeypatch):
    from config.settings import settings
    from services import growth_click_tracking as growth
    from services.admin_ad_links import create_ad_link
    from services.growth_conversion_hub import reserve_stars_invoice_measurement
    from services.messenger.entrypoints import register_user_entry
    from services.payments.telegram_stars import build_stars_payload, parse_stars_payload, record_successful_stars_payment
    from services.practice_package_prices import telegram_stars_price

    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-for-direct-signature")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "0")
    buyer = 771281
    register_user_entry(buyer, platform="telegram", external_user_id=str(buyer))
    link = create_ad_link("yandex_direct", campaign="direct_admin", creative="one",
                          dimensions={"ad_placement": "max", "campaign_id": "42", "creative_id": "7"})
    prompt = growth.handle_direct_measurement_entry(buyer, platform="telegram", payload="acq_"+link["payload"])
    token = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", prompt).group(1)
    assert "включён" in growth.handle_direct_measurement_entry(buyer, platform="telegram", payload=token)
    invoice = build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = parse_stars_payload(invoice)
    reserve_stars_invoice_measurement(user_id=buyer, invoice_reference=order.invoice_reference)
    amount = telegram_stars_price("practice_start_7")
    assert record_successful_stars_payment(user_id=buyer, payload=invoice, total_amount=amount, currency="XTR",
                                          telegram_charge_id="synthetic-ui-direct-stars").completed
    with db() as conn:
        pid = conn.execute("SELECT id FROM payments WHERE telegram_charge_id=?", ("synthetic-ui-direct-stars",)).fetchone()[0]
    card = payment_client_card(pid)
    assert card["verified_entry"]["entry_kind"] == "direct_bot"
    text = format_payment_client_card(card)
    assert "прямой вход в бот, без сайта" in text
    assert "yandex_direct → max → telegram" in text
    assert f"Сумма в платёжной записи: {amount} XTR" in text
    assert invoice not in text and token not in text and "growth-measurement:" not in text
    path = payment_path_report("all")
    assert next(row for row in path["rows"] if row["payment_id"] == pid)["verified_entry"] == card["verified_entry"]
    assert "прямой вход в бот, без сайта" in format_payment_path_report(path)
    summary = money_period_summary("all")
    assert summary["amount"] is None
    assert f"XTR: получено {amount} XTR" in format_money_period(summary)
    growth.withdraw_local_measurement(buyer, platform="telegram")
    assert payment_client_card(pid)["verified_entry"] is None
    assert "Связь конкретной оплаты с рекламным входом: не подтверждена" in format_payment_client_card(payment_client_card(pid))


def test_old_report_without_maturity_fields_never_guesses_ltv():
    text = "\n".join(format_commercial_economics({"evidence_available":True,
                    "currencies":{"RUB":{"ltv_minor":{"7":"789000"}}}}))
    assert "7890" not in text
    assert "7 д: не подтверждено" in text


def test_legacy_attribution_filters_sensitive_raw_strings():
    from services.admin_money_clients import _attribution_from_event
    from services.admin_payment_path import safe_historical_attribution
    meta = {"source":"https://example.test/secret?token=abcdef", "campaign":"gift_private-token",
            "creative":"mail@example.test","cost":"79991112233"}
    assert set(safe_historical_attribution(meta).values()) == {"не подключено"}
    assert set(_attribution_from_event({"meta": meta}).values()) == {"не подключено"}
    assert "secret" not in repr(_attribution_from_event({"meta":meta}))
    assert safe_historical_attribution({"source": "vk_ads", "campaign": "may", "creative": "ad_3", "cost":"340 RUB"}) == {
        "source":"vk_ads", "campaign":"may", "creative":"ad_3", "ad_spend":"340 RUB",
    }


async def _long_report_callback(monkeypatch, module, callback_data, provider_name, source_fn):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from aiogram.types import CallbackQuery, Chat, Message, User
    user = User(id=700, is_bot=False, first_name="staff")
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=700, type="private"), from_user=user, text="admin")
    cb = CallbackQuery(id="callback", from_user=user, chat_instance="local", data=callback_data, message=message)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(module, provider_name, source_fn)
    await module.run(cb, object(), SimpleNamespace(staff_kb=None), None)
    pages = [edit.await_args.args[0], *(call.args[0] for call in answer.await_args_list)]
    assert len(pages) > 1
    assert all(len(page.encode("utf-16-le")) // 2 <= 4096 for page in pages)
    assert "tail-proof" in pages[-1]
    assert edit.await_args.kwargs["reply_markup"] is not None


def test_long_money_and_payment_path_callbacks_use_real_pagination(monkeypatch):
    import asyncio
    from handlers.admin_reports import money_clients, funnel
    text = ("📒 Доказательство " + "x"*70 + "\n") * 180 + "tail-proof"
    monkeypatch.setattr(money_clients, "format_money_period", lambda _: text)
    asyncio.run(_long_report_callback(monkeypatch, money_clients, "admin:money:all", "money_period_summary", lambda *_a, **_kw: {"rows": []}))
    monkeypatch.setattr(money_clients, "format_payment_client_card", lambda _: text)
    asyncio.run(_long_report_callback(monkeypatch, money_clients, "admin:money:payment:42", "payment_client_card", lambda *_a, **_kw: {}))
    monkeypatch.setattr(funnel, "format_payment_path_report", lambda _: text)
    asyncio.run(_long_report_callback(monkeypatch, funnel, "admin:funnel", "payment_path_report", lambda *_a, **_kw: {"rows": []}))

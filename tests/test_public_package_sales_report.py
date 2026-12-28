from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from handlers import admin_inline
from handlers.admin_tariffs import package_prices
from handlers.admin_tariffs.ui import _tariffs_menu_kb
from services.admin_permissions import set_perm
from services.admin_tariffs import build_public_package_sales_report
from services.db import db
from services.payments.reconciliation import record_yookassa_webhook
from services.payments.telegram_stars import build_stars_payload, record_successful_stars_payment
from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote
from services.payments.yookassa_refunds import record_yookassa_refund
from services.practice_package_prices import change_price, current_price
from services.roles import grant_role, revoke_role

PACKAGE = "practice_start_7"
ADMIN = 781011
BUYER = 781012


@pytest.fixture(autouse=True)
def prices(monkeypatch):
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", "1500")


def _invoice(pid, *, user=BUYER, package=PACKAGE, amount=249900, quote=True, status="succeeded"):
    terms = CheckoutQuote("intent-" + pid, user, package, amount, "RUB", "max", "")
    obj = {"id": pid, "status": status, "amount": {"currency": "RUB", "value": f"{amount//100}.{amount%100:02d}"},
           "metadata": {"kind": "tokens", "package_id": package, "user_id": str(user),
                        "external_user_id": str(user), "source": "max"}}
    if quote:
        obj["metadata"].update(quote_version="1", intent_id=terms.intent_id)
        assert reserve_checkout_quote(terms)
        assert bind_checkout_payment(terms, obj)
    notification = {"event": "payment." + status, "object": obj}
    result = record_yookassa_webhook(notification)
    return notification, result


def _stars(charge, payload, price, buyer=BUYER):
    return record_successful_stars_payment(user_id=buyer, payload=payload, total_amount=price,
                                           currency="XTR", telegram_charge_id=charge)


def test_same_package_sales_use_exact_charged_prices_and_refund_state():
    grant_role(ADMIN, "admin")
    old_stars = build_stars_payload(buyer_user_id=BUYER, package_id=PACKAGE)
    old, success = _invoice("old")
    assert success.side_effects_done
    assert record_yookassa_webhook(old).side_effects_done  # replay is not a new sale
    assert change_price(PACKAGE, expected=current_price(PACKAGE), rub=3199, xtr=1900, changed_by=ADMIN)
    assert _stars("old-stars", old_stars, 1500).completed
    assert _stars("old-stars", old_stars, 1500).duplicate
    assert _stars("new-stars", build_stars_payload(buyer_user_id=BUYER, package_id=PACKAGE, unique_invoice=True), 1900).completed
    assert _invoice("new", amount=319900)[1].side_effects_done
    assert _invoice("pending", amount=319900, status="pending")[1].side_effects_done is False
    reversed_payment, result = _invoice("refund", amount=319900, user=BUYER+1)
    assert result.side_effects_done
    refunded = record_yookassa_refund({"event": "refund.succeeded", "object": {
        "id": "test-refund", "status": "succeeded", "payment_id": "refund",
        "amount": {"currency": "RUB", "value": "3199.00"}}})
    assert refunded.processing_status == "refunded"
    assert record_yookassa_webhook(reversed_payment).processing_status == "refunded"
    _invoice("legacy", amount=319900, quote=False)
    assert _invoice("foreign", package="practice_60", amount=419900)[1].side_effects_done
    assert _invoice("old-period", amount=319900)[1].side_effects_done
    with db() as conn:
        old_date = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
        conn.execute("UPDATE payments SET created_at=? WHERE provider_charge_id='old-period'", (old_date,))
    text = build_public_package_sales_report(PACKAGE, days=7, staff_id=ADMIN)
    assert "Текущая цена: 3199 ₽ / 1900 Stars" in text
    assert "RUB: 2 выполненных покупок · 5698.00 ₽" in text
    assert "XTR: 2 выполненных покупок · 3400 Stars" in text
    assert "2499.00 ₽ × 1" in text and "1500 Stars × 1" in text
    assert "не подтверждены/не выполнены 1; возврат или сверка возврата 1" in text
    assert "во всём выбранном периоде: 1" in text
    assert str(BUYER) not in text and "intent-old" not in text
    assert "RUB: 3 выполненных покупок · 8897.00 ₽" in build_public_package_sales_report(PACKAGE, days=30, staff_id=ADMIN)


def test_unbound_corrupt_or_denied_report_does_not_inflate_revenue(monkeypatch):
    grant_role(ADMIN, "admin")
    assert _invoice("mismatch")[1].side_effects_done
    with db() as conn:
        conn.execute("UPDATE payments SET amount=1 WHERE provider_charge_id='mismatch'")
    assert _stars("bad-stars", build_stars_payload(buyer_user_id=BUYER, package_id=PACKAGE), 1500).completed
    with db() as conn:
        conn.execute("UPDATE payments SET user_id=? WHERE telegram_charge_id='bad-stars'", (BUYER+1,))
    text = build_public_package_sales_report(PACKAGE, days=7, staff_id=ADMIN)
    assert "RUB: 0 выполненных покупок" in text and "XTR: 0 выполненных покупок" in text
    assert "во всём выбранном периоде: 2" in text
    with pytest.raises(ValueError):
        build_public_package_sales_report(PACKAGE, days=10, staff_id=ADMIN)
    from services import admin_tariffs
    original = admin_tariffs._package_sales_rows
    def revoked(*, days):
        rows = original(days=days)
        revoke_role(ADMIN, "admin")
        return rows
    monkeypatch.setattr(admin_tariffs, "_package_sales_rows", revoked)
    with pytest.raises(PermissionError):
        build_public_package_sales_report(PACKAGE, days=7, staff_id=ADMIN)


@pytest.mark.asyncio
async def test_real_admin_gate_menu_browse_and_revoked_permission(monkeypatch):
    grant_role(ADMIN, "admin")
    _invoice("callback")
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=ADMIN, user_id=ADMIN))
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(type="private")
    actor = SimpleNamespace(id=ADMIN)
    safe = AsyncMock()
    monkeypatch.setattr(admin_inline, "safe_answer_callback", safe)
    monkeypatch.setattr(package_prices, "safe_answer_callback", safe)
    edit = AsyncMock()
    monkeypatch.setattr(package_prices, "safe_edit_admin", edit)
    async def click(data):
        await admin_inline.admin_gate(SimpleNamespace(data=data, from_user=actor, message=message), state)

    menu = next(b.callback_data for row in _tariffs_menu_kb().inline_keyboard for b in row if "sales" in b.callback_data)
    await click(menu)
    assert "Выберите публичный пакет" in edit.await_args.args[2]
    pick = next(b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row if PACKAGE in b.callback_data)
    await click(pick)
    assert "RUB: 1 выполненных покупок" in edit.await_args.args[2]
    seven_days = edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await click(seven_days)
    assert "Последние 7 дней" in edit.await_args.args[2]
    count = edit.await_count
    message.chat.type = "group"
    await click(pick)
    assert edit.await_count == count and "личном чате" in safe.await_args.args[1]
    message.chat.type = "private"
    await click("admin:tariffs:public:sales:bad:7")
    assert edit.await_count == count and "Некорректный" in safe.await_args.args[1]
    set_perm(ADMIN, "admin:tariffs", False)
    await click(pick)
    assert edit.await_count == count and "Доступ" in safe.await_args.args[1]


def test_bounded_report_fails_instead_of_showing_truncated_totals(monkeypatch):
    grant_role(ADMIN, "admin")
    from services import admin_tariffs
    monkeypatch.setattr(admin_tariffs, "_package_sales_rows", lambda **kwargs: [None] * 5001)
    with pytest.raises(ValueError, match="короткий период"):
        build_public_package_sales_report(PACKAGE, days=90, staff_id=ADMIN)


def test_gift_is_counted_once_and_removed_after_confirmed_refund():
    from services.gift_claims import create_gift_checkout_token
    from services.payments.telegram_stars_refunds import (
        claim_stars_refund_attempt, complete_stars_refund, mark_stars_refund_provider_succeeded, prepare_stars_refund, preview_stars_refund,
    )

    grant_role(ADMIN, "admin")
    token = create_gift_checkout_token(buyer_user_id=BUYER, package_id=PACKAGE, source_platform="telegram")
    payload = build_stars_payload(buyer_user_id=BUYER, package_id=PACKAGE, gift_token=token, unique_invoice=True)
    assert _stars("gift-charge", payload, 1500).completed
    text = build_public_package_sales_report(PACKAGE, days=30, staff_id=ADMIN)
    assert "XTR: 1 выполненных покупок · 1500 Stars" in text
    assert token not in text and "gift-charge" not in text
    prepare_stars_refund("gift-charge", requested_by=ADMIN)
    provider_claim = claim_stars_refund_attempt("gift-charge", attempt=preview_stars_refund("gift-charge").attempt)
    mark_stars_refund_provider_succeeded("gift-charge", attempt=provider_claim.attempt)
    assert complete_stars_refund("gift-charge").status == "completed"
    assert _stars("gift-charge", payload, 1500).refund_status == "completed"
    text = build_public_package_sales_report(PACKAGE, days=30, staff_id=ADMIN)
    assert "XTR: 0 выполненных покупок" in text
    assert "возврат или сверка возврата 1" in text


@pytest.mark.asyncio
async def test_reports_available_in_parity_mode_and_errors_do_not_render_zero(monkeypatch):
    from services import admin_tariffs
    from handlers.admin_tariffs.common import TariffsCtx
    import sqlite3

    grant_role(ADMIN, "admin")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "buyer_parity")
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=ADMIN, user_id=ADMIN))
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(type="private")
    safe, edit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(package_prices, "safe_answer_callback", safe)
    monkeypatch.setattr(package_prices, "safe_edit_admin", edit)
    cb = SimpleNamespace(message=message, from_user=SimpleNamespace(id=ADMIN))
    from handlers.admin_tariffs.callbacks import handle_tariffs_callback
    data = f"admin:tariffs:public:sales:{PACKAGE}:30"
    ctx = TariffsCtx(False, True, None)
    assert await handle_tariffs_callback(cb, state, data, ctx)
    assert "RUB: 0 выполненных покупок" in edit.await_args.args[2]
    count = edit.await_count
    assert await handle_tariffs_callback(cb, state, data.replace(":30", ":bad"), ctx)
    assert edit.await_count == count and "Некорректный период" in safe.await_args.args[1]
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("sensitive path")
    monkeypatch.setattr(admin_tariffs, "_package_sales_rows", fail)
    assert await handle_tariffs_callback(cb, state, data, ctx)
    assert edit.await_count == count and "Состояние неизвестно" in safe.await_args.args[1]
    assert "sensitive path" not in safe.await_args.args[1]
    def unavailable(*args, **kwargs):
        raise RuntimeError("internal detail")
    monkeypatch.setattr(admin_tariffs, "_package_sales_rows", unavailable)
    assert await handle_tariffs_callback(cb, state, data, ctx)
    assert edit.await_count == count and "временно недоступен" in safe.await_args.args[1]
    assert "internal detail" not in safe.await_args.args[1]
    monkeypatch.setattr(admin_tariffs, "_package_sales_rows", lambda **kwargs: [None]*5001)
    assert await handle_tariffs_callback(cb, state, data, ctx)
    assert "Слишком много платежей" in safe.await_args.args[1]
    revoke_role(ADMIN, "admin")
    assert await handle_tariffs_callback(cb, state, data, ctx)
    assert "Нет доступа" in safe.await_args.args[1]
    assert edit.await_count == count


def test_long_price_history_is_summarized_without_losing_totals():
    grant_role(ADMIN, "admin")
    for number in range(9):
        assert _invoice(f"price-{number}", amount=(2500+number)*100)[1].side_effects_done
    report = build_public_package_sales_report(PACKAGE, days=90, staff_id=ADMIN)
    assert "RUB: 9 выполненных покупок · 22536.00 ₽" in report
    assert "ещё 1 цен (включены в итог)" in report
    with pytest.raises(ValueError):
        build_public_package_sales_report("practice_5", days=30, staff_id=ADMIN)
    with db() as conn:
        conn.execute("UPDATE payments SET amount=0 WHERE provider_charge_id='price-0'")
        conn.execute("UPDATE payments SET currency='USD' WHERE provider_charge_id='price-1'")
        conn.execute("UPDATE payments SET payload='malformed' WHERE provider_charge_id='price-2'")
    report = build_public_package_sales_report(PACKAGE, days=90, staff_id=ADMIN)
    assert "во всём выбранном периоде: 3" in report

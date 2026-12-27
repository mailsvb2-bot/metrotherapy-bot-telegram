from __future__ import annotations

from types import SimpleNamespace

import pytest
from handlers import payments as payment_handlers
from services.payments.stars_invoice_transport import _invoice_keyboard, _invoice_message_text
from services.payments.terms import payment_terms_keyboard
from services.payments.ui import kb_tariffs, kb_telegram_payment_methods


TOPUP_URL = "tg://stars_topup?balance=1500&purpose=metrotherapy_practice_start_7"


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _callback(markup, prefix: str) -> str:
    return next(
        str(button.callback_data)
        for button in _buttons(markup)
        if button.callback_data and str(button.callback_data).startswith(prefix)
    )


def test_personal_purchase_journey_tops_up_before_invoice(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_YOOKASSA_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    package_id = "practice_start_7"

    tariffs = kb_tariffs(user_id=730001)
    assert _callback(tariffs, "pay:methods:") == f"pay:methods:{package_id}"

    methods = kb_telegram_payment_methods(user_id=730001, package_id=package_id)
    method_buttons = _buttons(methods)
    assert method_buttons[0].callback_data == f"stars:terms:{package_id}"
    assert method_buttons[1].url == TOPUP_URL
    assert method_buttons[2].callback_data == f"stars:terms:{package_id}"
    assert all("ЮKassa" not in button.text for button in method_buttons)

    terms = payment_terms_keyboard(package_id=package_id, as_gift=False)
    assert _callback(terms, "stars:buy:") == f"stars:buy:{package_id}"
    assert _callback(terms, "pay:methods:") == f"pay:methods:{package_id}"

    invoice = _invoice_keyboard(
        url="https://t.me/$invoice-personal",
        amount_xtr=1500,
        package_id=package_id,
        as_gift=False,
    )
    invoice_buttons = _buttons(invoice)
    assert len(invoice_buttons) == 2
    assert invoice_buttons[0].url == "https://t.me/$invoice-personal"
    assert invoice_buttons[1].callback_data == f"pay:methods:{package_id}"
    assert all(button.url != TOPUP_URL for button in invoice_buttons)

    help_text = _invoice_message_text(amount_xtr=1500)
    assert "окончательное подтверждение" in help_text
    assert "спишутся только после" in help_text
    assert "Сначала купить Stars" in help_text
    assert "PremiumBot" not in help_text


def test_gift_purchase_journey_keeps_gift_context(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_YOOKASSA_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    package_id = "practice_start_7"

    methods = kb_telegram_payment_methods(user_id=730002, package_id=package_id, gift=True)
    method_buttons = _buttons(methods)
    assert method_buttons[0].callback_data == f"stars:gift_terms:{package_id}"
    assert method_buttons[1].url == TOPUP_URL
    assert method_buttons[2].callback_data == f"stars:gift_terms:{package_id}"

    terms = payment_terms_keyboard(package_id=package_id, as_gift=True)
    assert _callback(terms, "stars:gift:") == f"stars:gift:{package_id}"
    assert _callback(terms, "pay:gift_methods:") == f"pay:gift_methods:{package_id}"

    invoice = _invoice_keyboard(
        url="https://t.me/$invoice-gift",
        amount_xtr=1500,
        package_id=package_id,
        as_gift=True,
    )
    invoice_buttons = _buttons(invoice)
    assert len(invoice_buttons) == 2
    assert invoice_buttons[0].text == "⭐ Оплатить подарок — 1 500 Stars"
    assert invoice_buttons[1].callback_data == f"pay:gift_methods:{package_id}"


@pytest.mark.asyncio
async def test_after_stars_are_ready_personal_invoice_can_be_recreated(monkeypatch) -> None:
    sent: list[tuple[str, bool, int]] = []

    async def fake_safe_answer(_cb, *_args, **_kwargs):
        return None

    async def fake_send(_message, *, package_id: str, as_gift: bool = False, payer_user=None):
        assert payer_user is not None
        sent.append((package_id, as_gift, payer_user.id))
        return ""

    payer = SimpleNamespace(id=730001, is_bot=False)
    message = SimpleNamespace(answer=lambda *_args, **_kwargs: None,
                              from_user=SimpleNamespace(id=999999, is_bot=True),
                              chat=SimpleNamespace(id=payer.id, type="private"))
    cb = SimpleNamespace(data="stars:buy:practice_start_7", from_user=payer)
    monkeypatch.setattr(payment_handlers, "safe_answer_callback", fake_safe_answer)
    monkeypatch.setattr(payment_handlers, "_callback_message", lambda _cb: message)
    monkeypatch.setattr(payment_handlers, "send_stars_invoice", fake_send)

    await payment_handlers._send_stars_from_callback(cb, as_gift=False)
    await payment_handlers._send_stars_from_callback(cb, as_gift=False)

    assert sent == [
        ("practice_start_7", False, 730001),
        ("practice_start_7", False, 730001),
    ]


@pytest.mark.asyncio
async def test_after_stars_are_ready_gift_invoice_can_be_created(monkeypatch) -> None:
    sent: list[tuple[str, bool, int]] = []

    async def fake_safe_answer(_cb, *_args, **_kwargs):
        return None

    async def fake_send(_message, *, package_id: str, as_gift: bool = False, payer_user=None):
        assert payer_user is not None
        sent.append((package_id, as_gift, payer_user.id))
        return "gift_test"

    payer = SimpleNamespace(id=730002, is_bot=False)
    message = SimpleNamespace(answer=lambda *_args, **_kwargs: None,
                              from_user=SimpleNamespace(id=999999, is_bot=True),
                              chat=SimpleNamespace(id=payer.id, type="private"))
    cb = SimpleNamespace(data="stars:gift:practice_start_7", from_user=payer)
    monkeypatch.setattr(payment_handlers, "safe_answer_callback", fake_safe_answer)
    monkeypatch.setattr(payment_handlers, "_callback_message", lambda _cb: message)
    monkeypatch.setattr(payment_handlers, "send_stars_invoice", fake_send)

    await payment_handlers._send_stars_from_callback(cb, as_gift=True)

    assert sent == [("practice_start_7", True, 730002)]

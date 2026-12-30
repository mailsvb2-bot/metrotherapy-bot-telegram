from __future__ import annotations

import asyncio

from aiogram.types import CallbackQuery, Message

from handlers.telegram_actor import private_telegram_account
from services.events import log_event, record_confirmed_tariff_surface
from services.personalization import get_preface
from services.payments.ui import kb_back, kb_tariffs

_LEGACY_PAYMENT_DISABLED = (
    "Этот старый способ оплаты отключён. Откройте тарифы заново и выберите актуальный пакет."
)


def _callback_message(cb: CallbackQuery) -> Message | None:
    message = cb.message
    return message if isinstance(message, Message) else None


def _callback_user_id(cb: CallbackQuery) -> int:
    user = cb.from_user
    return int(user.id)


def _confirmed_telegram_surface(receipt: object, *, actor_id: int) -> bool:
    if not isinstance(receipt, Message):
        return False
    return (type(receipt.message_id) is int and receipt.message_id > 0
            and receipt.chat.type == "private" and receipt.chat.id == actor_id)


async def _record_accepted_surface(receipt: object, *, account_id: int, actor_id: int) -> None:
    if _confirmed_telegram_surface(receipt, actor_id=actor_id):
        await asyncio.to_thread(record_confirmed_tariff_surface, account_id,
                                platform="telegram", external_user_id=str(actor_id))


async def cmd_subscribe(message: Message) -> None:
    actor = message.from_user
    user_id = await private_telegram_account(message, actor)
    if user_id is None or actor is None:
        return
    receipt = await message.answer("💳 Тарифы:", reply_markup=kb_tariffs(user_id))
    await _record_accepted_surface(receipt, account_id=user_id, actor_id=actor.id)


async def sub_menu(cb: CallbackQuery) -> None:
    """Show the canonical public package checkout surface."""
    message = _callback_message(cb)
    user_id = await private_telegram_account(message, cb.from_user)
    if message is None or user_id is None:
        return

    preface = await asyncio.to_thread(get_preface, user_id, "sub")
    text = f"{preface}💳 Выберите пакет практик:"
    receipt = await message.edit_text(text, reply_markup=kb_tariffs(user_id))
    await _record_accepted_surface(receipt, account_id=user_id, actor_id=cb.from_user.id)


async def sub_pick(cb: CallbackQuery) -> None:
    """Legacy Telegram invoice tariff picker: intentionally disabled."""
    message = _callback_message(cb)
    if message is None:
        return

    user_id = _callback_user_id(cb)
    log_event(user_id, "legacy_payment_callback_blocked", {"stage": "sub_pick"})
    await message.answer(_LEGACY_PAYMENT_DISABLED, reply_markup=kb_back("sub:menu"))


async def pay_selected(cb: CallbackQuery) -> None:
    """Legacy Telegram invoice payment: intentionally disabled."""
    message = _callback_message(cb)
    if message is None:
        return

    user_id = _callback_user_id(cb)
    log_event(user_id, "legacy_payment_callback_blocked", {"stage": "pay_selected"})
    await message.answer(_LEGACY_PAYMENT_DISABLED, reply_markup=kb_back("sub:menu"))

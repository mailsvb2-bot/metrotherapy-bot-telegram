from __future__ import annotations

import asyncio

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.telegram_actor import private_telegram_account
from keyboards.inline import kb_mood_scale, kb_practice_rhythm
from runtime.messenger_senders import TelegramBotSender
from services.messenger.audio_delivery import send_next_audio_to_user
from services.messenger.outbound import SenderRegistry, UnsupportedMessengerDelivery
from services.payments.ui import kb_tariffs
from services.practice_journey import paid_route_summary, start_or_resume_paid_practice
from services.practice_token_contract import VALID_DELIVERY_MODES
from services.practice_tokens import render_rhythm_text, set_delivery_mode

router = Router()


def _callback_message(cb: CallbackQuery) -> Message | None:
    return cb.message if isinstance(cb.message, Message) else None


def _registry(bot: Bot) -> SenderRegistry:
    return SenderRegistry(telegram=TelegramBotSender(bot))


def _route_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎧 Продолжить маршрут", callback_data="practice:continue")],
            [InlineKeyboardButton(text="🕒 Ритм практик", callback_data="practice:rhythm")],
            [InlineKeyboardButton(text="💳 Пакеты практик", callback_data="sub:menu")],
            [InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings:menu")],
            [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu:main")],
        ]
    )


@router.callback_query(F.data == "full")
async def full_access(cb: CallbackQuery) -> None:
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    if message is None:
        return

    user_id = await private_telegram_account(message, cb.from_user)
    if user_id is None:
        return
    await message.answer(
        paid_route_summary(user_id),
        reply_markup=_route_keyboard(),
    )


@router.callback_query(F.data == "practice:rhythm")
async def practice_rhythm(cb: CallbackQuery) -> None:
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    if message is None:
        return
    user_id = await private_telegram_account(message, cb.from_user)
    if user_id is None:
        return
    rhythm_text = await asyncio.to_thread(render_rhythm_text, user_id)
    await message.answer(
        rhythm_text,
        reply_markup=kb_practice_rhythm(),
    )


@router.callback_query(F.data.startswith("practice:rhythm:set:"))
async def practice_rhythm_set(cb: CallbackQuery) -> None:
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    data = str(cb.data or "")
    if message is None:
        return
    mode = data.rsplit(":", 1)[-1]
    if mode not in VALID_DELIVERY_MODES:
        await message.answer("Не удалось распознать ритм практик.", reply_markup=kb_practice_rhythm())
        return
    user_id = await private_telegram_account(message, cb.from_user)
    if user_id is None:
        return
    await asyncio.to_thread(set_delivery_mode, user_id, mode)
    rhythm_text = await asyncio.to_thread(render_rhythm_text, user_id)
    await message.answer(
        "✅ Ритм обновлён.\n\n" + rhythm_text,
        reply_markup=kb_practice_rhythm(),
    )


@router.callback_query(F.data == "practice:continue")
async def continue_paid_practice(cb: CallbackQuery) -> None:
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    bot = cb.bot
    if message is None or bot is None:
        return

    user_id = await private_telegram_account(message, cb.from_user)
    if user_id is None:
        return
    start = start_or_resume_paid_practice(user_id)

    if start.ready_for_pre_score:
        await message.answer(
            start.message,
            reply_markup=kb_mood_scale(int(start.session_id), stage="pre"),
        )
        return

    if start.status == "pending_audio":
        try:
            delivery = await send_next_audio_to_user(
                user_id,
                senders=_registry(bot),
                telegram_bot=bot,
                target_platform="telegram",
                fallback="telegram",
                expected_external_user_id=str(cb.from_user.id),
            )
        except UnsupportedMessengerDelivery:
            await message.answer("⚠️ Не удалось повторно отправить текущее аудио. Попробуйте ещё раз.")
            return
        await message.answer(delivery.message, reply_markup=_route_keyboard())
        return

    if start.status == "insufficient_balance":
        await message.answer(start.message, reply_markup=kb_tariffs(user_id))
        return

    await message.answer(start.message, reply_markup=_route_keyboard())

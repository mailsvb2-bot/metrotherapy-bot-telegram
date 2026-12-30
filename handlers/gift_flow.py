from __future__ import annotations

import asyncio

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from services.gifts import LegacyGiftResult, legacy_gift_for_private_actor
from handlers.payments import kb_after_paid  # reuse existing keyboard

from core.callback_utils import safe_answer_callback
router = Router()


def _callback_message(cb: CallbackQuery) -> Message | None:
    message = cb.message
    return message if isinstance(message, Message) else None


def _callback_user_id(cb: CallbackQuery) -> int:
    user = cb.from_user
    return int(user.id)


def _message_user_id(message: Message) -> int | None:
    user = message.from_user
    return int(user.id) if user is not None else None


def _gift_code(cb: CallbackQuery, prefix: str) -> str | None:
    data = cb.data
    if not data or not data.startswith(prefix):
        return None
    return data.split(":", 2)[2].strip()


def _kb_intro(code: str) -> InlineKeyboardMarkup:
    """Клавиатура первого экрана подарка."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Как это работает", callback_data=f"gift:how:{code}")],
        [InlineKeyboardButton(text="Принять подарок", callback_data=f"gift:accept:{code}")],
        [InlineKeyboardButton(text="Выбрать время", callback_data=f"gift:time:{code}")],
    ])

def _kb_to_time(code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Выбрать удобное время", callback_data=f"gift:time:{code}")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:main")],
    ])

GIFT_INTRO = (
    "🎁 *Вам подарили «Метротерапию»*\n\n"
    "Это подарок от человека, который хотел, чтобы в вашей дороге стало больше спокойствия и ясности.\n\n"
    "Метротерапия — это не медитация и не «занятие собой».\n"
    "Вы просто едете по своим делам — а в дороге с вами происходит работа.\n\n"
    "Это переобучение нервной системы через *ритм повседневности*."
)

GIFT_EXPLAIN = (
    "Как это работает:\n\n"
    "• вы *ничего не планируете*\n"
    "• вы *никуда специально не идёте*\n"
    "• вы *не «занимаетесь собой»*\n\n"
    "В привычное время дороги вам будет приходить аудио.\n"
    "Дорога остаётся дорогой — но состояние начинает меняться."
)


def _private_actor(message: Message, user) -> bool:
    return (user is not None and getattr(user, "is_bot", None) is False
            and type(user.id) is int and user.id > 0
            and getattr(message.chat, "type", None) == "private"
            and getattr(message.chat, "id", None) == user.id)


def _gift_intro_state(code: str, user_id: int) -> LegacyGiftResult:
    return legacy_gift_for_private_actor(code, user_id, activate=False)


def _accept_gift_state(code: str, uid: int) -> LegacyGiftResult:
    return legacy_gift_for_private_actor(code, uid, activate=True)


async def send_gift_intro(message: Message, code: str) -> None:
    user_id = _message_user_id(message)
    if user_id is None or not _private_actor(message, message.from_user):
        return

    result = await asyncio.to_thread(_gift_intro_state, code, user_id)
    if not result.ok:
        await message.answer(result.message)
        return
    await message.answer(GIFT_INTRO, reply_markup=_kb_intro(code), parse_mode="Markdown")


@router.callback_query(F.data.startswith("gift:how:"))
async def gift_how(cb: CallbackQuery):
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    code = _gift_code(cb, "gift:how:")
    if message is None or code is None or not _private_actor(message, cb.from_user):
        return

    await message.answer(GIFT_EXPLAIN, reply_markup=_kb_intro(code), parse_mode="Markdown")

@router.callback_query(F.data.startswith("gift:accept:"))
async def gift_accept(cb: CallbackQuery):
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    code = _gift_code(cb, "gift:accept:")
    if message is None or code is None or not _private_actor(message, cb.from_user):
        return

    uid = _callback_user_id(cb)

    result = await asyncio.to_thread(_accept_gift_state, code, uid)
    if result.ok:
        # show explain + go time
        try:
            await message.edit_text(result.message + "\n\n" + GIFT_EXPLAIN, reply_markup=_kb_to_time(code), parse_mode="Markdown")
        except TelegramBadRequest:
            await message.answer(result.message + "\n\n" + GIFT_EXPLAIN, reply_markup=_kb_to_time(code), parse_mode="Markdown")
        return
    # if invalid or already activated
    await message.answer(result.message)

@router.callback_query(F.data.startswith("gift:later:"))
async def gift_later(cb: CallbackQuery):
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    code = _gift_code(cb, "gift:later:")
    if message is None or code is None or not _private_actor(message, cb.from_user):
        return

    await message.answer("Хорошо. Когда будете готовы — просто нажмите «Принять подарок» по этой ссылке снова.", reply_markup=None)

@router.callback_query(F.data.startswith("gift:time:"))
async def gift_time(cb: CallbackQuery):
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    code = _gift_code(cb, "gift:time:")
    if message is None or code is None or not _private_actor(message, cb.from_user):
        return

    uid = _callback_user_id(cb)

    result = await asyncio.to_thread(_accept_gift_state, code, uid)
    if not result.ok:
        await message.answer(result.message)
        return
    if result.account_id != uid:
        await message.answer(result.message + "\nОткройте настройки в связанном профиле.")
        return
    await message.answer(
        result.message + "\n\nНазначьте удобное время получения утреннего и вечернего транса.",
        reply_markup=kb_after_paid(),
    )

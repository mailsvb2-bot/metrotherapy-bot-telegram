from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from core.callback_utils import safe_answer_callback
from handlers.telegram_actor import private_telegram_account
from core.time_utils import utc_now
from services.events import log_event
from services.jobs import enqueue_post_prompt
from services.messenger.audio_progress import confirm_pending_audio_delivery
from services.mood import get_session
from services.mood_text_flow import find_pending_post_session_id

router = Router()
log = logging.getLogger(__name__)


def _callback_message(cb: CallbackQuery) -> Message | None:
    return cb.message if isinstance(cb.message, Message) else None


@router.callback_query(F.data.regexp(r"^mood:done:\d+$"))
async def mood_done(cb: CallbackQuery) -> None:
    """Confirm only the current user's delivered session and schedule POST score."""

    await safe_answer_callback(cb)
    message = _callback_message(cb)
    parts = str(cb.data or "").split(":")
    if len(parts) != 3:
        return
    try:
        session_id = int(parts[2])
    except ValueError:
        return

    user_id = await private_telegram_account(message, cb.from_user)
    if user_id is None:
        return
    session = await asyncio.to_thread(get_session, session_id)
    if session is None:
        if message is not None:
            await message.answer("ℹ️ Эта кнопка устарела. Откройте текущий маршрут заново.")
        return
    if int(session.user_id) != user_id:
        log_event(
            user_id,
            "foreign_mood_done_rejected",
            {"session_id": session_id, "owner_user_id": int(session.user_id)},
        )
        if message is not None:
            await message.answer("ℹ️ Эта кнопка относится к другой сессии и не может быть использована.")
        return
    if int(session.audio_sent or 0) != 1:
        if message is not None:
            await message.answer("ℹ️ Аудио по этой сессии ещё не было отправлено.")
        return

    if session.post_score is not None:
        if message is not None:
            await message.answer("ℹ️ Оценка ПОСЛЕ уже сохранена.")
        return
    if await asyncio.to_thread(find_pending_post_session_id, user_id) != session_id:
        if message is not None:
            await message.answer("ℹ️ Эта кнопка устарела. Откройте текущую практику.")
        return

    sequence_key = "demo" if str(session.source or "") == "demo" else "full_series"
    await asyncio.to_thread(
        confirm_pending_audio_delivery, user_id,
        platform="telegram",
        sequence_key=sequence_key,
    )

    run_at_dt = utc_now().replace(microsecond=0) + timedelta(seconds=1)
    await asyncio.to_thread(enqueue_post_prompt, user_id, session_id, run_at_dt.isoformat())
    log.debug("post prompt queued or already present user_id=%s session_id=%s", user_id, session_id)

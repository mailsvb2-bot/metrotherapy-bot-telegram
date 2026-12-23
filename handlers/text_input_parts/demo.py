from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from core.callback_utils import safe_answer_callback
from core.candidate_access import candidate_demo_scope, exclusive_candidate_enabled
from handlers.text_input_parts.states import InputState
from keyboards.inline import kb_back_main
from services.delivery_preferences import get_user_timezone
from services.demo_scheduling import parse_demo_time, resolve_demo_timezone, schedule_demo
from services.events import log_event
from services.jobs import replace_demo_schedule
from services.scheduler import candidate_demo_scheduler_ready

router = Router()
UTC = ZoneInfo("UTC")


def _callback_message(cb: CallbackQuery) -> Message | None:
    return cb.message if isinstance(cb.message, Message) else None


def _message_user_id(message: Message) -> int | None:
    user = message.from_user
    return int(user.id) if user is not None else None


def _resolved_user_timezone(user_id: int) -> tuple[str, ZoneInfo]:
    return resolve_demo_timezone(int(user_id), preferred=get_user_timezone(int(user_id)))


@router.callback_query(lambda c: c.data in ("demo_kind_work", "demo_kind_home"))
async def pick_demo_kind(cb: CallbackQuery, state: FSMContext) -> None:
    await safe_answer_callback(cb)
    user_id = int(cb.from_user.id)
    kind = "work" if cb.data == "demo_kind_work" else "home"
    timezone_name, _ = _resolved_user_timezone(user_id)

    message = _callback_message(cb)
    scope = candidate_demo_scope() if exclusive_candidate_enabled() else None
    if exclusive_candidate_enabled() and (scope is None or user_id != scope.actor_id or not candidate_demo_scheduler_ready()):
        await state.clear()
        if message is not None:
            await message.answer(
                "В этом временном тестовом режиме отправка по расписанию отключена. "
                "Выбор времени сейчас не создаст доставку аудио.",
                reply_markup=kb_back_main(),
            )
        return

    await state.update_data(demo_kind=kind)
    await state.set_state(InputState.demo_time)

    if message is None:
        return
    await message.answer(
        "🕰 Укажите местное время, когда начать демо-практику.\n\n"
        "Напишите в формате HH:MM (например, 08:30).\n\n"
        "Рекомендация: выберите время, когда Вы едете на работу или домой — "
        "так проще оценить практику в реальном ритме дня.\n\n"
        f"Часовой пояс: {timezone_name}.",
        reply_markup=kb_back_main(),
    )


@router.message(InputState.demo_time)
async def msg_demo_time(message: Message, state: FSMContext) -> None:
    scope = candidate_demo_scope() if exclusive_candidate_enabled() else None
    if exclusive_candidate_enabled() and (scope is None or _message_user_id(message) != scope.actor_id or not candidate_demo_scheduler_ready()):
        await state.clear()
        await message.answer(
            "В этом временном тестовом режиме отправка по расписанию отключена. "
            "Демо не запланировано.",
            reply_markup=kb_back_main(),
        )
        return
    parsed = parse_demo_time(message.text or "")
    if parsed is None:
        await message.answer(
            "Пожалуйста, напишите время в формате HH:MM (например, 08:30).",
            reply_markup=kb_back_main(),
        )
        return

    user_id = _message_user_id(message)
    if user_id is None:
        return
    hour, minute = parsed
    data = await state.get_data()
    kind = "home" if data.get("demo_kind") == "home" else "work"
    timezone_name, timezone = _resolved_user_timezone(user_id)

    result = schedule_demo(
        user_id, kind=kind, hour=hour, minute=minute, platform="telegram",
        timezone_name=timezone_name, timezone=timezone, now_local=datetime.now(timezone),
        scope=scope, enqueue=replace_demo_schedule, record=log_event,
    )
    if result.ok:
        await state.clear()
    await message.answer(result.text, reply_markup=kb_back_main())
